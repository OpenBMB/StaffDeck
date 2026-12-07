"""T6：执行体 `execute_ota_review` —— 失败隔离、跨线程 token 采集、计数口径。

本文件守的验收点（对应 `docs/ota-review/ARCH.md` T6）：

1. **单条失败不拖垮整批**：200 + `ok=false` + 其余条目照常出结论；
2. **全部失败且首个错误属上游类 → 5xx**（超时 504 / 上游 502 / 其它 502），
   但**部分失败仍是 200**（别让 199 条好结果给 1 条失败陪葬）；
3. **`feature_llm_usage.prompt_tokens > 0`**：这是「sink 有没有在 worker 线程里
   bind 上」的唯一可验证事实。`bind_span_sink` 用 ContextVar，
   **不会传播进 `ThreadPoolExecutor` 的子线程**；若只在主线程 bind，
   `results` 一条不少、耗时正常、**没有任何报错**，只有 token 永远是 0。
   所以这条断言用真实并发（`concurrency > 1`）跑，而不是单线程;
4. **一次成功请求 `app_usage_counters["ota-review"] +1`**，失败 / 全错不计；
5. **同批重复文本只烧一次 token**（并发下缓存挡不住，要靠同批替身去重）；
6. `channel` / `store_id` 在 `results[]` 里原样回显；
7. 校验分支（空批 / 超上限 / `max_tags` 越界 / `text` 非字符串）与
   `catalog_version` 不一致只进 `warnings`；
8. 配置类错误（`FEATURE_MODEL_NOT_CONFIGURED`）**直抛**，不走单条失败路径。

## 为什么要注入 `tagger` / `profile` 而不是打真实网关

除 `@real_model` 那一条外，全部用 stub 客户端 + 假配置：断言的是「服务层怎么
处理打标层给出的结果」，不是模型判得准不准（那是 T4 的事）。
真调模型的那条单独标 `@real_model`，没有配置文件时自动跳过。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import SQLModel, create_engine

from app.llm import LLMError
from app.llm.feature_usage import read_feature_usage
from app.observability.spans import emit_span_event, start_llm_call
from app.ota_review import (
    FEATURE_KEY,
    POLARITY_NEGATIVE,
    POLARITY_NEUTRAL,
)
from app.ota_review import service as service_module
from app.ota_review.catalog import DEFAULT_CATALOG_PATH, TagCatalog
from app.ota_review.model_profile import (
    CONFIG_PATH,
    FeatureModelProfile,
    OtaReviewError,
)
from app.ota_review.model_profile import (
    feature_model_warnings as real_feature_model_warnings,
)
from app.ota_review.model_profile import (
    resolve_feature_model as real_resolve_feature_model,
)
from app.ota_review.model_profile import (
    resolve_feature_profile as real_resolve_feature_profile,
)
from app.ota_review.schemas import OtaReviewBatchRequest, ReviewItem
from app.ota_review.service import (
    MAX_TAGS_CEIL,
    MAX_TAGS_FLOOR,
    SpanUsageCollector,
    execute_ota_review,
    load_access_view,
    load_catalog_view,
    reset_shared_cache,
)
from app.ota_review.tagger import ResponseCache, Tagger, build_tagger

BACKEND_ROOT = Path(__file__).resolve().parent.parent
CONFIG_EXAMPLE_PATH = BACKEND_ROOT / "config" / "model_profiles.example.json"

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


# ---------------------------------------------------------------- 假配置


class FakeSettings:
    """只填服务层真正读的字段（其余留空，读漏了会 AttributeError 而不是静默）。"""

    ota_review_catalog_path: str = ""
    ota_review_max_batch: int = 200
    ota_review_max_chars: int = 1500
    ota_review_max_labels: int = 6
    ota_review_concurrency: int = 6
    # 与生产默认一致（ARCH-batch-prompt §5，用户拍板 20）
    ota_review_prompt_batch_size: int = 20
    ota_review_prompt_batch_chars: int = 6000
    public_base_url: str = "https://staffdeck.example.com/"

    def __init__(self, **overrides: Any) -> None:
        for key, value in overrides.items():
            if not hasattr(type(self), key):
                raise AttributeError(f"FakeSettings 没有字段 {key}")
            setattr(self, key, value)


def _profile(model_id: str = "deepseek", model: str = "stub-model") -> FeatureModelProfile:
    return FeatureModelProfile(
        feature_key=FEATURE_KEY,
        model_id=model_id,
        model=model,
        base_url="http://stub.local/v1",
        api_key="k-1",
        temperature=0.0,
        disable_thinking=True,
        description="",
        api_protocol="openai_chat_completions",
        max_output_tokens=4096,
        api_key_source="env:STUB_KEY",
    )


# ---------------------------------------------------------------- stub 客户端


class StubClient:
    """假客户端：按调用顺序回放响应，并把 span 事件真的发出去。

    **关键**：这里用 `start_llm_call()` + `span.finish(input_tokens=..., ...)`
    而不是手搓 `emit_span_event("llm_call_finished", {...})`。理由是前者与真实
    `LLMClient` 走**完全同一条** span 通道——若哪天 span 事件名或字段改了，
    这条用例会跟着一起失败，而手搓 payload 的写法会「继续通过」却什么也没测到。
    """

    def __init__(
        self,
        responses: list[Any] | None = None,
        *,
        response: Any = None,
        model: str = "stub-model",
        error: BaseException | None = None,
        fail_texts: set[str] | None = None,
        prompt_tokens: int = 100,
        completion_tokens: int = 20,
    ) -> None:
        self.responses = list(responses or [])
        self.response = response if response is not None else {"polarity": "正向", "tags": []}
        self.model = model
        self.error = error
        self.fail_texts = set(fail_texts or ())
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.texts: list[str] = []
        self.threads: list[str] = []
        self._lock = threading.Lock()

    def generate_json(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
        cancellation: Any = None,
        **kwargs: Any,
    ) -> Any:
        del system_prompt, cancellation, kwargs
        text = str(user_payload.get("text") or "")
        with self._lock:
            self.texts.append(text)
            self.threads.append(threading.current_thread().name)
            index = len(self.texts) - 1

        span = start_llm_call(model=self.model)
        error = self.error
        if error is None and text in self.fail_texts:
            error = LLMError("upstream 502 bad gateway")
        if error is not None:
            span.fail(error)
            raise error

        span.finish(
            status="success",
            input_tokens=self.prompt_tokens,
            output_tokens=self.completion_tokens,
            total_tokens=self.prompt_tokens + self.completion_tokens,
        )
        if self.responses:
            return self.responses[min(index, len(self.responses) - 1)]
        return self.response

    @property
    def call_count(self) -> int:
        return len(self.texts)


class RecordingBump:
    """记录 `app_usage_counters` 的自增调用（不碰真实库）。"""

    def __init__(self) -> None:
        self.keys: list[str] = []

    def __call__(self, app_key: str) -> int:
        self.keys.append(app_key)
        return len(self.keys)


# ---------------------------------------------------------------- fixture


@pytest.fixture(autouse=True)
def _reset_catalog() -> Iterator[None]:
    """单例是进程级的，会串到别的用例。

    响应缓存同理（它是**进程级共享**的，见 `_get_shared_cache`）：不清掉的话
    前一个用例打过的文本会让后一个用例「莫名 0 token」。
    """
    TagCatalog.reset()
    reset_shared_cache()
    yield
    TagCatalog.reset()
    reset_shared_cache()


@pytest.fixture()
def engine() -> Iterator[Any]:
    """`feature_llm_usage` 的落地库。

    用**文件** SQLite：`sqlite://`（in-memory）+ StaticPool 下所有线程共用一个
    连接，并发事务互相看到未提交快照，会把「独立 Session 并发写」这件事测成假象。
    """
    workdir = Path(tempfile.mkdtemp(prefix="ota_service_"))
    try:
        eng = create_engine(
            f"sqlite:///{workdir / 'usage.db'}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        SQLModel.metadata.create_all(eng)
        yield eng
        eng.dispose()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_global_engines() -> Iterator[None]:
    """把两个「全局默认 engine」都指向一次性库。

    `bump_app_usage` 与 `bump_feature_usage` 的签名都是
    `session_factory=None → 用模块级 engine`。忘了传 `session_factory` 的用例会
    静默写入开发者的真实库，而且**不会变红**（统计是「失败也不该抛」的旁路）。

    `feature_usage` 自己已有 pytest 守卫（`_resolve_factory` 在 pytest 下直接拒绝
    落库），`app_usage` 没有 —— 这里统一兜住，让「默认路径」也指向临时库。
    谁想验真实写入就显式传 `engine` fixture。
    """

    workdir = Path(tempfile.mkdtemp(prefix="ota_isolate_"))
    isolated = create_engine(
        f"sqlite:///{workdir / 'isolated.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    SQLModel.metadata.create_all(isolated)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.api.app_usage.engine", isolated)
        patch.setattr("app.llm.feature_usage.engine", isolated)
        try:
            yield
        finally:
            isolated.dispose()
            shutil.rmtree(workdir, ignore_errors=True)


@pytest.fixture()
def catalog() -> TagCatalog:
    """入库的真实产物（54 条明细）。方向过滤这类逻辑必须打真实标签库。"""
    return TagCatalog.load(DEFAULT_CATALOG_PATH)


@pytest.fixture(autouse=True)
def _patch_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """配置与告警采集默认全假：用例之间不能靠本机 `model_profiles.json` 活着。"""
    settings = FakeSettings()
    monkeypatch.setattr(service_module, "get_settings", lambda: settings)
    monkeypatch.setattr(service_module, "resolve_feature_profile", lambda *a, **k: _profile())
    monkeypatch.setattr(service_module, "resolve_feature_model", lambda *a, **k: object())
    monkeypatch.setattr(service_module, "feature_model_warnings", lambda *a, **k: [])
    yield


# ---------------------------------------------------------------- 测试工具


def _tagger(
    catalog: TagCatalog, client: StubClient, *, max_labels: int = 6, batch_size: int = 1
) -> Tagger:
    """每次构造一个**新 cache**：否则上一条的结论会被下一条命中，测的就不是链路了。

    本文件的用例全部断言**单条调用契约**（`fail_texts` 按条触发、token 按条相加、
    sink 跨线程按条上报），所以默认 `batch_size=1` 走等价性护栏分支（§9）；
    批量路径的 tagger 级行为在 `test_ota_review_tagger_batch.py` 单独覆盖。
    """
    return build_tagger(
        catalog=catalog,
        client=client,
        max_chars=1500,
        max_labels=max_labels,
        batch_size=batch_size,
        cache=ResponseCache(maxsize=64),
    )


def _run(
    *,
    catalog: TagCatalog,
    client: StubClient,
    items: list[dict[str, Any]],
    engine: Any = None,
    bump: RecordingBump | None = None,
    max_tags: int | None = None,
    catalog_version: str | None = None,
    max_labels: int = 6,
    collector: SpanUsageCollector | None = None,
) -> Any:
    request = OtaReviewBatchRequest.model_validate(
        {
            "reviews": items,
            **({"max_tags": max_tags} if max_tags is not None else {}),
            **({"catalog_version": catalog_version} if catalog_version else {}),
        }
    )
    return execute_ota_review(
        request,
        tenant_id="tenant_ota",
        tagger=_tagger(catalog, client, max_labels=max_labels),
        catalog=catalog,
        collector=collector,
        session_factory=engine,
        bump_counter=bump or RecordingBump(),
    )


# ---------------------------------------------------------------- 校验分支


def test_empty_reviews_rejected_with_actionable_message(catalog: TagCatalog) -> None:
    with pytest.raises(OtaReviewError) as excinfo:
        _run(catalog=catalog, client=StubClient(), items=[])

    assert excinfo.value.status_code == 400
    assert excinfo.value.code == "INVALID_REQUEST"
    assert "reviews 不能为空" in excinfo.value.message


def test_batch_over_limit_rejected(catalog: TagCatalog, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        service_module, "get_settings", lambda: FakeSettings(ota_review_max_batch=2)
    )
    items = [{"text": f"第{i}条评价"} for i in range(3)]

    with pytest.raises(OtaReviewError) as excinfo:
        _run(catalog=catalog, client=StubClient(), items=items)

    assert excinfo.value.status_code == 400
    assert "单次最多分析 2 条" in excinfo.value.message
    assert "分批提交" in excinfo.value.message


def test_blank_text_rejected_with_index(
    catalog: TagCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """错在第几条要说清——前端据此把光标放到对应输入框。"""

    monkeypatch.setattr(
        service_module, "get_settings", lambda: FakeSettings(ota_review_max_batch=200)
    )
    request = OtaReviewBatchRequest.model_validate(
        {"reviews": [{"text": "正常评价"}, {"text": "   "}]}
    )

    with pytest.raises(OtaReviewError) as excinfo:
        execute_ota_review(
            request,
            tenant_id="t",
            tagger=_tagger(catalog, StubClient()),
            catalog=catalog,
            bump_counter=RecordingBump(),
        )

    assert excinfo.value.status_code == 400
    assert "第 2 条" in excinfo.value.message


def test_non_string_text_rejected(catalog: TagCatalog) -> None:
    """Pydantic 已经拦了 `text=123`，但服务层自己也必须守：

    开放 API 与企业端将来可能从非 Pydantic 路径进来（脚本 / 批量导入），
    校验留在服务层才有单一入口。
    """

    item = ReviewItem.model_construct(text=123)  # 绕过 Pydantic 校验
    request = OtaReviewBatchRequest.model_construct(
        reviews=[item], max_tags=None, catalog_version=None
    )

    with pytest.raises(OtaReviewError) as excinfo:
        execute_ota_review(
            request,
            tenant_id="t",
            tagger=_tagger(catalog, StubClient()),
            catalog=catalog,
            bump_counter=RecordingBump(),
        )

    assert excinfo.value.status_code == 400
    assert "必须是字符串" in excinfo.value.message


@pytest.mark.parametrize("bad", [0, MAX_TAGS_CEIL + 1, -1, 99])
def test_max_tags_out_of_range_rejected(catalog: TagCatalog, bad: int) -> None:
    with pytest.raises(OtaReviewError) as excinfo:
        _run(catalog=catalog, client=StubClient(), items=[{"text": "还不错"}], max_tags=bad)

    assert excinfo.value.status_code == 400
    assert f"{MAX_TAGS_FLOOR}~{MAX_TAGS_CEIL}" in excinfo.value.message


@pytest.mark.parametrize("good", [MAX_TAGS_FLOOR, 3, MAX_TAGS_CEIL])
def test_max_tags_in_range_accepted(catalog: TagCatalog, good: int) -> None:
    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": f"还不错 {good}"}],
        max_tags=good,
    )
    assert response.ok is True


def test_max_tags_absent_falls_back_to_settings(
    catalog: TagCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配置只允许**收紧**：配置把默认写成 3，缺省就该是 3，不是 6。

    注入 `tagger` 时服务层不会重建它（单测替换的实例得原样用），所以这里不注入，
    改为劫持 `build_tagger` 把服务层真正传下去的 `max_labels` 抓出来。
    """

    monkeypatch.setattr(
        service_module, "get_settings", lambda: FakeSettings(ota_review_max_labels=3)
    )
    seen: dict[str, int] = {}

    def fake_build(**kwargs: Any) -> Tagger:
        seen["max_labels"] = kwargs["max_labels"]
        return _tagger(catalog, StubClient(response={"polarity": "正向", "tags": []}))

    monkeypatch.setattr(service_module, "build_tagger", fake_build)
    request = OtaReviewBatchRequest.model_validate({"reviews": [{"text": "还不错"}]})

    execute_ota_review(
        request,
        tenant_id="t",
        catalog=catalog,
        bump_counter=RecordingBump(),
    )

    assert seen["max_labels"] == 3


