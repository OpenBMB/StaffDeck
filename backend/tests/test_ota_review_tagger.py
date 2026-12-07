"""T4：打标核心（schema + prompt + 确定性后处理 6 步 + 批量并发）。

守的验收点（对应 `docs/ota-review/ARCH.md` T4）：

1. **四条真实回归**（`@pytest.mark.real_model`，真调网关、不 mock）：
   - `"停车很方便，就是上菜太慢"` → 负向 + 含「上菜慢」；
   - `"餐厅在二楼，晚上七点营业"` → 中性 + `[]`；
   - `"有宴会厅，订座也快，就是没停车位"` → **负向**（停车不在标签库，标签可空，
     但极性必须对——这是 D-2 伤害最深的那一类）；
   - `"菜品很新鲜，服务员也热情，下次还来"` → 正向且只含正向标签。
2. **占位符不调模型**：`-` / `——` / `无` / `此用户未填写评价内容` → 中性 + `[]`，
   且 stub 客户端的调用计数为 **0**。
3. **代码库不存在「中性 + 有标签 → 正向」路径**：AST 级扫描 `app/`，不是 grep
   字符串（D-2 的写法会变形，字符串匹配挡不住 `elif` / 提前 return / 三元）。
4. **单条打标必须返回非空 content**：真实调用里 `generate_json` 拿到的必须是
   解析成功的对象；空 content（thinking 没关的典型症状）直接失败。
5. **缓存命中不重复调模型**。
6. **`TAGGER_VERSION = "llm-v4-polarity-decoupled"`**：改 prompt 或改后处理任一步
   必须升版本，否则缓存把旧结论喂回来。

## 为什么用 stub 客户端而不是 mock 库

`Tagger` 的唯一注入点是 `client_factory`，返回什么对象都行——只要它有
`generate_json()` 和 `model` 属性。手写一个计数用的 stub 比 mock 更直白：
断言的是「调了几次」，而不是「某个内部方法被某个参数调用过」。
"""

from __future__ import annotations

import ast
import json
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.llm.output_policy import (
    OPERATION_JSON_REPAIR_ATTEMPTS,
    OPERATION_THINKING_MODE,
    OPERATION_TIMEOUT_SECONDS,
    operation_json_repair_attempts,
    operation_thinking_mode,
    operation_timeout_seconds,
)
from app.observability.spans import current_llm_operation, emit_span_event
from app.ota_review import (
    FEATURE_KEY,
    POLARITY_NEGATIVE,
    POLARITY_NEUTRAL,
    POLARITY_POSITIVE,
    TAGGER_VERSION,
)
from app.ota_review.catalog import DEFAULT_CATALOG_PATH, TagCatalog
from app.ota_review.model_profile import CONFIG_PATH, OtaReviewError
from app.ota_review.schemas import ReviewItem, ReviewResult
from app.ota_review.tagger import (
    DEFAULT_MAX_LABELS,
    LLM_OPERATION,
    PLACEHOLDER_TEXTS,
    ResponseCache,
    Tagger,
    build_tagger,
    is_placeholder,
    iter_tag_payload,
    normalize_polarity,
    normalize_text,
    postprocess,
    results_to_json_lines,
)

BACKEND_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = BACKEND_ROOT / "app"
TAGGER_PATH = APP_DIR / "ota_review" / "tagger.py"
PROMPT_PATH = APP_DIR / "ota_review" / "prompts" / "tagger.md"

#: 真实模型回归是否可跑：配置文件在、且 `features["ota-review"]` 存在。
_REAL_MODEL_READY = False
if CONFIG_PATH.exists():
    try:
        _payload = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        _REAL_MODEL_READY = FEATURE_KEY in (_payload.get("features") or {})
    except (json.JSONDecodeError, OSError):
        _REAL_MODEL_READY = False

real_model = pytest.mark.skipif(
    not _REAL_MODEL_READY,
    reason="本机没有可用的 backend/config/model_profiles.json（真调模型的回归用例跳过）",
)


