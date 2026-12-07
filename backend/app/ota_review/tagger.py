"""打标核心：单条流水线 + **确定性后处理 6 步** + 批量并发。

## 业务口径（唯一权威，其他模块不得复述）

1. 整条评价只有一个极性结论（不是每个标签各带方向）；
2. **含任何负面内容即负向**，混合评价也算负向；
3. 中性时 `tags` 必须是 `[]`；
4. **极性与标签解耦**：标签库没覆盖到的方面（订座、停车、消费券…）照样要判对
   极性，标签可以为空；绝不能「挑不出标签就判中性」；
5. 单条最多 6 个标签；
6. 占位符（`-` / `——` / `无` / `此用户未填写评价内容` …）直接判中性，**不调模型**。

## 两个历史缺陷，本模块必须修掉

**D-1（混合评价的方向矛盾）**：模型判了负向，却顺手挑了正向标签（或反之）。
旧脚本 `scripts/label_reviews_llm.py` 不做方向过滤，于是响应里会出现
「负向 + 菜品种类丰富」这种自相矛盾的组合，下游按标签聚合时方向就错了。
本模块第 3 步**丢标签不丢极性**：负向丢正向标签、正向丢负向标签。

**D-2（中性被判成正向）**：旧脚本有一句
`elif result.polarity == POLARITY_NEU and result.labels: result.polarity = POLARITY_POS`
——「模型说中性但给了标签」就改判正向。这句话把「标签库没覆盖到」的客观陈述
（`"餐厅在二楼，晚上七点营业"` 偶尔会被塞一个 `环境整体佳`）变成了正向。
本模块**禁止这条路径**：中性就是中性，最终中性则清空标签。有 grep 级单测守着。

## 后处理顺序不可调

| 步 | 动作 | 对应修正 |
| --- | --- | --- |
| 1 | 极性归一（`负面/negative/负` → 负向；其余 → 中性） | — |
| 2 | 标签洗白（`detail` 精确命中 + 去重 + 保原顺序） | — |
| 3 | 负向优先收紧：洗白后的标签里存在任一负向 → 强制负向 | — |
| 4 | **方向过滤**：按最终极性丢反方向标签，**丢标签不丢极性** | **D-1** |
| 5 | **禁止**「中性 + 有标签 → 正向」；最终中性则清空标签 | **D-2** |
| 6 | 截断到 `max_labels`（默认 6） | — |

**③ 与 ④ 的顺序不是笔误**（`docs/ota-review/ARCH.md` 把它们列成 ③过滤/④收紧，
这里故意反过来）：两条不变量必须同时成立——

* (a) 出现任何负向标签 → 整条负向（业务口径「含负面即负向」）；
* (b) 负向不许留正向标签、正向不许留负向标签（D-1）。

若先按**模型给的**极性过滤，`{"polarity":"正向","tags":["口味欠佳"]}` 会先被滤成
「正向 + 空标签」，负面内容就此消失，违反 (a)。所以必须先用**未过滤的全集**收紧
极性，再按**最终**极性过滤——这也是唯一同时满足 (a)(b) 的顺序。

改动这个文件里的 prompt 或任一步后处理 → **必须**升 `TAGGER_VERSION`
（`app/ota_review/__init__.py`），否则缓存会把旧结果原样喂回来。
历史上踩过两次：缓存命中时耗时 0.0s 就是信号。

## 缓存

key = `tagger_version|catalog_content_sha1|model|sha1(text)|max_tags`。
带 `model` 是因为换模型必须重打；带 `catalog_content_sha1` 是因为标签库改了
旧结论可能不再成立；带 `max_tags` 是因为截断数影响输出。
缓存是**进程内 LRU**，跨请求共享，不落盘（重启即失效，符合「标签库热更」语义）。

## 线程与 ContextVar

`tag_many()` 用 `ThreadPoolExecutor`（执行单元是「一条」或「一整批」，见
`_run_batch_unit`）。**`bind_span_sink` 用的是 ContextVar，
不会传播进工作线程**——若只在主线程 bind，worker 里所有 span 都拿不到 sink，
`prompt_tokens` 会永远为 0 而没人报错。所以 `tag_many()` 接受一个
`sink_factory`，在**每个执行单元的线程内**调用它并用 `bind_span_sink` 包住
单条/批量打标（见 `_run_batch_unit`）。T4 阶段还没有 `SpanUsageCollector`，
参数先留好；T6 直接把 collector 的 sink 传进来即可，不需要再改这里。

## 批量送评（ARCH-batch-prompt）

`tag_many()` 把未命中缓存且去重后的替身按 `batch_size` 切批、`batch_chars`
累计超限提前切批，每批一次调用：user message 为
`{"items": [...], "output_contract": ...}`，返回 `{"results": [...]}`，按**显式
index** 对齐解析（缺项失败 / 重号保首次 / 越界丢弃，均不整批作废）；整批解析
失败（含「一条可用结果都没有」）才回退逐条各重试一次。
`prompts/tagger.md` 逐字不变——这是 provider prefix cache 命中的前提，
也是 batch_size=1 等价性护栏的同一根红线；批量契约因此只能写在 user message 的
`output_contract` 里（见 `BATCH_OUTPUT_CONTRACT`）。批量成功后逐条按原文回写缓存，
缓存键构成与单条路径完全一致。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.llm.client import LLMClient, LLMError
from app.observability.spans import SpanSink, bind_span_sink
from app.ota_review import (
    FEATURE_KEY,
    POLARITY_NEGATIVE,
    POLARITY_NEUTRAL,
    POLARITY_POSITIVE,
    TAGGER_VERSION,
)
from app.ota_review.catalog import TagCatalog, TagDetail
from app.ota_review.model_profile import OtaReviewError, resolve_feature_model
from app.ota_review.schemas import ReviewResult, ReviewTag

#: LLM operation 标识：`output_policy` 按它查 timeout / thinking / json_repair。
LLM_OPERATION = "agent_app.ota_review"

#: system prompt 的模板文件（与 `TAGGER_VERSION` 绑定，改它必须升版本）。
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "tagger.md"

#: 无实际内容、直接判中性的占位符（与原脚本口径一致，只增不改）。
PLACEHOLDER_TEXTS: frozenset[str] = frozenset(
    {
        "-",
        "--",
        "——",
        "———",
        "无",
        "无内容",
        "没有",
        "暂无",
        "暂无评价",
        "无评价",
        "此用户未填写评价内容",
        "该用户未填写评价",
        "用户未填写评价内容",
        "此用户没有填写评价",
        "系统默认好评",
    }
)

#: 空白归一：把连续空格/制表/全角空格压成单个空格（保留换行，结构化评价靠它分段）。
_WS_RE = re.compile(r"[ \t\u3000]+")

#: 极性归一映射（模型可能回英文或「正面/负面」，第 1 步就收敛掉）。
_POLARITY_ALIASES: dict[str, str] = {
    POLARITY_POSITIVE: POLARITY_POSITIVE,
    "正面": POLARITY_POSITIVE,
    "positive": POLARITY_POSITIVE,
    "pos": POLARITY_POSITIVE,
    "正": POLARITY_POSITIVE,
    POLARITY_NEGATIVE: POLARITY_NEGATIVE,
    "负面": POLARITY_NEGATIVE,
    "negative": POLARITY_NEGATIVE,
    "neg": POLARITY_NEGATIVE,
    "负": POLARITY_NEGATIVE,
    POLARITY_NEUTRAL: POLARITY_NEUTRAL,
    "中立": POLARITY_NEUTRAL,
    "neutral": POLARITY_NEUTRAL,
    "neu": POLARITY_NEUTRAL,
}

DEFAULT_MAX_CHARS = 1500
DEFAULT_MAX_LABELS = 6
DEFAULT_CONCURRENCY = 6
DEFAULT_CACHE_SIZE = 2048

#: 一次批量调用默认装多少条（与 `ota_review_prompt_batch_size` 的默认值一致）。
DEFAULT_PROMPT_BATCH_SIZE = 20
#: 批内待送文本累计字符兜底（与 `ota_review_prompt_batch_chars` 的默认值一致）。
DEFAULT_PROMPT_BATCH_CHARS = 6000

#: 批量解析缺项时该条的失败文案（§3，服务层与测试都按它识别「模型漏回」）。
MISSING_RESULT_MESSAGE = "结果缺失：模型未返回该行"

#: 批量 user message 里的**输出契约**。
#:
#: 为什么契约必须写在 user message 而不是 system prompt：`prompts/tagger.md`
#: 只描述单条契约（输出 `{"polarity":...}`），逐字不改是 provider prefix cache
#: 命中的前提（见文件头「批量送评」）。真模型收到 `{"items":[...]}` 却没有契约时，
#: 会按 system prompt 回一个单条对象——`_run_batch` 拿不到 `results` 数组，整批
#: 回退逐条，每批白烧一次调用（2026-12-07 用现网模型实测：2 条 / 20 条批量请求
#: 均只回单条对象）。把契约放进 user message 后同一模型稳定返回 `results` 数组。
BATCH_OUTPUT_CONTRACT = (
    "这是多条评价的批量标注任务。请只输出一个 JSON 对象，格式为 "
    '{"results":[{"index":0,"polarity":"正向|负向|中性","reason":"一句话依据",'
    '"tags":[{"detail":"明细名"}]}]}。'
    "results 必须与 items 一一对应、条数相同；每条都要带回它在 items 里的整数 index，"
    "不要漏项、不要合并，也不要把多条评价并成一条结论。"
)

logger = logging.getLogger(__name__)

#: 失败信息前缀：服务层据此判断「上游类错误」并决定是否升级 5xx。
UPSTREAM_ERROR_MARK = "MODEL_UPSTREAM_ERROR"
TIMEOUT_ERROR_MARK = "MODEL_TIMEOUT"


class TaggerError(OtaReviewError):
    """打标层的错误（单条失败会被装进 `ReviewResult.error`，不抛出）。"""


@dataclass
class TagOneOutcome:
    """`tag_one` 的完整产出（含未进响应的内部诊断字段）。"""

    result: ReviewResult
    #: 是否真的调用了模型（占位符 / 缓存命中 / 同批去重 都为 False）。服务层据此统计 calls。
    called_model: bool = False
    cached: bool = False
    #: 同批内有完全相同的文本，本条复用了另一条的结论（没为此再调一次模型）。
    deduped: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _PendingItem:
    """待送模型的一个条目（已截断的送评文本 + 截断标记 + 全局下标）。"""

    index: int  # tag_many 入参里的全局下标（不是批内 index）
    text: str  # 送评文本（归一化 + 按 max_chars 截断）
    truncated: bool


@dataclass(frozen=True)
class _BatchUnit:
    """一次模型调用装下的条目。

    长度 > 1 → 批量路径（`{"items": [...]}` user message + `results` 解析器）；
    长度 == 1 → 既有单条分支（`{"text": ...}`，batch_size=1 等价性护栏）。
    """

    entries: tuple[_PendingItem, ...]


# ---------------------------------------------------------------- LRU 缓存


class ResponseCache:
    """进程内 LRU（线程安全）。key 含 tagger 版本 + 标签库指纹 + 模型 + 文本 + max_tags。"""

    def __init__(self, maxsize: int = DEFAULT_CACHE_SIZE) -> None:
        self._store: OrderedDict[str, TagOneOutcome] = OrderedDict()
        self._lock = threading.Lock()
        self._maxsize = max(1, maxsize)
        self._hits = 0
        self._misses = 0

    def get(self, key: str) -> TagOneOutcome | None:
        with self._lock:
            if key not in self._store:
                self._misses += 1
                return None
            value = self._store.pop(key)
            self._store[key] = value  # 命中即提到队尾
            self._hits += 1
            return value

    def put(self, key: str, value: TagOneOutcome) -> None:
        with self._lock:
            self._store[key] = value
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"size": len(self._store), "hits": self._hits, "misses": self._misses}


# ---------------------------------------------------------------- 打标器


class Tagger:
    """单条打标流水线 + 批量并发。

    `client_factory` 是**有状态**的注入点：单测传 stub 就能断言「模型被调了几次」；
    生产由服务层传 `lambda: LLMClient(resolve_feature_model(feature_key))`
    （或直接传已构造好的 client 的固定工厂，避免每条都重新解析配置）。
    """

    def __init__(
        self,
        catalog: TagCatalog,
        *,
        client_factory: Callable[[], Any],
        max_chars: int = DEFAULT_MAX_CHARS,
        max_labels: int = DEFAULT_MAX_LABELS,
        batch_size: int = DEFAULT_PROMPT_BATCH_SIZE,
        batch_chars: int = DEFAULT_PROMPT_BATCH_CHARS,
        cache: ResponseCache | None = None,
        prompt_path: Path | None = None,
    ) -> None:
        self.catalog = catalog
        self.client_factory = client_factory
        self.max_chars = max(1, int(max_chars))
        self.max_labels = max(1, int(max_labels))
        # 批量送评（§5）：batch_size=1 时逐字走既有单条分支（等价性护栏）。
        self.batch_size = max(1, int(batch_size))
        self.batch_chars = max(1, int(batch_chars))
        self.cache = cache if cache is not None else ResponseCache()
        self._prompt_path = prompt_path or PROMPT_PATH
        # 每个 Tagger 实例共享一个 client（构造开销大：SDK + 连接池）
        self._client: Any | None = None
        self._client_lock = threading.Lock()
        self._prompt_lock = threading.Lock()
        self._system_prompt: str | None = None

    # ------------------------------------------------------------ prompt

    @property
    def system_prompt(self) -> str:
        """渲染后的 system prompt（含标签目录 + few-shot 例句）。

        目录与例句来自 `catalog` 的两个隔离入口；`keywords` 永不进来（成本红线）。
        """
        with self._prompt_lock:
            if self._system_prompt is None:
                template = self._prompt_path.read_text(encoding="utf-8")
                self._system_prompt = (
                    template.replace("{{max_labels}}", str(self.max_labels))
                    .replace("{{catalog}}", self.catalog.prompt_catalog())
                    .replace("{{examples}}", self.catalog.prompt_examples())
                    .strip()
                )
            return self._system_prompt

    def reset_prompt(self) -> None:
        """清掉 prompt 缓存（标签库热更或改 max_labels 后调用）。"""
        with self._prompt_lock:
            self._system_prompt = None

    # ------------------------------------------------------------ client

    def _get_client(self) -> Any:
        with self._client_lock:
            if self._client is None:
                self._client = self.client_factory()
            return self._client

    def _client_or_raise(self) -> Any:
        """取 client，把构造期的非业务异常翻译成 503。

        `resolve_feature_model()` 自己会抛 `OtaReviewError(503)`（配置不完整），
        原样往上抛；其他异常（SDK 初始化失败、网络栈问题）说明环境不可用，
        也统一成 503 —— 这属于「整批都调不了」，不能变成单条失败。
        """
        try:
            return self._get_client()
        except OtaReviewError:
            raise
        except Exception as exc:  # 客户端构造失败属于配置/环境问题，翻译成 503
            raise TaggerError(
                503, "MODEL_CLIENT_UNAVAILABLE", _describe_exception(exc)
            ) from exc

    # ------------------------------------------------------------ 单条

    def tag_one(
        self,
        item: Any,
        *,
        review_id: str | None = None,
        sink: SpanSink | None = None,
    ) -> ReviewResult:
        """打一条。**不抛异常**：任何失败都进 `ReviewResult.error`（失败隔离的基石）。"""
        return self.tag_one_detail(item, review_id=review_id, sink=sink).result

    def tag_one_detail(
        self,
        item: Any,
        *,
        review_id: str | None = None,
        sink: SpanSink | None = None,
    ) -> TagOneOutcome:
        """`tag_one` 的完整版本，额外返回「是否调了模型 / 是否命中缓存」。"""
        identifier, raw_text, channel, store_id = _unpack_item(item, review_id)
        text = normalize_text(raw_text)
        result = ReviewResult(id=identifier, text=text, channel=channel, store_id=store_id)

        # ① 占位符 / 空文本 → 中性，不调模型
        if is_placeholder(text):
            result.polarity = POLARITY_NEUTRAL
            result.tags = []
            result.reason = "空文本或占位符，直接判中性"
            return TagOneOutcome(result=result, called_model=False)

        # ② 截断（标 truncated，不报错）
        if len(text) > self.max_chars:
            result.text = text[: self.max_chars]
            result.truncated = True
        cache_text = result.text

        # ③ 缓存查（key 含版本 / 标签库指纹 / 模型 / 文本 / max_tags）
        #
        # 这里必须**先**拿到 client 再算 key：key 里要带实际模型名，而 client 是懒构造的。
        # 若在 client 还没构造时算 key，模型名会退化成 "unknown"，写缓存用 "unknown"、
        # 读缓存用真模型名，缓存永远不命中（每次重复烧 token，且无人报错）。
        client = self._client_or_raise()
        cache_key = self._cache_key(cache_text, client)
        cached = self.cache.get(cache_key)
        if cached is not None:
            return TagOneOutcome(
                result=_clone_result(cached.result, identifier=identifier, text=text,
                                    channel=channel, store_id=store_id),
                called_model=False,
                cached=True,
                raw=cached.raw,
            )

        # ④ 调模型（generate_json 已内置 JSON 修复重试，这里不写任何解析器）
        try:
            payload = self._call_model(client, cache_text, sink=sink)
        except OtaReviewError:
            # 配置类错误（503）不该被当成「单条失败」吞掉——整批都调不了。
            raise
        except Exception as exc:  # noqa: BLE001 —— 单条失败必须被隔离
            result.polarity = None
            result.tags = []
            result.error = _describe_exception(exc)
            return TagOneOutcome(result=result, called_model=True)

        # ⑤ 确定性后处理 6 步
        polarity, tags, reason, low_confidence = postprocess(
            payload,
            catalog=self.catalog,
            max_labels=self.max_labels,
        )
        result.polarity = polarity
        result.tags = tags
        result.reason = reason
        result.low_confidence = low_confidence

        outcome = TagOneOutcome(
            result=result,
            called_model=True,
            raw=payload if isinstance(payload, dict) else {},
        )
        self.cache.put(cache_key, outcome)
        return outcome

    # ------------------------------------------------------------ 模型调用

    def _call_model(self, client: Any, text: str, *, sink: SpanSink | None = None) -> Any:
        """`generate_json(SYSTEM_PROMPT, {"text": ...})`，返回已解析的对象。

        思考模式、超时、json_repair 次数由 `output_policy` 按 operation 决定，
        这里不重复设置（唯一例外是 extra_body 的 thinking，由 model_profile 填）。
        """
        # 延迟导入：把 llm_operation 的作用域限制在真正调用期间
        from app.observability.spans import llm_operation

        with _bind_sink(sink), llm_operation(LLM_OPERATION):
            return client.generate_json(self.system_prompt, {"text": text})

    def _call_model_batch(
        self, client: Any, texts: Sequence[str], *, sink: SpanSink | None = None
    ) -> Any:
        """批量调用（§2）：user message 为
        `{"items": [{"index": 0, "text": ...}, ...], "output_contract": ...}`。

        system prompt 仍逐字用 `prompts/tagger.md` 原文——这是 provider prefix cache
        命中的前提，**绝不为批量模式改写一个字**。批内 index 从 0 起连续编号
        （与全局行号解耦，避免模型见到大数字出错）。

        `output_contract` 是批量契约的唯一载体（见 `BATCH_OUTPUT_CONTRACT`）：
        system prompt 只描述单条输出，不把「回 `results` 数组」写进 user message
        的话，真模型会按 system prompt 回单条对象，整批走回退。
        """
        from app.observability.spans import llm_operation

        payload = {
            "items": [
                {"index": position, "text": text}
                for position, text in enumerate(texts)
            ],
            "output_contract": BATCH_OUTPUT_CONTRACT,
        }
        with _bind_sink(sink), llm_operation(LLM_OPERATION):
            return client.generate_json(self.system_prompt, payload)

    # ------------------------------------------------------------ 批量

    def tag_many(
        self,
        items: Sequence[Any],
        *,
        concurrency: int = DEFAULT_CONCURRENCY,
        sink_factory: Callable[[], SpanSink] | None = None,
        review_id_prefix: str = "r",
    ) -> list[TagOneOutcome]:
        """批量打标，顺序与入参**严格一致**（前端按下标渲染结果）。

        `sink_factory` 在**每个执行单元的线程内**调用（`bind_span_sink` 是 ContextVar，
        不会传播进 `ThreadPoolExecutor` 的子线程）。T6 传 `SpanUsageCollector`
        的 sink 进来即可；本阶段传 None 就不采集 span。

        **同批替身去重**：并发跑同一批时，A 条的结果还没进缓存 B 条就已经发出去了，
        缓存对同批内重复文本不起作用——重复的原文会被重复烧 token（200 条评测表里
        同一条差评复制粘贴很常见）。所以这里先按归一化文本分组，每组只跑第一条
        （替身），其余条目复用它的结论、只把 `id` / `text` / `channel` / `store_id`
        换成本条的。替身选组内**首次出现**的下标，保证「谁是替身」是确定的。

        **批量送评（ARCH-batch-prompt）**：替身里缓存命中的条目直接取缓存结果、
        不参与拼批（不占 index、不占 chars 配额，§6）；其余条目按 `batch_size`
        切批、按 `batch_chars` 累计超限提前切批，每批一次调用返回 `results` 数组，
        显式 index 对齐解析（缺项/重号/越界逐条降级，§3），整批解析失败或
        「零可用结果」才回退逐条各重试一次（§4）。`batch_size=1` 时所有单元都是
        单条单元，逐字走既有单条分支（§9 等价性护栏）。
        """
        identifiers = [_identifier_at(index, review_id_prefix) for index in range(len(items))]
        outcomes: list[TagOneOutcome | None] = [None] * len(items)

        # 占位符 / 空文本先在主线程判掉：不占 worker，也不进模型队列
        pending: list[int] = []
        for index, item in enumerate(items):
            _identifier, raw_text, _channel, _store_id = _unpack_item(
                item, identifiers[index]
            )
            if is_placeholder(normalize_text(raw_text)):
                outcomes[index] = self.tag_one_detail(
                    item, review_id=identifiers[index], sink=None
                )
            else:
                pending.append(index)

        # 同批替身分组：归一化文本 → 组内下标列表（保序）
        groups: dict[str, list[int]] = {}
        for index in pending:
            _identifier, raw_text, _channel, _store_id = _unpack_item(
                items[index], identifiers[index]
            )
            key = normalize_text(raw_text)[: self.max_chars]
            groups.setdefault(key, []).append(index)

        representatives = [indices[0] for indices in groups.values()]
        duplicates = {
            index: indices[0] for indices in groups.values() for index in indices[1:]
        }

        if representatives:
            # 这里必须先拿到 client：缓存 key 与批量调用都要用实际模型名，
            # 且配置类错误（503）要在主线程立刻抛，而不是让每个单元各失败一次。
            client = self._client_or_raise()

            # ① 缓存命中的替身直接取结果，不参与拼批（§6：不占 index / chars 配额）
            to_run: list[_PendingItem] = []
            for index in representatives:
                # 缓存命中也要用**本条自己的 id**（`ReviewItem.id` 原样回显契约）：
                # 这里曾误用序号 `identifiers[index]`，热缓存下导入任务按
                # `{job.id}:{row_index}` 回填会全部查不到 → 整批行被标失败。
                identifier, raw_text, channel, store_id = _unpack_item(
                    items[index], identifiers[index]
                )
                text = normalize_text(raw_text)
                truncated = len(text) > self.max_chars
                batch_text = text[: self.max_chars]
                cached = self.cache.get(self._cache_key(batch_text, client))
                if cached is not None:
                    outcomes[index] = TagOneOutcome(
                        result=_clone_result(
                            cached.result,
                            identifier=identifier,
                            text=text,
                            channel=channel,
                            store_id=store_id,
                        ),
                        called_model=False,
                        cached=True,
                        raw=cached.raw,
                    )
                else:
                    to_run.append(
                        _PendingItem(index=index, text=batch_text, truncated=truncated)
                    )

            # ② 切批：batch_size 条数上限 + batch_chars 累计字符兜底（§5）
            units = _split_batch_units(
                to_run, batch_size=self.batch_size, batch_chars=self.batch_chars
            )
            if units:
                workers = max(1, min(int(concurrency or 1), len(units)))
                if workers == 1:
                    for unit in units:
                        for index, outcome in _run_batch_unit(
                            self, unit, items, identifiers, client, sink_factory
                        ).items():
                            outcomes[index] = outcome
                else:
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        futures = [
                            pool.submit(
                                _run_batch_unit,
                                self,
                                unit,
                                items,
                                identifiers,
                                client,
                                sink_factory,
                            )
                            for unit in units
                        ]
                        for future in futures:
                            for index, outcome in future.result().items():
                                outcomes[index] = outcome

        # 复制替身的结论（用本条自己的 id / 原文 / 透传字段）
        for index, representative in duplicates.items():
            _identifier, raw_text, channel, store_id = _unpack_item(
                items[index], identifiers[index]
            )
            # 本条自己的 id 优先（调用方传了 `id` 就必须原样回显）；没传才用序号
            own_identifier = _identifier
            source = outcomes[representative]
            if source is None:  # 理论上不可达；防御性兜底不静默跳条
                outcomes[index] = self.tag_one_detail(
                    items[index], review_id=own_identifier
                )
                continue
            outcomes[index] = TagOneOutcome(
                result=_clone_result(
                    source.result,
                    identifier=own_identifier,
                    text=normalize_text(raw_text),
                    channel=channel,
                    store_id=store_id,
                ),
                called_model=False,
                cached=False,
                deduped=True,
                raw=source.raw,
            )

        return [outcome for outcome in outcomes if outcome is not None]

    # ------------------------------------------------------------ 批量单元

    def _run_batch(
        self,
        unit: _BatchUnit,
        items: Sequence[Any],
        identifiers: Sequence[str],
        client: Any,
        *,
        sink: SpanSink | None = None,
    ) -> dict[int, TagOneOutcome]:
        """跑一个批量单元：一次调用 + 显式 index 对齐解析 + 逐条缓存回写（§3/§6）。

        返回 `{全局下标: outcome}`。单条失败（缺项）不触发回退；只有解析层面的
        整批失败——模型调用异常 / 返回不是 JSON 对象 / 没有 `results` 数组 /
        `results` 里**一条可用结果都没有**（空数组、全部缺 index 或越界）——
        才回退逐条路径各重试一次（§4）。
        """
        texts = [entry.text for entry in unit.entries]
        try:
            raw = self._call_model_batch(client, texts, sink=sink)
        except OtaReviewError:
            # 配置类错误（503）整批都调不了，往上抛（与单条路径同一口径）。
            raise
        except Exception as exc:  # noqa: BLE001 —— 整批调用失败 → 回退逐条
            logger.warning(
                "ota review batch call failed, falling back to per-item: %s",
                _describe_exception(exc),
            )
            return self._fallback_single(unit, items, identifiers, sink=sink)

        results = raw.get("results") if isinstance(raw, dict) else None
        if not isinstance(results, list):
            logger.warning(
                "ota review batch output has no results array, falling back to "
                "per-item (size=%d)",
                len(texts),
            )
            return self._fallback_single(unit, items, identifiers, sink=sink)

        # 显式 index 对齐（§3）：重号→保首次、越界/无效→丢弃，都只记 warning；
        # 漏项不在解析阶段处理，落到下面逐条失败。
        mapped: dict[int, dict[str, Any]] = {}
        for entry in results:
            if not isinstance(entry, dict):
                logger.warning("ota review batch dropped a non-object result entry")
                continue
            position = entry.get("index")
            if (
                not isinstance(position, int)
                or isinstance(position, bool)
                or position < 0
                or position >= len(texts)
            ):
                logger.warning(
                    "ota review batch dropped out-of-range index %r (size=%d)",
                    position,
                    len(texts),
                )
                continue
            if position in mapped:
                logger.warning(
                    "ota review batch duplicate index %d; keeping the first result",
                    position,
                )
                continue
            mapped[position] = entry

        # 一条可用结果都没有 = 解析层面的整批失败（§4）：`results: []`、模型忘了
        # 回 index、或 index 全是字符串/越界。此时若按 §3 逐条降级，整批会全部落
        # 「结果缺失」且**不重试**——对「只会单条形状」的模型本来回退一次就能救回
        # 全部条目。部分可用时仍按 §3 逐条降级，不回退。
        if not mapped:
            logger.warning(
                "ota review batch produced no usable result, falling back to "
                "per-item (size=%d)",
                len(texts),
            )
            return self._fallback_single(unit, items, identifiers, sink=sink)

        produced: dict[int, TagOneOutcome] = {}
        for position, entry_item in enumerate(unit.entries):
            identifier, _raw_text, channel, store_id = _unpack_item(
                items[entry_item.index], identifiers[entry_item.index]
            )
            result = ReviewResult(
                id=identifier,
                text=entry_item.text,
                channel=channel,
                store_id=store_id,
                truncated=entry_item.truncated,
            )
            payload = mapped.get(position)
            if payload is None:
                # 缺项：该条按现有失败口径落库，其余条目照常（§3，不整批作废）
                result.polarity = None
                result.tags = []
                result.error = MISSING_RESULT_MESSAGE
                produced[entry_item.index] = TagOneOutcome(result=result, called_model=True)
                continue
            polarity, tags, reason, low_confidence = postprocess(
                payload,
                catalog=self.catalog,
                max_labels=self.max_labels,
            )
            result.polarity = polarity
            result.tags = tags
            result.reason = reason
            result.low_confidence = low_confidence
            outcome = TagOneOutcome(
                result=result,
                called_model=True,
                raw=payload if isinstance(payload, dict) else {},
            )
            # 逐条按其原文回写进程缓存（键构成与单条路径完全一致，§6）
            self.cache.put(self._cache_key(entry_item.text, client), outcome)
            produced[entry_item.index] = outcome
        return produced

    def _fallback_single(
        self,
        unit: _BatchUnit,
        items: Sequence[Any],
        identifiers: Sequence[str],
        *,
        sink: SpanSink | None = None,
    ) -> dict[int, TagOneOutcome]:
        """整批解析失败 → 回退到逐条路径（batch_size=1 分支），每条各重试一次（§4）。

        回退调用与批量调用共用同一 `system_prompt` 与缓存键生成逻辑
        （`tag_one_detail` 内部就是那条路径）。
        """
        produced: dict[int, TagOneOutcome] = {}
        for entry in unit.entries:
            produced[entry.index] = self.tag_one_detail(
                items[entry.index], review_id=identifiers[entry.index], sink=sink
            )
        return produced

    # ------------------------------------------------------------ 缓存 key

    def _cache_key(self, text: str, client: Any | None = None) -> str:
        """缓存 key：`TAGGER_VERSION|catalog_sha1|model|sha1(text)|max_labels`。

        `client` 必须传入已构造的实例；缺省回落到 `self._client`（已构造时等价）。
        两个都没有时模型名退化成 `"unknown"`——只出现在调试场景，正常路径
        `tag_one_detail` 一定先 `_client_or_raise()` 再算 key，不会踩到。
        """
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
        model = _client_model_name(client if client is not None else self._client)
        return "|".join(
            (
                TAGGER_VERSION,
                self.catalog.content_sha1,
                model,
                digest,
                str(self.max_labels),
            )
        )


# ---------------------------------------------------------------- worker


def _split_batch_units(
    pending: list[_PendingItem],
    *,
    batch_size: int,
    batch_chars: int,
) -> list[_BatchUnit]:
    """切批（§5）：条数上限 + 累计字符兜底，超限即提前切批。

    单条文本超长不再切（一条就是一条，它的送评文本已按 `max_chars` 截断过），
    只会独占一个单元；独占单元若只有它自己，走单条分支（与 batch_size=1 等价）。
    """
    limit = max(1, int(batch_size))
    char_cap = max(1, int(batch_chars))
    units: list[_BatchUnit] = []
    current: list[_PendingItem] = []
    used = 0
    for item in pending:
        would_exceed = used + len(item.text) > char_cap
        if current and (len(current) >= limit or would_exceed):
            units.append(_BatchUnit(entries=tuple(current)))
            current = []
            used = 0
        current.append(item)
        used += len(item.text)
    if current:
        units.append(_BatchUnit(entries=tuple(current)))
    return units


def _run_batch_unit(
    tagger: Tagger,
    unit: _BatchUnit,
    items: Sequence[Any],
    identifiers: Sequence[str],
    client: Any,
    sink_factory: Callable[[], SpanSink] | None,
) -> dict[int, TagOneOutcome]:
    """跑一个执行单元（单条或一整批），返回 `{全局下标: outcome}`。

    **在这里** bind sink（ContextVar 不跨线程）：单条分支与批量分支的
    token 采集都要靠它，漏绑会让 `prompt_tokens` 静默为 0。
    """
    sink = sink_factory() if sink_factory is not None else None
    if len(unit.entries) == 1:
        entry = unit.entries[0]
        outcome = tagger.tag_one_detail(
            items[entry.index], review_id=identifiers[entry.index], sink=sink
        )
        return {entry.index: outcome}
    return tagger._run_batch(unit, items, identifiers, client, sink=sink)


@contextmanager
def _bind_sink(sink: SpanSink | None) -> Iterator[None]:
    if sink is None:
        with nullcontext():
            yield
        return
    with bind_span_sink(sink):
        yield


# ---------------------------------------------------------------- 后处理（6 步）


def normalize_polarity(value: Any) -> str:
    """第 1 步：极性归一。无法识别一律视为中性（保守，不猜）。"""
    raw = str(value or "").strip()
    if not raw:
        return POLARITY_NEUTRAL
    lowered = raw.lower()
    if raw in _POLARITY_ALIASES:
        return _POLARITY_ALIASES[raw]
    if lowered in _POLARITY_ALIASES:
        return _POLARITY_ALIASES[lowered]
    return POLARITY_NEUTRAL


def postprocess(
    payload: Any,
    *,
    catalog: TagCatalog,
    max_labels: int = DEFAULT_MAX_LABELS,
) -> tuple[str, list[ReviewTag], str, bool]:
    """确定性后处理 6 步（顺序不可调）。返回 `(极性, 标签, 理由, 低置信)`。

    `low_confidence` 只在一种情况下为真：**模型确实给了标签，但一个都没活下来**
    （自创名 / 方向被过滤 / 中性被清空），同时极性仍是非中性。它是数据质量信号
    （提示标签库可能没接住这条评价），**不影响极性**——极性优先于标签。

    区分两种「没标签」很关键：

    * 模型自己就没给标签（`"有宴会厅，订座也快，就是没停车位"` 这种标签库没覆盖的
      方面）→ 判负向是**正确**行为，不该打低置信标记；
    * 模型给了标签但全被洗掉 → 说明标签名对不上，值得提示人工看一眼。
    """
    data = payload if isinstance(payload, dict) else {}

    # ① 极性归一
    polarity = normalize_polarity(data.get("polarity"))
    reason = str(data.get("reason") or "").strip()[:300]

    # ② 标签洗白：detail 精确命中 + 去重 + 保原顺序
    raw_tags = data.get("tags")
    candidates: list[TagDetail] = []
    seen: set[str] = set()
    for entry in raw_tags if isinstance(raw_tags, list) else []:
        detail_name = _detail_name(entry)
        if not detail_name or detail_name in seen:
            continue
        detail = catalog.index().get(detail_name)
        if detail is None:
            continue  # 自创标签 / 抄错名字 → 丢掉
        seen.add(detail_name)
        candidates.append(detail)

    total_candidates = len(candidates)

    # ③ 负向优先收紧：洗白后的标签里只要有一条负向，就说明原文确实在吐槽，
    #    整条强制负向。这里必须用**方向过滤之前**的全集——若先做方向过滤，
    #    「模型判正向却挑了负向标签」这种自相矛盾会被滤成正向，负面内容就被藏了，
    #    违反业务口径「含任何负面内容即负向」。
    if any(detail.polarity == POLARITY_NEGATIVE for detail in candidates):
        polarity = POLARITY_NEGATIVE

    # ④ 方向过滤（D-1）：按**最终**极性丢掉反方向标签；丢标签不丢极性
    if polarity == POLARITY_NEGATIVE:
        candidates = [
            detail for detail in candidates if detail.polarity != POLARITY_POSITIVE
        ]
    elif polarity == POLARITY_POSITIVE:
        candidates = [
            detail for detail in candidates if detail.polarity != POLARITY_NEGATIVE
        ]

    # ⑤ 禁止「中性 + 有标签 → 正向」（D-2）；最终中性则清空标签
    if polarity == POLARITY_NEUTRAL:
        candidates = []

    # ⑥ 截断到 max_labels
    tags = [_to_review_tag(detail) for detail in candidates[: max(1, int(max_labels))]]

    low_confidence = bool(
        total_candidates > 0
        and not tags
        and polarity in (POLARITY_POSITIVE, POLARITY_NEGATIVE)
    )
    return polarity, tags, reason, low_confidence


def _detail_name(entry: Any) -> str:
    """从模型返回的一个 tag 里取 `detail` 名。容忍对象/字符串两种形态。"""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("detail", "detail_name", "name"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _to_review_tag(detail: TagDetail) -> ReviewTag:
    return ReviewTag(
        dimension_code=detail.dimension_code,
        dimension=detail.dimension,
        category_code=detail.category_code,
        category=detail.category,
        detail_code=detail.detail_code,
        detail=detail.detail,
        polarity=detail.polarity,
    )


# ---------------------------------------------------------------- 文本工具


def normalize_text(value: Any) -> str:
    """归一化：去 `\\r`、压连续空白、去首尾空白（保留换行，结构化评价靠它分段）。"""
    text = str(value if value is not None else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RE.sub(" ", text)
    return text.strip()


def is_placeholder(text: str) -> bool:
    """是否为空 / 纯标点 / 已知占位符（这类文本直接判中性，不调模型）。"""
    normalized = text.strip()
    if not normalized:
        return True
    if normalized in PLACEHOLDER_TEXTS:
        return True
    # 纯标点 / 纯符号（`…`、`。。。`、`!!!`、`--`）：没有任何可判定的语义
    stripped = re.sub(r"[\s\W_]+", "", normalized, flags=re.UNICODE)
    return stripped == ""


def _unpack_item(
    item: Any, review_id: str | None
) -> tuple[str, str, str | None, str | None]:
    """把 `ReviewItem` / dict / str 拆成 `(id, text, channel, store_id)`。"""
    if isinstance(item, str):
        return (review_id or "r", item, None, None)
    if isinstance(item, dict):
        identifier = str(item.get("id") or review_id or "r")
        text = str(item.get("text") or "")
        channel = _optional_str(item.get("channel"))
        store_id = _optional_str(item.get("store_id"))
        return identifier, text, channel, store_id
    identifier = str(getattr(item, "id", None) or review_id or "r")
    text = str(getattr(item, "text", "") or "")
    channel = _optional_str(getattr(item, "channel", None))
    store_id = _optional_str(getattr(item, "store_id", None))
    return identifier, text, channel, store_id


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _identifier_at(index: int, prefix: str) -> str:
    return f"{prefix}{index + 1}"


def _client_model_name(client: Any | None) -> str:
    """缓存 key 里的模型名。client 还没构造时用占位（此时还没到缓存查那一步）。"""
    if client is None:
        return "unknown"
    return str(getattr(client, "model", "") or "unknown")


def _describe_exception(exc: BaseException) -> str:
    """把单条失败翻译成带分类前缀的消息（服务层据此判断是否升级 5xx）。"""
    name = type(exc).__name__
    message = str(exc).strip()[:300]
    if isinstance(exc, LLMError) or "timeout" in name.lower() or "timeout" in message.lower():
        is_timeout = "timeout" in f"{name} {message}".lower()
        mark = TIMEOUT_ERROR_MARK if is_timeout else UPSTREAM_ERROR_MARK
        return f"{mark}: {name}: {message}"
    return f"{name}: {message}"


def _clone_result(
    source: ReviewResult,
    *,
    identifier: str,
    text: str,
    channel: str | None,
    store_id: str | None,
) -> ReviewResult:
    """缓存命中时复制一份（id/原文/channel/store_id 按本次请求，判定结论取缓存）。"""
    return ReviewResult(
        id=identifier,
        text=text,
        channel=channel,
        store_id=store_id,
        polarity=source.polarity,
        truncated=source.truncated,
        tags=[tag.model_copy() for tag in source.tags],
        reason=source.reason,
        low_confidence=source.low_confidence,
        error=source.error,
    )


# ---------------------------------------------------------------- 便捷构造


def build_tagger(
    *,
    catalog: TagCatalog | None = None,
    client: Any | None = None,
    client_factory: Callable[[], Any] | None = None,
    feature_key: str = FEATURE_KEY,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_labels: int = DEFAULT_MAX_LABELS,
    batch_size: int = DEFAULT_PROMPT_BATCH_SIZE,
    batch_chars: int = DEFAULT_PROMPT_BATCH_CHARS,
    cache: ResponseCache | None = None,
) -> Tagger:
    """构造 Tagger：`client` 优先，其次 `client_factory`，都没有则按功能配置现场建。

    注意最后一种会**每次构造 Tagger 都解析一次配置**（不是每条评价），
    由服务层决定是复用 Tagger 还是每请求新建。`batch_size` / `batch_chars`
    由服务层从 `ota_review_prompt_batch_size` / `ota_review_prompt_batch_chars` 传入。
    """
    resolved_catalog = catalog or TagCatalog.get()
    if client is not None:
        factory: Callable[[], Any] = lambda: client
    elif client_factory is not None:
        factory = client_factory
    else:
        def factory() -> Any:
            return LLMClient(resolve_feature_model(feature_key))

    return Tagger(
        resolved_catalog,
        client_factory=factory,
        max_chars=max_chars,
        max_labels=max_labels,
        batch_size=batch_size,
        batch_chars=batch_chars,
        cache=cache,
    )


def iter_tag_payload(result: ReviewResult) -> dict[str, Any]:
    """导出的 JSON 行形状（与前端「复制 JSON」列一致，供脚本/开放 API 复用）。"""
    return {
        "id": result.id,
        "text": result.text,
        "polarity": result.polarity,
        "tags": [tag.detail for tag in result.tags],
        "reason": result.reason,
    }


def results_to_json_lines(results: Iterable[ReviewResult]) -> str:
    """把结果集渲染成 JSONL（每个请求一行，`ensure_ascii=False`）。"""
    return "\n".join(
        json.dumps(iter_tag_payload(result), ensure_ascii=False) for result in results
    )