def test_max_tags_absent_clamped_to_ceiling(
    catalog: TagCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配置写歪成 99 也不许突破业务硬上限 6。"""

    monkeypatch.setattr(
        service_module, "get_settings", lambda: FakeSettings(ota_review_max_labels=99)
    )
    seen: dict[str, int] = {}

    def fake_build(**kwargs: Any) -> Tagger:
        seen["max_labels"] = kwargs["max_labels"]
        return _tagger(catalog, StubClient(response={"polarity": "正向", "tags": []}))

    monkeypatch.setattr(service_module, "build_tagger", fake_build)
    request = OtaReviewBatchRequest.model_validate({"reviews": [{"text": "还不错"}]})

    execute_ota_review(
        request,
        tenant_id="t",
        catalog=catalog,
        bump_counter=RecordingBump(),
    )

    assert seen["max_labels"] == MAX_TAGS_CEIL


def test_prompt_batch_settings_plumb_into_tagger(
    catalog: TagCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """批量送评配置必须传进 `build_tagger`：漏传 = 批量永不生效且无人报错。"""

    monkeypatch.setattr(
        service_module,
        "get_settings",
        lambda: FakeSettings(
            ota_review_prompt_batch_size=7, ota_review_prompt_batch_chars=999
        ),
    )
    seen: dict[str, int] = {}

    def fake_build(**kwargs: Any) -> Tagger:
        seen["batch_size"] = kwargs["batch_size"]
        seen["batch_chars"] = kwargs["batch_chars"]
        return _tagger(catalog, StubClient(response={"polarity": "正向", "tags": []}))

    monkeypatch.setattr(service_module, "build_tagger", fake_build)
    request = OtaReviewBatchRequest.model_validate({"reviews": [{"text": "还不错"}]})

    execute_ota_review(
        request,
        tenant_id="t",
        catalog=catalog,
        bump_counter=RecordingBump(),
    )

    assert seen == {"batch_size": 7, "batch_chars": 999}


# ---------------------------------------------------------------- 失败隔离


def test_single_failure_does_not_take_down_the_batch(
    catalog: TagCatalog, engine: Any
) -> None:
    """3 条里 1 条上游失败：HTTP 200、`ok=false`、另 2 条照常出结论。"""

    client = StubClient(
        response={"polarity": "负向", "tags": [{"detail": "上菜慢"}]},
        fail_texts={"这条会失败"},
    )
    bump = RecordingBump()

    response = _run(
        catalog=catalog,
        client=client,
        items=[
            {"id": "a", "text": "上菜太慢了"},
            {"id": "b", "text": "这条会失败"},
            {"id": "c", "text": "服务也一般"},
        ],
        engine=engine,
        bump=bump,
    )

    assert response.ok is False
    assert response.usage.total == 3
    assert response.usage.succeeded == 2
    assert response.usage.failed == 1

    failed = next(item for item in response.results if item.id == "b")
    assert failed.error is not None
    assert failed.polarity is None
    assert failed.tags == []
    # 出错那条也要原样回显原文，前端才能让人对着改
    assert failed.text == "这条会失败"

    for good in (item for item in response.results if item.id != "b"):
        assert good.error is None
        assert good.polarity == POLARITY_NEGATIVE
        assert [tag.detail for tag in good.tags] == ["上菜慢"]

    # 有成功条目 → 仍算「被使用」一次
    assert bump.keys == [FEATURE_KEY]


def test_all_failed_upstream_is_502(catalog: TagCatalog) -> None:
    client = StubClient(error=LLMError("upstream 502 bad gateway"))
    bump = RecordingBump()

    with pytest.raises(OtaReviewError) as excinfo:
        _run(
            catalog=catalog,
            client=client,
            items=[{"text": "一"}, {"text": "二"}],
            bump=bump,
        )

    assert excinfo.value.status_code == 502
    assert excinfo.value.code == "MODEL_UPSTREAM_ERROR"
    # 全错不计入热门榜（用户没拿到任何结果）
    assert bump.keys == []


def test_all_failed_timeout_is_504(catalog: TagCatalog) -> None:
    client = StubClient(error=LLMError("request timeout after 60s"))

    with pytest.raises(OtaReviewError) as excinfo:
        _run(catalog=catalog, client=client, items=[{"text": "一"}])

    assert excinfo.value.status_code == 504
    assert excinfo.value.code == "MODEL_TIMEOUT"


def test_all_failed_non_upstream_is_still_502(catalog: TagCatalog) -> None:
    """错误不属上游类（例如返回结构彻底不可解析）也必须给 5xx：

    200 + 200 条 error 会让人以为「服务是好的，是我数据有问题」，
    而实际上一条都没成功。
    """

    client = StubClient(error=RuntimeError("解析失败"))

    with pytest.raises(OtaReviewError) as excinfo:
        _run(catalog=catalog, client=client, items=[{"text": "一"}])

    assert excinfo.value.status_code == 502
    assert excinfo.value.code == "OTA_REVIEW_FAILED"


def test_config_error_propagates_instead_of_being_swallowed(catalog: TagCatalog) -> None:
    """配置类错误**直接抛 503**，不能变成「每条 error 都是没配模型」。"""

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OtaReviewError(
            503, "FEATURE_MODEL_NOT_CONFIGURED", "功能 ota-review 的模型未配置完整：base_url 为空"
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "resolve_feature_profile", boom)
        with pytest.raises(OtaReviewError) as excinfo:
            _run(
                catalog=catalog,
                client=StubClient(),
                items=[{"text": "一"}, {"text": "二"}],
            )

    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "FEATURE_MODEL_NOT_CONFIGURED"


def test_missing_catalog_is_409(
    catalog: TagCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标签库缺失是 409 不是 500：运维换个文件就能好，不是代码 bug。"""

    missing = Path(tempfile.mkdtemp(prefix="ota_missing_")) / "nope.json"
    monkeypatch.setattr(
        service_module, "get_settings", lambda: FakeSettings(ota_review_catalog_path=str(missing))
    )
    request = OtaReviewBatchRequest.model_validate({"reviews": [{"text": "还不错"}]})

    try:
        with pytest.raises(OtaReviewError) as excinfo:
            execute_ota_review(request, tenant_id="t", tagger=_tagger(catalog, StubClient()))
    finally:
        shutil.rmtree(missing.parent, ignore_errors=True)

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "CATALOG_NOT_READY"


# ---------------------------------------------------------------- 跨线程 token


def test_cross_thread_sink_records_prompt_tokens(
    catalog: TagCatalog, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**T6 最关键的一条**：并发 4 线程打标后 `prompt_tokens` 必须 > 0。

    如果哪天有人把 `sink_factory=lambda: collector.sink` 改成在主线程
    `with bind_span_sink(...)` 再传 `sink=collector.sink`，本用例会失败——
    而除此之外**没有任何症状**：结果齐全、耗时正常、不报错。
    """

    monkeypatch.setattr(
        service_module, "get_settings", lambda: FakeSettings(ota_review_concurrency=4)
    )
    client = StubClient(
        response={"polarity": "正向", "tags": []},
        prompt_tokens=777,
        completion_tokens=88,
    )

    response = _run(
        catalog=catalog,
        client=client,
        items=[{"text": f"第{i}条不同的评价，措辞各不相同"} for i in range(4)],
        engine=engine,
    )

    # 4 条独立文本 → 4 次模型调用，每次都该被采集到
    assert client.call_count == 4
    assert response.usage.prompt_tokens == 777 * 4
    assert response.usage.completion_tokens == 88 * 4

    row = read_feature_usage(
        tenant_id="tenant_ota",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=engine,
    )
    assert row is not None
    assert row["calls"] == 4
    assert row["failed_calls"] == 0
    assert row["prompt_tokens"] == 777 * 4
    assert row["completion_tokens"] == 88 * 4


def test_failed_calls_are_counted_separately(
    catalog: TagCatalog, engine: Any
) -> None:
    """失败的那次调用只有 failed_calls +1，token 记 0（`span.fail` 不带 usage）。"""

    client = StubClient(
        response={"polarity": "正向", "tags": []},
        fail_texts={"坏的那条"},
        prompt_tokens=50,
        completion_tokens=5,
    )

    _run(
        catalog=catalog,
        client=client,
        items=[{"text": "好的那条"}, {"text": "坏的那条"}],
        engine=engine,
    )

    row = read_feature_usage(
        tenant_id="tenant_ota",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=engine,
    )
    assert row is not None
    assert row["calls"] == 1
    assert row["failed_calls"] == 1
    assert row["prompt_tokens"] == 50


def test_usage_row_uses_model_id_and_model_from_profile(
    catalog: TagCatalog, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """统计维度是配置层的 `model_id` + 实际 `model`（换模型后历史不失真）。"""

    monkeypatch.setattr(
        service_module,
        "resolve_feature_profile",
        lambda *a, **k: _profile(model_id="deepseek", model="deepseek-v4.1-flash-1017"),
    )

    _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": "还不错"}],
        engine=engine,
    )

    row = read_feature_usage(
        tenant_id="tenant_ota",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=engine,
    )
    assert row is not None
    assert row["calls"] == 1

    # model_id 写错维度就读不到
    assert (
        read_feature_usage(
            tenant_id="tenant_ota",
            feature_key=FEATURE_KEY,
            model_id="deepseek-v4.1-flash-1017",
            session_factory=engine,
        )
        is None
    )


def test_all_cached_second_run_does_not_write_zero_row(
    catalog: TagCatalog, engine: Any
) -> None:
    """整批全部命中缓存 → span 一个事件都没有 → 不写一行全 0（脏数据）。"""

    tagger = _tagger(catalog, StubClient(response={"polarity": "正向", "tags": []}))
    request = OtaReviewBatchRequest.model_validate({"reviews": [{"text": "还不错的口味"}]})

    first = execute_ota_review(
        request,
        tenant_id="tenant_ota",
        tagger=tagger,
        catalog=catalog,
        session_factory=engine,
        bump_counter=RecordingBump(),
    )
    assert first.usage.prompt_tokens == 100

    # 第二次复用同一个 Tagger（同一个 cache）
    second = execute_ota_review(
        request,
        tenant_id="tenant_ota",
        tagger=tagger,
        catalog=catalog,
        session_factory=engine,
        bump_counter=RecordingBump(),
    )

    assert second.usage.prompt_tokens == 0
    row = read_feature_usage(
        tenant_id="tenant_ota",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=engine,
    )
    # 只有第一次那一行，数值没被第二次的 0 覆盖
    assert row is not None
    assert row["calls"] == 1
    assert row["prompt_tokens"] == 100


def test_cache_is_shared_across_requests(
    catalog: TagCatalog, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**跨请求共享缓存**：用户点两次「开始分析」不该再烧一遍 token。

    这条守的是「缓存不能挂在 Tagger 上」：`execute_ota_review` 每个请求都新建
    Tagger（concurrency / max_labels 可能因请求而变），缓存若跟着新建就只在单次
    批量内有效。PRD P1-4 明确要求「页面重复点分析不重复烧 token」。

    这里故意**不注入 tagger**，走真实的 `build_tagger` 路径（只把 client 换成
    stub），所以两次调用拿到的是两个不同的 Tagger 实例。
    """

    client = StubClient(response={"polarity": "正向", "tags": []}, prompt_tokens=321)
    monkeypatch.setattr(service_module, "_build_client", lambda _cfg: client)

    # 显式 id 必须两次都原样回显（热缓存路径曾误用序号 r1，import job 按 id
    # 回填会整批「结果缺失」）。
    request = OtaReviewBatchRequest.model_validate(
        {"reviews": [{"id": "seg-1", "text": "跨请求缓存验证"}]}
    )

    first = execute_ota_review(
        request,
        tenant_id="tenant_ota",
        catalog=catalog,
        session_factory=engine,
        bump_counter=RecordingBump(),
    )
    second = execute_ota_review(
        request,
        tenant_id="tenant_ota",
        catalog=catalog,
        session_factory=engine,
        bump_counter=RecordingBump(),
    )

    assert [result.id for result in first.results] == ["seg-1"]
    assert [result.id for result in second.results] == ["seg-1"]
    assert first.usage.prompt_tokens == 321
    assert second.usage.prompt_tokens == 0, "第二次应命中缓存，配置/缓存挂载点回归了"
    assert client.call_count == 1

    row = read_feature_usage(
        tenant_id="tenant_ota",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=engine,
    )
    assert row is not None
    assert row["calls"] == 1
    assert row["prompt_tokens"] == 321


def test_shared_cache_survives_different_max_tags(catalog: TagCatalog) -> None:
    """`max_tags` 进缓存 key：换个 max_tags 必须重打，不能拿旧截断结果糊弄。"""

    client = StubClient(response={"polarity": "正向", "tags": []}, prompt_tokens=10)

    for max_labels in (3, 6):
        execute_ota_review(
            OtaReviewBatchRequest.model_validate({"reviews": [{"text": "同一段文本"}]}),
            tenant_id="tenant_ota",
            tagger=_tagger(catalog, client, max_labels=max_labels),
            catalog=catalog,
            bump_counter=RecordingBump(),
        )

    assert client.call_count == 2


# ---------------------------------------------------------------- 计数口径


def test_successful_batch_bumps_app_counter_once(catalog: TagCatalog) -> None:
    """一次请求 = 一次「被使用」，不管里面几条（与 OCR 口径一致）。"""

    bump = RecordingBump()
    _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": f"第{i}条好评，各不相同"} for i in range(5)],
        bump=bump,
    )

    assert bump.keys == [FEATURE_KEY]


def test_placeholder_only_batch_counts_as_used_without_calling_model(
    catalog: TagCatalog,
) -> None:
    """占位符不调模型、直接判中性，但它**是**一次成功请求，该计数。"""

    client = StubClient()
    bump = RecordingBump()

    response = _run(
        catalog=catalog,
        client=client,
        items=[{"text": "-"}, {"text": "此用户未填写评价内容"}],
        bump=bump,
    )

    assert client.call_count == 0
    assert response.ok is True
    assert [item.polarity for item in response.results] == [POLARITY_NEUTRAL, POLARITY_NEUTRAL]
    assert [item.tags for item in response.results] == [[], []]
    assert bump.keys == [FEATURE_KEY]


def test_counter_failure_does_not_break_the_response(catalog: TagCatalog) -> None:
    """热门榜计数是副产物：它炸了不许影响用户拿结果。"""

    def boom(_app_key: str) -> int:
        raise RuntimeError("counter db down")

    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": "还不错"}],
        bump=boom,  # type: ignore[arg-type]
    )

    assert response.ok is True
    assert response.usage.succeeded == 1