@pytest.fixture(autouse=True)
def _reset_catalog() -> Iterator[None]:
    """单例是进程级的，会串到别的用例。"""
    TagCatalog.reset()
    yield
    TagCatalog.reset()


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """临时目录。

    不用 `tmp_path`：本仓库的沙箱运行时里它依赖的父目录已存在，会抛
    `FileExistsError`。`mkdtemp` 本身可用，所以自己造。
    """
    path = Path(tempfile.mkdtemp(prefix="ota_tagger_"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="module")
def catalog() -> TagCatalog:
    """入库的真实产物（54 条明细）。后处理用例必须打真实标签库，
    否则「方向过滤」这种依赖 label→polarity 映射的逻辑测不出问题。"""
    return TagCatalog.load(DEFAULT_CATALOG_PATH)


# ---------------------------------------------------------------- stub 客户端


class StubClient:
    """记录调用次数与入参的假客户端（`Tagger` 只要求 `generate_json` + `model`）。"""

    def __init__(
        self,
        response: Any = None,
        *,
        model: str = "stub-model",
        error: BaseException | None = None,
    ) -> None:
        self.response = response if response is not None else {}
        self.model = model
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.operations: list[str] = []
        self.threads: list[str] = []
        self._lock = threading.Lock()

    def generate_json(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
        cancellation: Any = None,
        **kwargs: Any,
    ) -> Any:
        del cancellation, kwargs
        with self._lock:
            self.calls.append((system_prompt, dict(user_payload)))
            self.operations.append(current_llm_operation())
            self.threads.append(threading.current_thread().name)
        # 真实 `LLMClient` 会沿途 emit span 事件；stub 也发一个，好让
        # 「sink 有没有在 worker 线程内 bind 上」这件事变成可断言的事实。
        emit_span_event("llm.stub", {"thread": threading.current_thread().name})
        if self.error is not None:
            raise self.error
        # 两种应答模式（ARCH-batch-prompt §2）：
        # - 单条契约：user payload 是 `{"text": ...}` → 原样返回单条响应；
        # - 批量契约：user payload 是 `{"items": [...]}` → 按 items 逐条回
        #   `{"results": [...]}`，每个条目 = 单条响应 + 显式 index。
        items = user_payload.get("items") if isinstance(user_payload, dict) else None
        if isinstance(items, list):
            return {
                "results": [
                    {"index": entry.get("index"), **self.response}
                    for entry in items
                    if isinstance(entry, dict)
                ]
            }
        return self.response

    @property
    def call_count(self) -> int:
        return len(self.calls)


def _stub_tagger(catalog: TagCatalog, client: StubClient, **kwargs: Any) -> Tagger:
    return Tagger(catalog, client_factory=lambda: client, **kwargs)


# ---------------------------------------------------------------- 第 1 步 极性归一


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("正向", POLARITY_POSITIVE),
        ("正面", POLARITY_POSITIVE),
        ("positive", POLARITY_POSITIVE),
        ("POSITIVE", POLARITY_POSITIVE),
        ("pos", POLARITY_POSITIVE),
        ("正", POLARITY_POSITIVE),
        ("负向", POLARITY_NEGATIVE),
        ("负面", POLARITY_NEGATIVE),
        ("negative", POLARITY_NEGATIVE),
        ("NEGATIVE", POLARITY_NEGATIVE),
        ("neg", POLARITY_NEGATIVE),
        ("负", POLARITY_NEGATIVE),
        ("中性", POLARITY_NEUTRAL),
        ("neutral", POLARITY_NEUTRAL),
        ("中立", POLARITY_NEUTRAL),
        # 无法识别一律中性（保守，不猜）
        ("", POLARITY_NEUTRAL),
        (None, POLARITY_NEUTRAL),
        ("不知道", POLARITY_NEUTRAL),
        (123, POLARITY_NEUTRAL),
    ],
)
def test_normalize_polarity(raw: Any, expected: str) -> None:
    assert normalize_polarity(raw) == expected


def test_normalize_polarity_strips_whitespace() -> None:
    assert normalize_polarity("  负向 \n") == POLARITY_NEGATIVE


# ---------------------------------------------------------------- 第 2 步 标签洗白


def test_postprocess_whitelists_and_dedupes_preserving_order(catalog: TagCatalog) -> None:
    polarity, tags, _reason, _low = postprocess(
        {
            "polarity": "负向",
            "tags": [
                {"detail": "上菜慢"},
                {"detail": "上菜慢"},  # 重复 → 只留第一次
                {"detail": "口味欠佳"},
                {"detail": "根本不存在的标签"},  # 自创 → 丢
                {"detail": "  "},  # 空名 → 丢
                "上菜慢",  # 重复（字符串形态）→ 丢
            ],
        },
        catalog=catalog,
        max_labels=DEFAULT_MAX_LABELS,
    )
    assert polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in tags] == ["上菜慢", "口味欠佳"]
    # 标签必须带上完整的维度/分类路径与外向编码（前端按它上色、分组）
    assert tags[0].dimension == "服务与运营"
    assert tags[0].category == "服务响应与效率"
    assert tags[0].polarity == POLARITY_NEGATIVE
    assert tags[0].detail_code


def test_postprocess_accepts_string_tags_and_name_alias(catalog: TagCatalog) -> None:
    _polarity, tags, _reason, _low = postprocess(
        {"polarity": "正向", "tags": ["服务态度好", {"name": "整体满意"}]},
        catalog=catalog,
    )
    assert [tag.detail for tag in tags] == ["服务态度好", "整体满意"]


def test_postprocess_tolerates_garbage_payload(catalog: TagCatalog) -> None:
    for payload in (None, "not-a-dict", 42, [], {"tags": "not-a-list"}):
        polarity, tags, reason, low = postprocess(payload, catalog=catalog)
        assert polarity == POLARITY_NEUTRAL
        assert tags == []
        assert reason == ""
        assert low is False


# ---------------------------------------------------------------- 第 3 步 D-1 方向过滤


def test_d1_negative_drops_positive_labels_but_keeps_polarity(catalog: TagCatalog) -> None:
    """D-1：判负向时正向标签必须丢掉——但**极性不能跟着丢**。"""
    polarity, tags, _reason, _low = postprocess(
        {
            "polarity": "负向",
            "tags": [{"detail": "菜品种类丰富"}, {"detail": "上菜慢"}],
        },
        catalog=catalog,
    )
    assert polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in tags] == ["上菜慢"]
    assert all(tag.polarity == POLARITY_NEGATIVE for tag in tags)


def test_d1_positive_with_negative_label_ends_up_negative(catalog: TagCatalog) -> None:
    """D-1 正向分支的最终形态：「判正向却挑了负向标签」→ 整条改判负向。

    负向优先（「含任何负面内容即负向」）在方向过滤**之前**用洗白全集判定，
    所以这种矛盾不会因为「先按正向滤掉负向标签」而被抹平——混合评价的真实样子
    （`"菜品很新鲜…就是上菜太慢"`）正是这一条。

    响应里不会出现「正向 + 负向标签」这种组合：方向过滤按**最终**极性执行。
    """
    polarity, tags, _reason, _low = postprocess(
        {
            "polarity": "正向",
            "tags": [{"detail": "服务态度好"}, {"detail": "口味欠佳"}],
        },
        catalog=catalog,
    )
    assert polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in tags] == ["口味欠佳"]
    assert all(tag.polarity != POLARITY_POSITIVE for tag in tags)


