"""执行体：企业端与开放 API 的**唯一**打标入口。

## 为什么只有一份实现

企业端 `POST /api/enterprise/agent-apps/ota-review:run` 与开放 API
`POST /api/v1/ota-review` 的响应结构、校验、错误码必须完全一致（前端与外部都在
按它写代码）。两处各写一遍必然漂移，所以校验、调模型、计数全在这里，
路由层只做鉴权 + `OtaReviewError → HTTPException` 翻译。

## 跨线程 token 采集（最容易静默失败的一步）

`bind_span_sink` 用的是 **ContextVar**，而 `ContextVar` **不会传播进
`ThreadPoolExecutor` 的工作线程**。所以：

```python
with bind_span_sink(collector.sink):      # ❌ 只在主线程 bind
    tagger.tag_many(items, concurrency=6)  # worker 里 sink 是 None
```

看起来完全正常，`results` 也一条不少，但 `prompt_tokens` 永远是 0，且没有任何
报错——这是这一类 bug 最难发现的地方。正确做法是把 sink **工厂**传给
`tag_many`，由它在每个执行单元（单条或一整批）的线程内调用并 bind
（见 `tagger._run_batch_unit`）。本模块的 `_collector_sink_factory` 就是那个工厂。

## 失败隔离

- 单条失败 → 该条 `error` 有值 + `polarity=None` + `tags=[]`，HTTP 仍 200，
  但批次 `ok=false`；前端据此提供「重试失败项」。
- **仅当「全部条目都失败」且首个错误属上游类**（`MODEL_UPSTREAM_ERROR` /
  `MODEL_TIMEOUT`）才升级 502/504——部分失败说明服务本身是活的，升级 5xx 会让
  用户没法拿到那 199 条成功结果。
- 配置类错误（`FEATURE_MODEL_NOT_CONFIGURED` / `CATALOG_NOT_READY`）**直接抛**，
  不走单条失败路径：整批都调不了，把它埋进每条 `error` 里没有意义。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.api.app_usage import bump_app_usage
from app.config import get_settings
from app.llm.feature_usage import FeatureUsageDelta, bump_feature_usage
from app.ota_review import FEATURE_KEY
from app.ota_review.catalog import CatalogError, TagCatalog
from app.ota_review.model_profile import (
    OtaReviewError,
    feature_model_warnings,
    resolve_feature_model,
    resolve_feature_profile,
)
from app.ota_review.schemas import (
    OtaReviewApiAccessResponse,
    OtaReviewBatchRequest,
    OtaReviewBatchResponse,
    OtaReviewCatalogResponse,
    OtaReviewModelInfo,
    OtaReviewUsageSummary,
    ReviewItem,
    ReviewResult,
)
from app.ota_review.tagger import (
    TIMEOUT_ERROR_MARK,
    UPSTREAM_ERROR_MARK,
    ResponseCache,
    Tagger,
    TagOneOutcome,
    build_tagger,
)

logger = logging.getLogger(__name__)

#: 单条上限（`max_tags` 的合法区间）。
MAX_TAGS_FLOOR = 1
MAX_TAGS_CEIL = 6

#: 上游类错误前缀：整批全失败时据此升级 5xx。
_UPSTREAM_MARKS = (UPSTREAM_ERROR_MARK, TIMEOUT_ERROR_MARK)


@dataclass
class SpanUsageCollector:
    """在工作线程里收集 LLM span 上的 token 用量（线程安全）。

    `sink` 可以在任意线程调用；累加走锁。`take()` 取走并清零，避免同一批的
    结果被下一次请求重复计算。
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    failed_calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def sink(self, event_type: str, payload: dict[str, Any]) -> None:
        # 只认 `llm_call_finished` / `llm_call_failed`：started 事件没有 usage。
        if event_type not in {"llm_call_finished", "llm_call_failed"}:
            return
        prompt = _int_field(payload, "input_tokens", "prompt_tokens")
        completion = _int_field(payload, "output_tokens", "completion_tokens")
        with self._lock:
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            if event_type == "llm_call_finished" and payload.get("status", "success") == "success":
                self.calls += 1
            else:
                self.failed_calls += 1

    def take(self) -> FeatureUsageDelta:
        """取走当前累计值并清零。"""
        with self._lock:
            delta = FeatureUsageDelta(
                calls=self.calls,
                failed_calls=self.failed_calls,
                prompt_tokens=self.prompt_tokens,
                completion_tokens=self.completion_tokens,
            )
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.calls = 0
            self.failed_calls = 0
            return delta

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "calls": self.calls,
                "failed_calls": self.failed_calls,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
            }