# ---------------------------------------------------------------- 同批去重


def test_duplicate_texts_in_one_batch_burn_one_call(catalog: TagCatalog) -> None:
    """200 条评测表里同一条差评复制粘贴很常见：并发下缓存挡不住，靠同批替身。"""

    client = StubClient(
        response={"polarity": "负向", "tags": [{"detail": "上菜慢"}]},
    )

    response = _run(
        catalog=catalog,
        client=client,
        items=[
            {"id": "a", "text": "上菜太慢了"},
            {"id": "b", "text": "上菜太慢了"},
            {"id": "c", "text": "服务还不错"},
        ],
    )

    assert client.call_count == 2  # 重复文本只烧一次
    assert response.usage.total == 3
    assert [item.id for item in response.results] == ["a", "b", "c"]
    # 替身结论被复制，但 id / text 是本条自己的
    assert response.results[0].text == response.results[1].text == "上菜太慢了"
    assert [tag.detail for tag in response.results[1].tags] == ["上菜慢"]


# ---------------------------------------------------------------- 透传字段


def test_channel_and_store_id_echoed_verbatim(catalog: TagCatalog) -> None:
    """`channel` / `store_id` 只回显、不参与判定（为后续渠道聚合预留契约）。"""

    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[
            {"id": "x", "text": "还不错", "channel": "携程", "store_id": "S-001"},
            {"id": "y", "text": "也还行", "channel": "美团"},
            {"id": "z", "text": "挺好吃"},
        ],
    )

    first, second, third = response.results
    assert (first.channel, first.store_id) == ("携程", "S-001")
    assert (second.channel, second.store_id) == ("美团", None)
    assert (third.channel, third.store_id) == (None, None)