def test_polarity_never_contradicts_surviving_tags(catalog: TagCatalog) -> None:
    """不变式：活下来的标签方向必须与最终极性一致（三类极性全扫一遍）。"""
    for raw_polarity in ("正向", "负向", "中性"):
        for detail in catalog.details():
            polarity, tags, _r, _l = postprocess(
                {"polarity": raw_polarity, "tags": [{"detail": detail.detail}]},
                catalog=catalog,
            )
            for tag in tags:
                if polarity == POLARITY_NEUTRAL:
                    raise AssertionError(f"中性却留了标签：{tag.detail}")
                assert tag.polarity == polarity, (
                    f"{raw_polarity} + {detail.detail} → {polarity} / {tag.detail}"
                )


def test_d1_all_labels_filtered_out_keeps_polarity_and_flags_low_confidence(
    catalog: TagCatalog,
) -> None:
    """标签全被洗掉 ≠ 极性作废：极性看原文，不看有没有标签。"""
    polarity, tags, _reason, low = postprocess(
        {"polarity": "负向", "tags": [{"detail": "菜品种类丰富"}]},
        catalog=catalog,
    )
    assert polarity == POLARITY_NEGATIVE
    assert tags == []
    # 模型给了标签却一个都没活下来 → 值得提示（标签库没接住），但不改极性
    assert low is True


def test_no_labels_from_model_is_not_low_confidence(catalog: TagCatalog) -> None:
    """模型自己就没给标签（标签库没覆盖的方面）→ 不低置信。

    `"有宴会厅，订座也快，就是没停车位"` 就是这一种：停车不在标签库，
    判负向完全正确，不该被标记成「数据质量可疑」。
    """
    polarity, tags, _reason, low = postprocess(
        {"polarity": "负向", "tags": []}, catalog=catalog
    )
    assert polarity == POLARITY_NEGATIVE
    assert tags == []
    assert low is False


# ---------------------------------------------------------------- 第 4 步 负向优先


def test_negative_priority_overrides_positive_polarity(catalog: TagCatalog) -> None:
    """业务口径「含负面即负向」：模型判正向但挑得出负向标签 → 强制负向。

    守的是后处理 ③④ 的顺序（见 `tagger.py` 模块注释）：必须先用**未过滤的全集**
    收紧极性，再按最终极性做方向过滤。反过来的话，负向标签会先被滤掉，
    负面内容就此消失、整条被当成纯好评——违反「含任何负面内容即负向」。
    """
    polarity, tags, _reason, _low = postprocess(
        {"polarity": "正向", "tags": [{"detail": "口味欠佳"}]},
        catalog=catalog,
    )
    assert polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in tags] == ["口味欠佳"]


def test_negative_tags_survive_when_polarity_is_neutral(catalog: TagCatalog) -> None:
    """中性 + 负向标签：先由第 4 步收紧成负向，标签才不会被第 5 步清空。

    顺序不可调的证据——若先清空（第 5 步）再收紧（第 4 步），这条会变成
    「中性 + 负向标签」这种自相矛盾的组合。
    """
    polarity, tags, _reason, _low = postprocess(
        {"polarity": "中性", "tags": [{"detail": "上菜慢"}]},
        catalog=catalog,
    )
    assert polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in tags] == ["上菜慢"]


# ---------------------------------------------------------------- 第 5 步 D-2

def test_d2_neutral_with_positive_tags_stays_neutral(catalog: TagCatalog) -> None:
    """D-2 禁区：中性 + 正向标签**不许**被抬成正向，标签直接清空。

    旧脚本 `label_reviews_llm.py` 在这里改判正向，导致
    `"餐厅在二楼，晚上七点营业"` 偶尔被塞一个「环境整体佳」就变好评。
    """
    polarity, tags, _reason, _low = postprocess(
        {"polarity": "中性", "tags": [{"detail": "环境整体佳"}]},
        catalog=catalog,
    )
    assert polarity == POLARITY_NEUTRAL
    assert tags == []


def test_d2_neutral_with_mixed_tags_stays_neutral(catalog: TagCatalog) -> None:
    polarity, tags, _reason, _low = postprocess(
        {
            "polarity": "neutral",
            "tags": [{"detail": "环境整体佳"}, {"detail": "服务态度好"}],
        },
        catalog=catalog,
    )
    assert polarity == POLARITY_NEUTRAL
    assert tags == []


def test_d2_neutral_clears_tags_but_keeps_reason(catalog: TagCatalog) -> None:
    polarity, tags, reason, _low = postprocess(
        {"polarity": "中性", "reason": "仅客观陈述营业时间", "tags": []},
        catalog=catalog,
    )
    assert polarity == POLARITY_NEUTRAL
    assert tags == []
    assert reason == "仅客观陈述营业时间"


# ---------------------------------------------------------------- 第 6 步 截断


def test_max_labels_truncates(catalog: TagCatalog) -> None:
    all_positive = [
        tag.detail
        for tag in catalog.details()
        if tag.polarity == POLARITY_POSITIVE
    ]
    assert len(all_positive) > 3
    polarity, tags, _reason, _low = postprocess(
        {"polarity": "正向", "tags": [{"detail": name} for name in all_positive]},
        catalog=catalog,
        max_labels=3,
    )
    assert polarity == POLARITY_POSITIVE
    assert len(tags) == 3
    # 保原顺序：截断取前 3 个，不是随机 3 个
    assert [tag.detail for tag in tags] == all_positive[:3]


def test_max_labels_never_zero(catalog: TagCatalog) -> None:
    _p, tags, _r, _low = postprocess(
        {"polarity": "正向", "tags": [{"detail": "服务态度好"}]},
        catalog=catalog,
        max_labels=0,
    )
    assert len(tags) == 1


def test_reason_is_trimmed(catalog: TagCatalog) -> None:
    _p, _t, reason, _low = postprocess(
        {"polarity": "负向", "reason": "  上菜等了四十分钟  "}, catalog=catalog
    )
    assert reason == "上菜等了四十分钟"
    _p, _t, long_reason, _low = postprocess(
        {"polarity": "负向", "reason": "长" * 1000}, catalog=catalog
    )
    assert len(long_reason) == 300