def _int_field(payload: dict[str, Any], *names: str) -> int:
    for name in names:
        value = payload.get(name)
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, float) and value > 0:
            return int(value)
    return 0


# ---------------------------------------------------------------- 校验


def _validate_reviews(reviews: Sequence[ReviewItem], *, max_batch: int) -> None:
    """入参校验。文案要说清「第几条错在哪」，前端能直接定位到输入框。"""

    if not reviews:
        raise OtaReviewError(400, "INVALID_REQUEST", "reviews 不能为空，至少需要一条评价")
    if len(reviews) > max_batch:
        raise OtaReviewError(
            400,
            "INVALID_REQUEST",
            f"单次最多分析 {max_batch} 条评价，当前 {len(reviews)} 条。请分批提交。",
        )
    for index, item in enumerate(reviews, start=1):
        if not isinstance(item.text, str):
            raise OtaReviewError(
                400, "INVALID_REQUEST", f"第 {index} 条评价的 text 必须是字符串"
            )
        if not item.text.strip():
            raise OtaReviewError(
                400, "INVALID_REQUEST", f"第 {index} 条评价的 text 不能为空"
            )


def _resolve_max_tags(raw: int | None, *, default: int) -> int:
    if raw is None:
        return max(MAX_TAGS_FLOOR, min(MAX_TAGS_CEIL, default))
    if not isinstance(raw, int) or raw < MAX_TAGS_FLOOR or raw > MAX_TAGS_CEIL:
        raise OtaReviewError(
            400,
            "INVALID_REQUEST",
            f"max_tags 需在 {MAX_TAGS_FLOOR}~{MAX_TAGS_CEIL} 之间，当前 {raw!r}",
        )
    return raw


def _load_catalog() -> TagCatalog:
    """标签库缺失/损坏 → 409（不是 500：运维换个文件就能好）。"""
    settings = get_settings()
    path = (settings.ota_review_catalog_path or "").strip() or None
    try:
        return TagCatalog.get(path)
    except CatalogError as exc:
        raise OtaReviewError(409, "CATALOG_NOT_READY", str(exc)) from exc


# ---------------------------------------------------------------- 主流程


#: 进程级共享的响应缓存。
#:
#: **必须跨请求共享**：`Tagger` 每个请求新建（tag_many 的并发度、max_labels 都可能
#: 因请求而变），但缓存若跟着 Tagger 一起新建，就退化成「只在单次批量内有效」——
#: 用户点了两次「开始分析」会原样再烧一遍 token，而这正是 PRD P1-4 要避免的。
#:
#: 跨租户共享是安全的：key 里只含 `TAGGER_VERSION|catalog_sha1|model|sha1(text)|max_labels`，
#: 结论只由「文本 + 标签库版本 + 模型 + 截断数」决定，与租户/用户无关。
_shared_cache: ResponseCache | None = None
_shared_cache_lock = threading.Lock()


def _get_shared_cache() -> ResponseCache:
    """取进程级缓存（懒建，双检锁）。"""
    global _shared_cache
    if _shared_cache is None:
        with _shared_cache_lock:
            if _shared_cache is None:
                _shared_cache = ResponseCache()
    return _shared_cache


def reset_shared_cache() -> None:
    """清空进程级缓存（单测用；也用于「标签库刚被替换」的运维场景）。"""

    # 只调用 `_shared_cache.clear()`，不重新绑定名字，故无需 `global`
    with _shared_cache_lock:
        if _shared_cache is not None:
            _shared_cache.clear()