def test_duplicate_group_keeps_each_rows_own_channel(catalog: TagCatalog) -> None:
    """去重复制时 channel/store_id 必须换成本条的，不能沿用替身的。"""

    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "负向", "tags": [{"detail": "上菜慢"}]}),
        items=[
            {"id": "a", "text": "上菜太慢了", "channel": "携程", "store_id": "S-1"},
            {"id": "b", "text": "上菜太慢了", "channel": "美团", "store_id": "S-2"},
        ],
    )

    assert (response.results[0].channel, response.results[0].store_id) == ("携程", "S-1")
    assert (response.results[1].channel, response.results[1].store_id) == ("美团", "S-2")


def test_server_generates_id_and_echoes_text(catalog: TagCatalog) -> None:
    """调用方没传 `id` 时按序号生成（`r1` / `r2`…），不能出现空 id。"""

    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": "第一条好评"}, {"text": "第二条好评"}],
    )

    assert [item.id for item in response.results] == ["r1", "r2"]


# ---------------------------------------------------------------- warnings


def test_catalog_version_mismatch_warns_but_does_not_reject(catalog: TagCatalog) -> None:
    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": "还不错"}],
        catalog_version="1099",
    )

    assert response.ok is True
    assert response.catalog_version == catalog.version
    assert any("1099" in warning and catalog.version in warning for warning in response.warnings)