# ---------------------------------------------------------------- 文本归一 / 占位符


def test_normalize_text_keeps_newlines_and_collapses_spaces() -> None:
    assert normalize_text("  菜不错 \t\t 服务好  ") == "菜不错 服务好"
    assert normalize_text("第一段\r\n第二段") == "第一段\n第二段"
    assert normalize_text("全角\u3000空格") == "全角 空格"
    assert normalize_text(None) == ""
    assert normalize_text(123) == "123"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "-",
        "--",
        "——",
        "无",
        "无内容",
        "此用户未填写评价内容",
        "暂无评价",
        "。。。",
        "!!!",
        "……",
    ],
)
def test_is_placeholder_true(text: str) -> None:
    assert is_placeholder(normalize_text(text)) is True


@pytest.mark.parametrize(
    "text",
    ["餐厅在二楼", "没有停车位", "3.5 分", "好吃", "无包厢"],
)
def test_is_placeholder_false(text: str) -> None:
    """只做**整串**精确匹配，不做子串匹配——「没有停车位」不是占位符。"""
    assert is_placeholder(normalize_text(text)) is False


def test_placeholder_texts_are_all_recognized() -> None:
    for text in PLACEHOLDER_TEXTS:
        assert is_placeholder(text) is True, text


# ---------------------------------------------------------------- 单条流水线


def test_placeholder_short_circuits_without_calling_model(catalog: TagCatalog) -> None:
    """占位符 → 中性 + []，**且一次模型都不调**（省 token 的第一道闸）。"""
    client = StubClient({"polarity": "正向", "tags": [{"detail": "整体满意"}]})
    tagger = _stub_tagger(catalog, client)
    for text in ("-", "——", "无", "此用户未填写评价内容", "   "):
        outcome = tagger.tag_one_detail(ReviewItem(text=text))
        assert outcome.result.polarity == POLARITY_NEUTRAL
        assert outcome.result.tags == []
        assert outcome.called_model is False
    assert client.call_count == 0


def test_tag_one_calls_model_once_and_postprocesses(catalog: TagCatalog) -> None:
    client = StubClient(
        {
            "polarity": "负向",
            "reason": "上菜慢",
            "tags": [{"detail": "上菜慢"}, {"detail": "菜品种类丰富"}],
        }
    )
    tagger = _stub_tagger(catalog, client)
    outcome = tagger.tag_one_detail(ReviewItem(id="r1", text="菜很多，就是上菜太慢"))

    assert client.call_count == 1
    assert outcome.called_model is True
    assert outcome.cached is False
    assert outcome.result.id == "r1"
    assert outcome.result.polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in outcome.result.tags] == ["上菜慢"]
    assert outcome.result.error is None

    # 传给模型的 user payload 只有原文，没有别的花活
    _system_prompt, payload = client.calls[0]
    assert payload == {"text": "菜很多，就是上菜太慢"}
    # 每一条都必须带 LLM operation，否则 output_policy 的 timeout/thinking 不生效
    assert client.operations == [LLM_OPERATION]


def test_system_prompt_contains_catalog_and_examples(catalog: TagCatalog) -> None:
    tagger = build_tagger(catalog=catalog, client=StubClient())
    prompt = tagger.system_prompt
    assert catalog.prompt_catalog() in prompt
    assert catalog.prompt_examples() in prompt
    assert "{{catalog}}" not in prompt
    assert "{{examples}}" not in prompt
    assert "{{max_labels}}" not in prompt
    assert str(DEFAULT_MAX_LABELS) in prompt
    # 成本红线：54 行目录 + few-shot 例句，不含关键词表（关键词单独不进 prompt）
    assert len(prompt) < 4000


def test_truncation_sets_flag_and_feeds_model_the_truncated_text(catalog: TagCatalog) -> None:
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client, max_chars=20)
    long_text = "菜品非常新鲜" * 20
    outcome = tagger.tag_one_detail(ReviewItem(text=long_text))

    assert outcome.result.truncated is True
    assert len(outcome.result.text) == 20
    # 喂给模型的是截断后的文本（省 token），不是原文
    _system_prompt, payload = client.calls[0]
    assert payload["text"] == long_text[:20]


def test_short_text_is_not_marked_truncated(catalog: TagCatalog) -> None:
    tagger = _stub_tagger(catalog, StubClient({"polarity": "正向"}), max_chars=1500)
    outcome = tagger.tag_one_detail(ReviewItem(text="菜很新鲜"))
    assert outcome.result.truncated is False


def test_model_failure_is_isolated_per_item(catalog: TagCatalog) -> None:
    """单条失败 → `error` 有值 + `polarity=None` + `tags=[]`，**不抛异常**。"""
    client = StubClient(error=RuntimeError("gateway exploded"))
    tagger = _stub_tagger(catalog, client)
    outcome = tagger.tag_one_detail(ReviewItem(id="r9", text="上菜太慢"))

    assert outcome.result.id == "r9"
    assert outcome.result.polarity is None
    assert outcome.result.tags == []
    assert outcome.result.error is not None
    assert "gateway exploded" in outcome.result.error
    assert outcome.called_model is True


def test_llm_error_is_marked_as_upstream(catalog: TagCatalog) -> None:
    """失败信息带分类前缀，服务层据此判断整批是否要升 5xx。"""
    from app.llm.client import LLMError
    from app.ota_review.tagger import UPSTREAM_ERROR_MARK

    client = StubClient(error=LLMError("upstream 502"))
    tagger = _stub_tagger(catalog, client)
    outcome = tagger.tag_one_detail(ReviewItem(text="上菜太慢"))
    assert outcome.result.error is not None
    assert outcome.result.error.startswith(UPSTREAM_ERROR_MARK)