def execute_ota_review(
    request: OtaReviewBatchRequest,
    *,
    tenant_id: str,
    tagger: Tagger | None = None,
    catalog: TagCatalog | None = None,
    collector: SpanUsageCollector | None = None,
    session_factory: Any = None,
    usage_session_factory: Any = None,
    bump_counter: Callable[[str], Any] | None = None,
) -> OtaReviewBatchResponse:
    """执行一批打标。**这是企业端与开放 API 共用的唯一实现**。

    参数注入点（`tagger` / `collector` / `session_factory` / `bump_counter`）都是
    为了单测能替换掉真实模型与真实库；生产路径全传 `None`。
    """

    settings = get_settings()
    max_batch = max(1, int(settings.ota_review_max_batch))
    _validate_reviews(request.reviews, max_batch=max_batch)
    max_labels = _resolve_max_tags(request.max_tags, default=int(settings.ota_review_max_labels))

    resolved_catalog = catalog or _load_catalog()
    # 模型配置在打标之前解析：配置缺失要立刻 503，而不是让 200 条各自失败一次。
    profile = resolve_feature_profile(FEATURE_KEY)
    model_config = resolve_feature_model(FEATURE_KEY)

    resolved_tagger = tagger or build_tagger(
        catalog=resolved_catalog,
        client_factory=lambda: _build_client(model_config),
        max_chars=int(settings.ota_review_max_chars),
        max_labels=max_labels,
        # 批量送评（ARCH-batch-prompt）：一次 LLM 调用装多少条 / 批内字符兜底。
        batch_size=max(1, int(settings.ota_review_prompt_batch_size)),
        batch_chars=max(1, int(settings.ota_review_prompt_batch_chars)),
        # 进程级共享：重复点「开始分析」不该再烧一遍 token。
        cache=_get_shared_cache(),
    )
    resolved_collector = collector or SpanUsageCollector()

    warnings = _collect_warnings(request, resolved_catalog)

    started = time.perf_counter()
    outcomes = resolved_tagger.tag_many(
        request.reviews,
        concurrency=int(settings.ota_review_concurrency),
        # sink 工厂：**在 worker 线程内**调用。绝不能改成在主线程 bind 后传 sink 实例
        # ——ContextVar 不跨线程，那样 token 会静默计数为 0。
        sink_factory=lambda: resolved_collector.sink,
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    results = [_to_result_item(outcome, item) for outcome, item in zip(outcomes, request.reviews)]
    succeeded = sum(1 for result in results if result.error is None)
    failed = len(results) - succeeded

    # 全失败且首个错误属上游 → 升级 5xx（部分失败仍是 200，别让好的结果陪葬）
    if results and succeeded == 0:
        _raise_if_upstream(results[0].error)

    delta = resolved_collector.take()
    _record_usage(
        tenant_id=tenant_id,
        delta=delta,
        model_id=profile.model_id,
        model=profile.model,
        session_factory=session_factory or usage_session_factory,
    )
    if succeeded > 0:
        _bump_app_counter(bump_counter)

    return OtaReviewBatchResponse(
        ok=failed == 0,
        catalog_version=resolved_catalog.version,
        model=OtaReviewModelInfo(
            feature_key=FEATURE_KEY,
            model_id=profile.model_id,
            model=profile.model,
        ),
        results=results,
        usage=OtaReviewUsageSummary(
            total=len(results),
            succeeded=succeeded,
            failed=failed,
            elapsed_ms=elapsed_ms,
            prompt_tokens=delta.prompt_tokens,
            completion_tokens=delta.completion_tokens,
        ),
        warnings=warnings,
    )


# ---------------------------------------------------------------- 内部


def _build_client(model_config: Any) -> Any:
    from app.llm.client import LLMClient

    return LLMClient(model_config)


def _collect_warnings(request: OtaReviewBatchRequest, catalog: TagCatalog) -> list[str]:
    """非致命提示：配置安全告警 + 标签库版本不一致（**不拒绝请求**）。

    明文 key 的告警由 `model_profile.security_warnings`（经 `feature_model_warnings`）
    统一产出（它还会按「文件是否被 git 跟踪 / 权限是否过宽」给不同措辞），这里
    **不自己再拼一句** —— 两处各拼一次就会出现两条意思相近、措辞不同的告警，
    用户不知道该信哪条。
    """

    warnings: list[str] = []
    requested = (request.catalog_version or "").strip()
    if requested and requested != catalog.version:
        warnings.append(
            f"请求的标签库版本是 {requested}，服务端当前是 {catalog.version}；"
            "结果按服务端版本给出。"
        )
    try:
        warnings.extend(feature_model_warnings(FEATURE_KEY))
    except Exception:  # 告警采集失败不该影响打标
        logger.debug("collect feature model warnings failed", exc_info=True)
    return _dedupe(warnings)


def _to_result_item(outcome: TagOneOutcome, item: ReviewItem) -> ReviewResult:
    """把打标产出转成响应条目，并回填调用方传的 `channel` / `store_id`。"""

    result = outcome.result
    # 打标层已经透传了，这里再兜一次：ReviewItem 的字段是权威来源。
    if item.channel is not None:
        result.channel = item.channel
    if item.store_id is not None:
        result.store_id = item.store_id
    return result


def _raise_if_upstream(error: str | None) -> None:
    """全部失败时，把上游类错误升级成 5xx（否则用户只看到 200 + 200 条 error）。"""

    if not error:
        raise OtaReviewError(502, "MODEL_UPSTREAM_ERROR", "模型调用全部失败，请稍后重试")
    if TIMEOUT_ERROR_MARK in error:
        raise OtaReviewError(504, "MODEL_TIMEOUT", f"模型调用超时，请稍后重试：{error}")
    if UPSTREAM_ERROR_MARK in error:
        raise OtaReviewError(502, "MODEL_UPSTREAM_ERROR", f"模型调用失败，请稍后重试：{error}")
    # 全部失败但错误不是上游类（例如所有条目都是占位符判中性后失败）
    raise OtaReviewError(502, "OTA_REVIEW_FAILED", f"全部条目分析失败：{error}")


def _record_usage(
    *,
    tenant_id: str,
    delta: FeatureUsageDelta,
    model_id: str,
    model: str,
    session_factory: Any,
) -> None:
    """写 `feature_llm_usage`。**失败只告警**，不影响已有结果。

    `model_id`（配置维度）与 `model`（实际模型名）都要落库：换模型后历史行不该被
    追溯改名。两者都由 `resolve_feature_profile` 给出，与响应头里的 model 信息同源。
    """

    if delta.is_empty():
        # span 没采到（例如整批全部命中缓存）：写一行全 0 没有意义，跳过。
        return
    bump_feature_usage(
        tenant_id=tenant_id,
        feature_key=FEATURE_KEY,
        model_id=model_id,
        model=model,
        delta=delta,
        session_factory=session_factory,
    )


def _bump_app_counter(bump_counter: Callable[[str], Any] | None) -> None:
    """热门榜计数：**一次成功请求 +1**（全失败不计）。"""

    try:
        if bump_counter is not None:
            bump_counter(FEATURE_KEY)
        else:
            bump_app_usage(FEATURE_KEY)
    except Exception:
        logger.warning("ota review app usage bump failed", exc_info=True)


# ---------------------------------------------------------------- 只读查询


@dataclass
class OtaReviewCatalogView:
    """`GET /ota-review:catalog` 的载荷（路由层直接序列化）。"""

    catalog_version: str
    content_sha1: str
    stats: dict[str, Any]
    dimensions: list[dict[str, Any]]


def load_catalog_view() -> OtaReviewCatalogView:
    """读标签库全量（含 keywords / examples），供前端标签树与外部对齐口径。"""

    catalog = _load_catalog()
    payload = catalog.catalog_payload()
    return OtaReviewCatalogView(
        catalog_version=str(payload.get("catalog_version") or catalog.version),
        content_sha1=str(payload.get("content_sha1") or catalog.content_sha1),
        stats=dict(payload.get("stats") or {}),
        dimensions=list(payload.get("dimensions") or []),
    )


@dataclass
class OtaReviewAccessView:
    """`GET /ota-review:api-access` 的载荷。"""

    feature_key: str
    required_scope: str
    endpoint_path: str
    docs_path: str
    public_base_url: str
    catalog_version: str
    content_sha1: str
    max_batch: int
    max_chars: int
    max_labels: int
    model_id: str
    model: str
    warnings: list[str]


def load_access_view() -> OtaReviewAccessView:
    """「API 接入」弹窗要的全部信息。

    **模型未配置时不抛**：弹窗本身应该能打开并告诉运维「还没配好」，
    而不是让前端页面直接白屏。所以这里把 model_id / model 留空 + warnings 说明。
    """

    settings = get_settings()
    warnings: list[str] = []

    version = ""
    sha1 = ""
    try:
        catalog = _load_catalog()
        version = catalog.version
        sha1 = catalog.content_sha1
    except OtaReviewError as exc:
        warnings.append(str(exc))

    model_id = ""
    model = ""
    try:
        profile = resolve_feature_profile(FEATURE_KEY)
        model_id = profile.model_id
        model = profile.model
    except OtaReviewError as exc:
        warnings.append(str(exc))

    # 明文 key 的告警**只由 `feature_model_warnings` 产出**：它还会按「文件是否被
    # git 跟踪 / 权限是否过宽」给不同措辞。这里再自己拼一句就会出现两条意思相近的
    # 告警，用户不知道该信哪条（而且两条的处置建议长度还不一样）。
    try:
        warnings.extend(feature_model_warnings(FEATURE_KEY))
    except Exception:
        logger.debug("collect feature model warnings failed", exc_info=True)

    return OtaReviewAccessView(
        feature_key=FEATURE_KEY,
        required_scope="ota-review:run",
        endpoint_path=OTA_REVIEW_OPEN_API_ENDPOINT_PATH,
        docs_path=OTA_REVIEW_OPEN_API_DOCS_PATH,
        public_base_url=(settings.public_base_url or "").rstrip("/"),
        catalog_version=version,
        content_sha1=sha1,
        max_batch=max(1, int(settings.ota_review_max_batch)),
        max_chars=max(1, int(settings.ota_review_max_chars)),
        max_labels=max(MAX_TAGS_FLOOR, min(MAX_TAGS_CEIL, int(settings.ota_review_max_labels))),
        model_id=model_id,
        model=model,
        warnings=_dedupe(warnings),
    )


def _dedupe(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique


def catalog_response() -> OtaReviewCatalogResponse:
    """`GET /ota-review:catalog` 的响应体（企业端与开放 API 同一份）。

    `Response` 而不是返回 dataclass：FastAPI 会把 dataclass 序列化成
    「所有字段都出现」的形状，而响应模型带 `default_factory`，缺字段时前端拿到
    的是 `{}`/`[]` 而不是 `undefined` —— 前端就不用为每个字段写兜底。
    """

    view = load_catalog_view()
    return OtaReviewCatalogResponse(
        catalog_version=view.catalog_version,
        content_sha1=view.content_sha1,
        stats=dict(view.stats),
        dimensions=list(view.dimensions),
    )


def access_response() -> OtaReviewApiAccessResponse:
    """`GET /ota-review:api-access` 的响应体。**模型未配置也不抛**（弹窗要能打开）。"""

    view = load_access_view()
    return OtaReviewApiAccessResponse(
        feature_key=view.feature_key,
        required_scope=view.required_scope,
        endpoint_path=view.endpoint_path,
        docs_path=view.docs_path,
        public_base_url=view.public_base_url,
        catalog_version=view.catalog_version,
        content_sha1=view.content_sha1,
        max_batch=view.max_batch,
        max_chars=view.max_chars,
        max_labels=view.max_labels,
        model_id=view.model_id,
        model=view.model,
        warnings=list(view.warnings),
    )


#: 开放 API 的路径常量（企业端与 `:api-access` 共用同一份，避免前端示例漂移）。
OTA_REVIEW_OPEN_API_SCOPE = "ota-review:run"
OTA_REVIEW_OPEN_API_ENDPOINT_PATH = "/api/v1/ota-review"
OTA_REVIEW_OPEN_API_DOCS_PATH = "/api/v1/docs"
OTA_REVIEW_CATALOG_ENDPOINT_PATH = "/api/v1/ota-review/catalog"