def test_matching_catalog_version_adds_no_warning(catalog: TagCatalog) -> None:
    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": "还不错"}],
        catalog_version=catalog.version,
    )

    assert response.warnings == []


def test_model_info_comes_from_profile(catalog: TagCatalog) -> None:
    response = _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}),
        items=[{"text": "还不错"}],
    )

    assert response.model.feature_key == FEATURE_KEY
    assert response.model.model_id == "deepseek"
    # 响应里**绝不能**出现 api_key
    assert "k-1" not in response.model_dump_json()


# ---------------------------------------------------------------- SpanUsageCollector


def test_collector_ignores_non_usage_events() -> None:
    collector = SpanUsageCollector()

    collector.sink("llm_call_started", {"input_tokens": 999})
    collector.sink("llm.stub", {"input_tokens": 999})

    assert collector.snapshot() == {
        "calls": 0,
        "failed_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
    }


def test_collector_reads_both_field_namings() -> None:
    """真实 `LLMClient` 发 `input_tokens/output_tokens`；对手方 SDK 可能给
    `prompt_tokens/completion_tokens`。两种都得认，否则换个 provider 就静默归零。"""

    collector = SpanUsageCollector()
    collector.sink(
        "llm_call_finished",
        {"status": "success", "input_tokens": 10, "output_tokens": 2},
    )
    collector.sink(
        "llm_call_finished",
        {"status": "success", "prompt_tokens": 20, "completion_tokens": 3},
    )

    assert collector.snapshot() == {
        "calls": 2,
        "failed_calls": 0,
        "prompt_tokens": 30,
        "completion_tokens": 5,
    }