def test_config_error_propagates_instead_of_being_swallowed(catalog: TagCatalog) -> None:
    """503 配置错误不能变成「单条失败」——整批都调不了，必须往上抛。"""

    def factory() -> Any:
        raise OtaReviewError(503, "FEATURE_MODEL_NOT_CONFIGURED", "缺少 api_key")

    tagger = Tagger(catalog, client_factory=factory)
    with pytest.raises(OtaReviewError) as excinfo:
        tagger.tag_one_detail(ReviewItem(text="上菜太慢"))
    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "FEATURE_MODEL_NOT_CONFIGURED"


def test_channel_and_store_id_are_echoed_verbatim(catalog: TagCatalog) -> None:
    """`channel` / `store_id` 透传原样回显，不参与任何判定。"""
    client = StubClient({"polarity": "正向", "tags": [{"detail": "服务态度好"}]})
    tagger = _stub_tagger(catalog, client)
    outcome = tagger.tag_one_detail(
        ReviewItem(id="a1", text="服务员很热情", channel="携程", store_id="S-001")
    )
    assert outcome.result.channel == "携程"
    assert outcome.result.store_id == "S-001"
    # 透传字段绝不能进模型 payload
    _system_prompt, payload = client.calls[0]
    assert payload == {"text": "服务员很热情"}


def test_placeholder_result_also_echoes_channel(catalog: TagCatalog) -> None:
    tagger = _stub_tagger(catalog, StubClient())
    outcome = tagger.tag_one_detail(
        ReviewItem(text="-", channel="美团", store_id="S-002")
    )
    assert outcome.result.channel == "美团"
    assert outcome.result.store_id == "S-002"
    assert outcome.result.polarity == POLARITY_NEUTRAL


# ---------------------------------------------------------------- 缓存


def test_cache_hit_does_not_call_model_again(catalog: TagCatalog) -> None:
    client = StubClient({"polarity": "负向", "tags": [{"detail": "上菜慢"}]})
    tagger = _stub_tagger(catalog, client)

    first = tagger.tag_one_detail(ReviewItem(id="r1", text="上菜太慢"))
    second = tagger.tag_one_detail(ReviewItem(id="r2", text="上菜太慢"))

    assert client.call_count == 1
    assert first.called_model is True and first.cached is False
    assert second.called_model is False and second.cached is True
    # 结论沿用缓存，id 用本次请求的
    assert second.result.id == "r2"
    assert second.result.polarity == first.result.polarity
    assert [tag.detail for tag in second.result.tags] == ["上菜慢"]
    assert tagger.cache.stats()["hits"] == 1


def test_cache_hit_echoes_this_requests_channel(catalog: TagCatalog) -> None:
    """缓存只缓存判定结论；`channel` / `store_id` 必须用**本次请求**的值。"""
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client)
    tagger.tag_one_detail(ReviewItem(text="环境很好", channel="携程", store_id="S1"))
    second = tagger.tag_one_detail(ReviewItem(text="环境很好", channel="抖音", store_id="S2"))
    assert second.cached is True
    assert second.result.channel == "抖音"
    assert second.result.store_id == "S2"


def test_cache_key_covers_version_catalog_model_text_and_max_labels(
    catalog: TagCatalog,
) -> None:
    client = StubClient({"polarity": "中性"}, model="deepseek-v4.1-flash-1017")
    tagger = _stub_tagger(catalog, client, max_labels=6)
    key = tagger._cache_key("上菜太慢", client)
    parts = key.split("|")
    assert parts[0] == TAGGER_VERSION
    assert parts[1] == catalog.content_sha1
    assert parts[2] == "deepseek-v4.1-flash-1017"
    assert parts[3] == __import__("hashlib").sha1("上菜太慢".encode()).hexdigest()
    assert parts[4] == "6"

    # 换 max_labels / 换模型 / 换标签库 → key 必须变，否则会读到不适用的旧结论
    other_labels = _stub_tagger(catalog, client, max_labels=3)
    assert other_labels._cache_key("上菜太慢", client) != key
    other_model = StubClient({"polarity": "中性"}, model="another-model")
    assert tagger._cache_key("上菜太慢", other_model) != key
    assert tagger._cache_key("上菜太快", client) != key


def test_cache_key_is_stable_across_calls(catalog: TagCatalog) -> None:
    """首次（client 未构造）与后续（client 已构造）必须得到同一个 key。

    历史上的坑：key 里模型名在 client 还没构造时退化成 `"unknown"`，于是
    写缓存用 `unknown`、读缓存用真模型名，缓存永远不命中——每条都重复烧 token
    且没有任何报错。这里用「先算一次 key → 再 tag 一次 → 再算一次 key」固定住。
    """
    client = StubClient({"polarity": "正向", "tags": []}, model="m-1")
    tagger = _stub_tagger(catalog, client)
    before = tagger._cache_key("环境很好", client)
    tagger.tag_one_detail(ReviewItem(text="环境很好"))
    after = tagger._cache_key("环境很好", client)
    assert before == after
    assert "unknown" not in after


def test_response_cache_lru_eviction() -> None:
    cache = ResponseCache(maxsize=2)
    cache.put("a", _outcome("a"))
    cache.put("b", _outcome("b"))
    assert cache.get("a") is not None  # a 提到队尾
    cache.put("c", _outcome("c"))  # 淘汰最久未用的 b
    assert cache.get("b") is None
    assert cache.get("a") is not None
    assert cache.get("c") is not None
    stats = cache.stats()
    assert stats["size"] == 2
    assert stats["hits"] == 3  # a、a、c 三次命中
    assert stats["misses"] == 1  # b 一次未命中


def test_response_cache_clear() -> None:
    cache = ResponseCache(maxsize=8)
    cache.put("k", _outcome("k"))
    cache.clear()
    # clear 把计数也一起归零，所以要先断言 stats 再看 get
    assert cache.stats() == {"size": 0, "hits": 0, "misses": 0}
    assert cache.get("k") is None
    assert cache.stats() == {"size": 0, "hits": 0, "misses": 1}


def _outcome(text: str) -> Any:
    from app.ota_review.tagger import TagOneOutcome

    return TagOneOutcome(
        result=ReviewResult(id="x", text=text, polarity=POLARITY_NEUTRAL)
    )


# ---------------------------------------------------------------- 批量


def test_tag_many_preserves_input_order(catalog: TagCatalog) -> None:
    """前端按下标渲染结果，顺序必须与入参严格一致。

    默认 `batch_size=20`：12 条独立文本进一次批量调用（一次 stub 应答），
    顺序靠 `results[]` 里的显式 index 对齐恢复，而不是数组保序。
    """
    client = StubClient({"polarity": "负向", "tags": [{"detail": "上菜慢"}]})
    tagger = _stub_tagger(catalog, client)
    texts = [f"上菜太慢第{index}次" for index in range(12)]
    outcomes = tagger.tag_many(
        [ReviewItem(text=text) for text in texts], concurrency=6, review_id_prefix="r"
    )
    assert [outcome.result.id for outcome in outcomes] == [
        f"r{index + 1}" for index in range(12)
    ]
    assert [outcome.result.text for outcome in outcomes] == texts
    # 12 条 → 1 次批量调用（省 N-1 次往返）
    assert client.call_count == 1
    _system_prompt, payload = client.calls[0]
    assert set(payload.keys()) == {"items", "output_contract"}
    # 批内 index 从 0 起连续编号，与全局行号解耦
    assert [entry["index"] for entry in payload["items"]] == list(range(12))
    assert [entry["text"] for entry in payload["items"]] == texts


def test_tag_many_skips_placeholders_without_workers(catalog: TagCatalog) -> None:
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client)
    outcomes = tagger.tag_many(
        ["-", "菜很新鲜", "——", "服务很好"], concurrency=4
    )
    # 2 条非占位符 → 1 次批量调用
    assert client.call_count == 1
    assert [outcome.called_model for outcome in outcomes] == [False, True, False, True]
    assert outcomes[0].result.polarity == POLARITY_NEUTRAL


def test_tag_many_single_worker_path(catalog: TagCatalog) -> None:
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client)
    outcomes = tagger.tag_many(["菜很新鲜", "服务很好"], concurrency=1)
    assert len(outcomes) == 2
    # 2 条进 1 个批量单元 → 串行路径也是 1 次调用
    assert client.call_count == 1


def test_tag_many_calls_sink_factory_inside_worker_threads(catalog: TagCatalog) -> None:
    """`bind_span_sink` 用 ContextVar，**不传播进 ThreadPoolExecutor**。

    所以 sink 必须在每个执行单元的线程内创建并 bind。这条用例记录 sink 被调用时
    的线程名，断言确实发生了跨线程（否则 T6 的 token 统计永远是 0）。
    这里固定 `batch_size=1` 走逐条路径：8 条 = 8 个执行单元 = 8 次 stub 调用，
    让「每个 worker 一条不少」的断言保持原语义（批量路径的 sink 绑定
    在 `test_ota_review_tagger_batch.py` 里单独守）。
    """
    records: list[tuple[str, str]] = []
    lock = threading.Lock()

    def sink_factory() -> Any:
        def sink(event_type: str, payload: dict[str, Any]) -> None:
            del payload
            with lock:
                records.append((threading.current_thread().name, event_type))

        return sink

    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client, batch_size=1)
    outcomes = tagger.tag_many(
        [f"菜很新鲜{index}" for index in range(8)],
        concurrency=4,
        sink_factory=sink_factory,
    )
    assert len(outcomes) == 8
    # sink_factory 在 worker 内被调用：至少 1 次来自非主线程
    threads = {thread for thread, _event in records}
    assert threads, "sink 一次都没被调用，说明 bind 没生效"
    assert any(thread != threading.main_thread().name for thread in threads), threads
    # 每次调用一条 span，8 条一条不少（漏绑的线程会一条都不上报）
    assert sum(1 for _t, event in records if event == "llm.stub") == 8


def test_tag_many_propagates_config_error(catalog: TagCatalog) -> None:
    """配置缺失时整批都要失败（不能静默返回一堆中性）。"""

    def factory() -> Any:
        raise OtaReviewError(503, "FEATURE_MODEL_NOT_CONFIGURED", "缺少 api_key")

    tagger = Tagger(catalog, client_factory=factory)
    with pytest.raises(OtaReviewError):
        tagger.tag_many(["菜很新鲜", "服务很好"], concurrency=2)


def test_tag_many_empty_input(catalog: TagCatalog) -> None:
    client = StubClient()
    tagger = _stub_tagger(catalog, client)
    assert tagger.tag_many([]) == []
    assert client.call_count == 0


def test_tag_many_dedupes_identical_texts_within_batch(catalog: TagCatalog) -> None:
    """同批内重复原文只烧一次 token（T6 验收 ⑤）。

    缓存挡不住这个场景：并发跑同一批时，A 的结果还没进缓存 B 就已经发出去了。
    所以按归一化文本分组，组内只跑第一条（替身），其余复制结论。
    批量送评下替身仍只占批内一个 index（去重发生在拼批**之前**）。
    """
    client = StubClient({"polarity": "负向", "tags": [{"detail": "上菜慢"}]})
    tagger = _stub_tagger(catalog, client)
    texts = ["上菜太慢", "菜很新鲜", "上菜太慢", "上菜太慢", "服务很好"]
    outcomes = tagger.tag_many(texts, concurrency=4, review_id_prefix="q")

    # 3 条不同文本 → 1 次批量调用（不是 5 次）
    assert client.call_count == 1
    _system_prompt, payload = client.calls[0]
    assert len(payload["items"]) == 3
    assert [o.called_model for o in outcomes] == [True, True, False, False, True]
    assert [o.deduped for o in outcomes] == [False, False, True, True, False]
    # 顺序与 id 必须按本次入参，不能沿用替身的
    assert [o.result.id for o in outcomes] == ["q1", "q2", "q3", "q4", "q5"]
    assert [o.result.text for o in outcomes] == texts
    # 结论一致
    assert outcomes[2].result.polarity == outcomes[0].result.polarity
    assert [t.detail for t in outcomes[3].result.tags] == ["上菜慢"]