def test_collector_counts_failed_and_non_success() -> None:
    collector = SpanUsageCollector()

    collector.sink("llm_call_failed", {"status": "failed", "input_tokens": 7})
    collector.sink("llm_call_finished", {"status": "error", "input_tokens": 3})

    assert collector.snapshot()["calls"] == 0
    assert collector.snapshot()["failed_calls"] == 2
    assert collector.snapshot()["prompt_tokens"] == 10


def test_collector_take_resets_so_results_are_not_double_counted() -> None:
    collector = SpanUsageCollector()
    collector.sink("llm_call_finished", {"status": "success", "input_tokens": 5})

    first = collector.take()
    second = collector.take()

    assert (first.calls, first.prompt_tokens) == (1, 5)
    assert second.is_empty()
    assert collector.snapshot()["calls"] == 0


def test_collector_is_thread_safe() -> None:
    """worker 线程各记各的，累加不能丢（sink 会在 6 个 worker 里同时被调）。"""

    collector = SpanUsageCollector()
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait(timeout=10)
        for _ in range(50):
            collector.sink("llm_call_finished", {"status": "success", "input_tokens": 1})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    snapshot = collector.snapshot()
    assert snapshot["calls"] == 400
    assert snapshot["prompt_tokens"] == 400


def test_collector_can_be_injected_and_returns_to_zero(catalog: TagCatalog) -> None:
    """外部传入的 collector 用完必须被 `take()` 清零，否则下次请求会重复计数。"""

    collector = SpanUsageCollector()

    _run(
        catalog=catalog,
        client=StubClient(response={"polarity": "正向", "tags": []}, prompt_tokens=11),
        items=[{"text": "还不错"}],
        collector=collector,
    )

    assert collector.snapshot()["prompt_tokens"] == 0


def test_emit_span_event_outside_bound_sink_is_noop() -> None:
    """没 bind sink 时 emit 必须静默（观测不该把正常请求变失败）。"""

    emit_span_event("llm_call_finished", {"input_tokens": 1})


# ---------------------------------------------------------------- 只读视图


def test_catalog_view_counts_match_artifact() -> None:
    view = load_catalog_view()

    assert view.catalog_version == "1203"
    assert view.content_sha1 == "e0dabd52cbc1e48b8a50d8b8b653f373602a4018"
    assert len(view.dimensions) == 7
    assert view.stats["categories"] == 24
    assert view.stats["details"] == 54
    # 前端标签树要 keywords / examples
    first_detail = view.dimensions[0]["categories"][0]["details"][0]
    assert "keywords" in first_detail
    assert "examples" in first_detail
    assert isinstance(first_detail["keywords"], list)


def test_access_view_reports_model_and_limits() -> None:
    view = load_access_view()

    assert view.feature_key == FEATURE_KEY
    assert view.required_scope == "ota-review:run"
    assert view.endpoint_path == "/api/v1/ota-review"
    assert view.docs_path == "/api/v1/docs"
    # 末尾斜杠必须收掉，否则前端拼出 `https://host//api/v1/...`
    assert view.public_base_url == "https://staffdeck.example.com"
    assert view.catalog_version == "1203"
    assert view.max_batch == 200
    assert view.max_chars == 1500
    assert view.max_labels == 6
    assert view.model_id == "deepseek"