def test_tag_many_dedup_keys_ignore_whitespace_differences(catalog: TagCatalog) -> None:
    """去重按归一化文本（连续空格压成一个、去首尾），不是按原始字节。

    注意：`normalize_text` 只**压缩**空格不去掉空格，所以 `"菜 很新鲜"` 与
    `"菜很新鲜"` 是两条不同文本——这是有意的：真实评价里空格往往是断句痕迹，
    不该被吞掉。
    """
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client)
    tagger.tag_many(["菜  很新鲜", "  菜 很新鲜  ", "菜 很新鲜"], concurrency=3)
    assert client.call_count == 1
    # 但「有空格」与「无空格」是两条
    client2 = StubClient({"polarity": "正向", "tags": []})
    _stub_tagger(catalog, client2).tag_many(["菜 很新鲜", "菜很新鲜"], concurrency=2)
    assert client2.call_count == 1


def test_tag_many_dedup_does_not_swallow_placeholders(catalog: TagCatalog) -> None:
    """占位符既不进模型、也不参与去重分组（它们本来就不烧 token）。"""
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client)
    outcomes = tagger.tag_many(["-", "-", "菜很新鲜"], concurrency=2)
    assert client.call_count == 1
    assert [o.deduped for o in outcomes] == [False, False, False]
    assert outcomes[0].result.polarity == POLARITY_NEUTRAL
    assert outcomes[1].result.polarity == POLARITY_NEUTRAL


def test_tag_many_dedup_respects_max_chars(catalog: TagCatalog) -> None:
    """截断后相同的两条也算重复（模型看到的就是同一段文本）。"""
    client = StubClient({"polarity": "正向", "tags": []})
    tagger = _stub_tagger(catalog, client, max_chars=5)
    tagger.tag_many(["菜很新鲜啊很好", "菜很新鲜啊真棒"], concurrency=2)
    assert client.call_count == 1


def test_tag_many_deduped_copy_keeps_this_items_channel(catalog: TagCatalog) -> None:
    client = StubClient({"polarity": "负向", "tags": []})
    tagger = _stub_tagger(catalog, client)
    outcomes = tagger.tag_many(
        [
            ReviewItem(text="上菜太慢", channel="携程", store_id="S1"),
            ReviewItem(text="上菜太慢", channel="抖音", store_id="S2"),
        ],
        concurrency=2,
    )
    assert outcomes[1].deduped is True
    assert outcomes[1].result.channel == "抖音"
    assert outcomes[1].result.store_id == "S2"
    assert outcomes[0].result.channel == "携程"


# ---------------------------------------------------------------- 版本与红线


def test_tagger_version_is_v4() -> None:
    """改 prompt 或改后处理任一步必须升版本，否则缓存把旧结论喂回来。"""
    assert TAGGER_VERSION == "llm-v4-polarity-decoupled"


def test_prompt_file_encodes_polarity_decoupling() -> None:
    """prompt 必须写着「极性与标签解耦」，否则模型会为凑标签改判极性。"""
    text = PROMPT_PATH.read_text(encoding="utf-8")
    assert "极性与标签相互独立" in text
    assert "中性时 tags 必须是空数组" in text
    assert "{{catalog}}" in text
    assert "{{examples}}" in text
    assert "{{max_labels}}" in text
    assert "外部代码块" not in text


def test_tagger_does_not_parse_json_itself() -> None:
    """**不自己写 JSON 解析器**：围栏/修复重试交给 `generate_json`。"""
    text = TAGGER_PATH.read_text(encoding="utf-8")
    assert "json.loads" not in text
    assert "```" not in text


def test_no_neutral_with_labels_to_positive_path_in_app() -> None:
    """D-2 防回归：`app/` 里不许出现「极性==中性 且 有标签 → 改判非中性」。

    用 AST 而不是 grep：D-2 的写法会变形（`elif`、提前 return、三元、
    先算布尔量再 if），字符串匹配挡不住。
    """
    offenders: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # 语法有问题的文件不该在这里拦
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            test_text = ast.unparse(node.test)
            mentions_neutral = (
                "POLARITY_NEU" in test_text
                or "POLARITY_NEUTRAL" in test_text
                or "中性" in test_text
            )
            mentions_labels = "tags" in test_text or "labels" in test_text
            if not (mentions_neutral and mentions_labels):
                continue
            body_text = "\n".join(ast.unparse(stmt) for stmt in node.body)
            if "POLARITY_POS" in body_text or "POLARITY_NEG" in body_text:
                offenders.append(f"{path.relative_to(BACKEND_ROOT)}:{node.lineno}")
    assert offenders == [], (
        "发现「中性 + 有标签 → 改判非中性」的路径（D-2 回归）：" + ", ".join(offenders)
    )


def test_tagger_never_flips_polarity_based_on_labels(catalog: TagCatalog) -> None:
    """行为级证明：中性 + 有标签 12 次都必须是中性，标签必须空。"""
    for detail in catalog.details()[:12]:
        polarity, tags, _reason, _low = postprocess(
            {"polarity": "中性", "tags": [{"detail": detail.detail}]}, catalog=catalog
        )
        if detail.polarity == POLARITY_NEGATIVE:
            # 负向标签会走第 4 步「含负面即负向」——这是业务口径，不是 D-2
            assert polarity == POLARITY_NEGATIVE
        else:
            assert polarity == POLARITY_NEUTRAL, detail.detail
            assert tags == [], detail.detail