def test_access_view_stays_openable_when_model_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型没配时弹窗仍要能打开并说明原因，而不是整页白屏。"""

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OtaReviewError(
            503, "FEATURE_MODEL_NOT_CONFIGURED", "功能 ota-review 的模型未配置完整：model 为空"
        )

    monkeypatch.setattr(service_module, "resolve_feature_profile", boom)

    view = load_access_view()

    assert view.model_id == ""
    assert view.model == ""
    assert any("model 为空" in warning for warning in view.warnings)
    # 标签库信息照常给（两者互不依赖）
    assert view.catalog_version == "1203"


def test_access_view_warns_when_catalog_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = Path(tempfile.mkdtemp(prefix="ota_missing_view_")) / "nope.json"
    monkeypatch.setattr(
        service_module, "get_settings",
        lambda: FakeSettings(ota_review_catalog_path=str(missing)),
    )

    try:
        view = load_access_view()
    finally:
        shutil.rmtree(missing.parent, ignore_errors=True)

    assert view.catalog_version == ""
    assert view.content_sha1 == ""
    assert any("标签库文件不存在" in warning for warning in view.warnings)


def test_access_view_warns_on_plaintext_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """明文 key 必须在弹窗里可见，且**只出现一次**。

    措辞的唯一来源是 `feature_model_warnings`（它会区分「文件被 git 跟踪」
    「权限过宽」给不同建议）。服务层如果自己再拼一句，用户会看到两条意思相近、
    处置建议长度不同的告警，不知道该信哪条。
    """

    plaintext_warning = (
        "model_profiles.json 里 features.ota-review.api_key 是明文，"
        "且该文件已被 git 跟踪——请改成 ${ENV_NAME} 引用并把真实 key 放环境变量"
    )
    profile = _profile()
    profile.api_key_source = "plaintext"
    monkeypatch.setattr(service_module, "resolve_feature_profile", lambda *a, **k: profile)
    monkeypatch.setattr(
        service_module, "feature_model_warnings", lambda *a, **k: [plaintext_warning]
    )

    view = load_access_view()

    assert view.warnings.count(plaintext_warning) == 1
    assert sum(1 for warning in view.warnings if "明文" in warning) == 1


def test_access_view_does_not_duplicate_security_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两条不同的安全告警各自出现一次，不是被拼成一条也不是各来两遍。"""

    warnings = [
        "model_profiles.json 里 features.ota-review.api_key 是明文，且该文件已被 git 跟踪",
        "model_profiles.json 的权限过宽（建议 chmod 600）：0o644",
    ]
    monkeypatch.setattr(service_module, "feature_model_warnings", lambda *a, **k: warnings)

    view = load_access_view()

    assert view.warnings == warnings


# ---------------------------------------------------------------- 真调模型


@real_model
def test_real_model_end_to_end_records_tokens(
    engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不 mock 任何东西：真读标签库、真解配置、真调网关、真写用量表。

    这条是「`prompt_tokens > 0` 在真实调用里成立」的最终证据——stub 用例只能
    证明服务层把 sink 传对了，证明不了真实 `LLMClient` 的 span 字段名没变。

    必须把 autouse fixture 里替换掉的那三个解析函数**改回真的**，否则这里调的是
    `object()` 假配置（更糟：假配置会让用例「通过」而实际没连网关）。

    固定 `batch_size=1` 走等价性护栏分支（§9）：`prompts/tagger.md` 逐字不变、
    只描述单条契约，真模型收到 `{"items": ...}` 会回成单条形状触发整批回退
    （每次多烧调用次数）；这条用例守的是 token 采集链路，不是批量契约。
    """

    monkeypatch.setattr(service_module, "resolve_feature_profile", real_resolve_feature_profile)
    monkeypatch.setattr(service_module, "resolve_feature_model", real_resolve_feature_model)
    monkeypatch.setattr(service_module, "feature_model_warnings", real_feature_model_warnings)
    monkeypatch.setattr(
        service_module,
        "get_settings",
        lambda: FakeSettings(ota_review_prompt_batch_size=1),
    )

    catalog = TagCatalog.get()
    response = execute_ota_review(
        OtaReviewBatchRequest.model_validate(
            {
                "reviews": [
                    {"text": "停车很方便，就是上菜太慢"},
                    {"text": "菜品很新鲜，服务员也热情"},
                ]
            }
        ),
        tenant_id="tenant_real",
        catalog=catalog,
        session_factory=engine,
        bump_counter=RecordingBump(),
    )

    assert response.ok is True, [item.error for item in response.results]
    assert response.model.model == "deepseek-v4.1-flash-1017"
    # 跨线程 sink 真的采到了
    assert response.usage.prompt_tokens > 0
    assert response.usage.completion_tokens > 0

    row = read_feature_usage(
        tenant_id="tenant_real",
        feature_key=FEATURE_KEY,
        model_id=response.model.model_id,
        session_factory=engine,
    )
    assert row is not None
    assert row["prompt_tokens"] > 0
    assert row["calls"] == 2