# ---------------------------------------------------------------- output_policy 登记


def test_output_policy_registers_ota_review_operation() -> None:
    """timeout 60s / thinking disabled / json_repair 1，缺一项都算没登记。"""
    assert OPERATION_TIMEOUT_SECONDS[LLM_OPERATION] == 60.0
    assert OPERATION_THINKING_MODE[LLM_OPERATION] == "disabled"
    assert OPERATION_JSON_REPAIR_ATTEMPTS[LLM_OPERATION] == 1


def test_output_policy_lookups_resolve_ota_review_operation() -> None:
    assert operation_timeout_seconds(LLM_OPERATION, 999.0) == 60.0
    assert operation_thinking_mode(LLM_OPERATION, "auto") == "disabled"
    assert operation_json_repair_attempts(LLM_OPERATION, 3) == 1


# ---------------------------------------------------------------- 导出形状


def test_iter_tag_payload_shape(catalog: TagCatalog) -> None:
    polarity, tags, reason, _low = postprocess(
        {"polarity": "负向", "reason": "上菜慢", "tags": [{"detail": "上菜慢"}]},
        catalog=catalog,
    )
    result = ReviewResult(
        id="r1", text="上菜太慢", polarity=polarity, tags=tags, reason=reason
    )
    payload = iter_tag_payload(result)
    assert payload == {
        "id": "r1",
        "text": "上菜太慢",
        "polarity": POLARITY_NEGATIVE,
        "tags": ["上菜慢"],
        "reason": "上菜慢",
    }


def test_results_to_json_lines(catalog: TagCatalog) -> None:
    results = [
        ReviewResult(id="r1", text="上菜太慢", polarity=POLARITY_NEGATIVE),
        ReviewResult(id="r2", text="餐厅在二楼", polarity=POLARITY_NEUTRAL),
    ]
    lines = results_to_json_lines(results).split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["id"] == "r1"
    # 中文不转义（前端与人工对账都要能直接读）
    assert "上菜太慢" in lines[0]


# ---------------------------------------------------------------- 真实模型回归

def _real_tagger() -> Tagger:
    """按 `model_profiles.json` 现场构造（**真调网关**）。

    每次都用**新的 ResponseCache**：否则第一条的结论会被第二条命中，回归就
    变成了「测缓存」而不是「测模型」。
    """
    return build_tagger(catalog=TagCatalog.get(), cache=ResponseCache(maxsize=16))


@real_model
def test_real_regression_mixed_praise_and_slow_serving() -> None:
    """`"停车很方便，就是上菜太慢"` → 负向 + 含「上菜慢」。

    混合评价：表扬在前、吐槽在后。业务口径「含负面即负向」，所以极性必须负向；
    「停车方便」不在标签库里，标签只应该有「上菜慢」。
    """
    result = _real_tagger().tag_one("停车很方便，就是上菜太慢")
    assert result.error is None, result.error
    assert result.polarity == POLARITY_NEGATIVE
    details = [tag.detail for tag in result.tags]
    assert "上菜慢" in details, details
    assert all(tag.polarity == POLARITY_NEGATIVE for tag in result.tags), details


@real_model
def test_real_regression_pure_factual_statement_is_neutral() -> None:
    """`"餐厅在二楼，晚上七点营业"` → 中性 + `[]`。

    D-2 伤害最深的一条：纯客观陈述，旧脚本遇到模型顺手给的「环境整体佳」
    就改判正向。现在必须是中性且标签空。
    """
    result = _real_tagger().tag_one("餐厅在二楼，晚上七点营业")
    assert result.error is None, result.error
    assert result.polarity == POLARITY_NEUTRAL
    assert result.tags == []


@real_model
def test_real_regression_complaint_outside_catalog_is_still_negative() -> None:
    """`"有宴会厅，订座也快，就是没停车位"` → **负向**（标签可空）。

    停车不在标签库里。这条守的是「极性与标签解耦」：模型挑不出负向标签，
    但极性必须判对。旧脚本会因为这个变中性甚至正向。
    """
    result = _real_tagger().tag_one("有宴会厅，订座也快，就是没停车位")
    assert result.error is None, result.error
    assert result.polarity == POLARITY_NEGATIVE
    # 标签可以为空，但绝不能出现正向标签
    assert all(tag.polarity != POLARITY_POSITIVE for tag in result.tags), result.tags


@real_model
def test_real_regression_pure_praise_is_positive_with_only_positive_tags() -> None:
    """`"菜品很新鲜，服务员也热情，下次还来"` → 正向且只含正向标签。"""
    result = _real_tagger().tag_one("菜品很新鲜，服务员也热情，下次还来")
    assert result.error is None, result.error
    assert result.polarity == POLARITY_POSITIVE
    assert result.tags, "纯好评却一个标签都没命中，检查标签库映射"
    assert all(tag.polarity == POLARITY_POSITIVE for tag in result.tags), result.tags
    details = [tag.detail for tag in result.tags]
    assert "食材新鲜" in details or "服务态度好" in details, details


@real_model
def test_real_call_returns_non_empty_parsed_content() -> None:
    """单条打标必须返回**非空 content**（thinking 没关的典型症状是空串）。

    `generate_json` 解析失败会抛异常，所以「能走到后处理」本身就已经证明
    正文非空、且是合法 JSON。这里再补一层：`raw` 必须真是个字典。
    """
    outcome = _real_tagger().tag_one_detail("菜品很新鲜，服务员也热情，下次还来")
    assert outcome.result.error is None, outcome.result.error
    assert isinstance(outcome.raw, dict) and outcome.raw, "模型返回了空正文"
    assert outcome.result.reason != ""