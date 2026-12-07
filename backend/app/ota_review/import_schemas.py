"""Excel 导入增量的对外契约（Pydantic）与错误码常量。

契约分层约定（与 `schemas.py` 一致）：

* v1 的 `ReviewItem` / `ReviewResult` / `OtaReviewBatchResponse` 等**只定义在
  `schemas.py`**，本模块 import 复用，绝不重复声明——两份同名模型会让
  worker 与路由之间的 `model_validate` 静默失配（2026-12-04 的教训）。
* 本模块只承载 T13–T16 的增量模型：导入建单、任务列表/详情、重试、HEARTS
  同步、profile 下拉。T14/T16 会在此继续追加端点模型，不会另起文件。

错误码是**契约而不是文案**：企业端经 `_ota_http_error()` 放进 `X-Error-Code`
响应头，前端 `parsed.code || headerCode` 分支。文案可以改，code 不能改。

预览与建单的差别只有「是否落库 + 是否调度」：`OtaReviewImportPreviewResponse`
（`POST /ota-review:import:preview`，选文件即解析）不建任务、不占租户并发名额；
`OtaReviewImportCreateResponse`（`POST /ota-review:import`，用户点确认导入）才建
job + rows 并交给调度器。两者共用同一套解析/校验代码，识别结果不会漂移。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ota_review.schemas import Polarity, ReviewResult  # noqa: F401  re-export

# ---------------------------------------------------------------- 错误码常量

ERR_IMPORT_FILE_INVALID = "IMPORT_FILE_INVALID"
ERR_IMPORT_TOO_LARGE = "IMPORT_TOO_LARGE"
ERR_IMPORT_TOO_MANY_RUNNING_JOBS = "IMPORT_TOO_MANY_RUNNING_JOBS"
ERR_IMPORT_PROFILE_NOT_MATCHED = "IMPORT_PROFILE_NOT_MATCHED"
ERR_IMPORT_COLUMN_MAP_INVALID = "IMPORT_COLUMN_MAP_INVALID"
ERR_IMPORT_EMPTY_SHEET = "IMPORT_EMPTY_SHEET"
ERR_IMPORT_JOB_NOT_FOUND = "IMPORT_JOB_NOT_FOUND"
ERR_IMPORT_JOB_RUNNING = "IMPORT_JOB_RUNNING"
ERR_IMPORT_NO_RETRYABLE_ROWS = "IMPORT_NO_RETRYABLE_ROWS"
ERR_IMPORT_ANALYSIS_NOT_FINISHED = "IMPORT_ANALYSIS_NOT_FINISHED"
ERR_IMPORT_SYNC_NO_RESULT = "IMPORT_SYNC_NO_RESULT"
ERR_IMPORT_INLINE_TOO_MANY_RESULTS = "IMPORT_INLINE_TOO_MANY_RESULTS"
ERR_HEARTS_NOT_CONFIGURED = "HEARTS_NOT_CONFIGURED"
ERR_HEARTS_URL_OVERRIDE_DISABLED = "HEARTS_URL_OVERRIDE_DISABLED"

#: 全部业务错误码，供测试/文档核对是否有遗漏。
IMPORT_ERROR_CODES: frozenset[str] = frozenset(
    {
        ERR_IMPORT_FILE_INVALID,
        ERR_IMPORT_TOO_LARGE,
        ERR_IMPORT_TOO_MANY_RUNNING_JOBS,
        ERR_IMPORT_PROFILE_NOT_MATCHED,
        ERR_IMPORT_COLUMN_MAP_INVALID,
        ERR_IMPORT_EMPTY_SHEET,
        ERR_IMPORT_JOB_NOT_FOUND,
        ERR_IMPORT_JOB_RUNNING,
        ERR_IMPORT_NO_RETRYABLE_ROWS,
        ERR_IMPORT_ANALYSIS_NOT_FINISHED,
        ERR_IMPORT_SYNC_NO_RESULT,
        ERR_IMPORT_INLINE_TOO_MANY_RESULTS,
        ERR_HEARTS_NOT_CONFIGURED,
        ERR_HEARTS_URL_OVERRIDE_DISABLED,
    }
)

# ---------------------------------------------------------------- 枚举与文案

#: 评分解析器标识（与 `ota_import_profiles.json` / P1 手工映射共用同一套字面量）。
ScoreParserId = Literal["float_0_5", "star_cn_1_5", "none"]
SCORE_PARSERS: tuple[str, str, str] = ("float_0_5", "star_cn_1_5", "none")

JOB_STATUSES: tuple[str, str, str, str] = ("queued", "running", "succeeded", "failed")
JOB_STAGES: tuple[str, str, str, str, str] = (
    "queued",
    "parsing",
    "analyzing",
    "done",
    "failed",
)
JOB_SYNC_STATUSES: tuple[str, str, str, str] = ("none", "partial", "synced", "failed")
ROW_ANALYSIS_STATUSES: tuple[str, str, str, str] = (
    "pending",
    "running",
    "succeeded",
    "failed",
)
ROW_SYNC_STATUSES: tuple[str, str, str, str] = ("none", "syncing", "synced", "failed")

#: 4 条 HEARTS 文案只在这里定义一次（实现占位期间逐字不改）。
HEARTS_BUTTON_LABEL = "同步至 HEARTS 系统"
HEARTS_SUCCESS_MESSAGE = "已同步至 HEARTS 系统"
HEARTS_FAILURE_MESSAGE_TEMPLATE = "同步至 HEARTS 系统失败：{reason}，可重试"
HEARTS_NOT_CONFIGURED_MESSAGE = "HEARTS 系统地址尚未配置，请联系管理员"
IMPORT_CREATED_MESSAGE = "任务已创建，可在「导入任务」查看进度"


# ---------------------------------------------------------------- 请求模型


class OtaReviewImportColumnMap(BaseModel):
    """P1 手工列映射：**请求级覆盖**，不持久化成租户配置。

    每个字段值是 Excel 的**原表头字符串**（不是列序号）；`reply` 可指定多列。
    结构合法但表头在文件里不存在 → `IMPORT_COLUMN_MAP_INVALID`（业务 400），
    由 `import_profiles.match_profile()` 负责校验。
    """

    model_config = ConfigDict(extra="forbid")

    score_parser: ScoreParserId = Field(
        default="none", description="评分解析器：数值 / 星标 / 无"
    )
    content: str = Field(description="点评正文所在列的原表头")
    rating: str | None = Field(default=None, description="评分所在列的原表头")
    store: str | None = Field(default=None, description="门店所在列的原表头")
    city: str | None = Field(default=None, description="城市所在列的原表头")
    review_time: str | None = Field(default=None, description="评价时间所在列的原表头")
    reply: list[str] = Field(default_factory=list, description="商家回复列（可多列）")


class OtaReviewRetryRequest(BaseModel):
    """任务重试请求。默认只重试失败行，成功行字节不变。"""

    model_config = ConfigDict(extra="forbid")

    only_failed: bool = Field(default=True, description="只重置失败行")


class OtaReviewSyncRequest(BaseModel):
    """HEARTS 同步请求。`url` 仅在配置允许 override 时生效（防 SSRF）。"""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(description="导入任务 id")
    url: str | None = Field(default=None, description="临时同步地址（默认禁用）")
    row_indices: list[int] | None = Field(
        default=None, description="指定行号补同步；缺省同步全部未成功行"
    )


class OtaReviewInlineAnalysisMeta(BaseModel):
    """粘贴路径的溯源信息，全部可选；缺省由后端按 tagger 常量/空串补齐。

    直接复用前端 v1 响应的 `catalog_version` / `model` / `model_id`，不在同步时
    查模型配置（缺配置也不阻断同步，且绝不重跑模型）。
    """

    model_config = ConfigDict(extra="forbid")

    tagger_version: str | None = Field(default=None)
    catalog_version: str | None = Field(default=None)
    model_id: str | None = Field(default=None)
    model: str | None = Field(default=None)


class OtaReviewSyncInlineRequest(BaseModel):
    """粘贴点评路径同步请求：复用 v1 `ReviewResult`，不修改 v1 schema。

    结构不合法（如字段缺失/多了未知字段）由框架返回 422；数量/业务过滤在
    `hearts.sync_inline()` 中按 §3.4.1 的固定顺序处理。
    """

    model_config = ConfigDict(extra="forbid")

    results: list[ReviewResult] = Field(description="粘贴路径当前分析结果（上限见 settings）")
    url: str | None = Field(default=None, description="临时同步地址（默认禁用）")
    analysis_meta: OtaReviewInlineAnalysisMeta | None = Field(default=None)


# ---------------------------------------------------------------- 视图模型


class OtaReviewProfileView(BaseModel):
    """`GET /ota-review:import-profiles` 的单项，也是手工映射下拉的数据源。"""

    id: str
    name: str
    channel: str
    sheet_name_hint: str = ""
    score_parser: ScoreParserId
    required_headers: list[str] = Field(default_factory=list)
    optional_headers: list[str] = Field(default_factory=list)
    semantic_fields: dict[str, dict[str, Any]] = Field(default_factory=dict)


class OtaReviewImportJobView(BaseModel):
    """任务视图：只放摘要字段，`metadata_json` 不含原表全量字段。"""

    id: str
    filename: str
    status: str
    stage: str
    progress: float = 0.0
    total_rows: int = 0
    succeeded_rows: int = 0
    failed_rows: int = 0
    synced_rows: int = 0
    sync_status: str = "none"
    error: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    # 任务级用量：worker 每跑完一批就把该批 usage 累加进 metadata_json，
    # 这里摊平成列表页直接可用的字段（重试会继续累加，反映真实花费）。
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # 累计模型分析耗时（毫秒）；0 表示还没有跑完任何批次（视图会按时间戳兜底）。
    elapsed_ms: float = 0.0


class OtaReviewImportTokenTotals(BaseModel):
    """列表页顶部的累计口径：**当前租户全部导入任务**，与状态筛选无关。"""

    jobs: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class OtaReviewImportRowView(BaseModel):
    """行明细视图：默认**不下发** `source_fields_json`（详情接口按开关携带）。"""

    row_index: int
    excel_row: int
    content: str
    rating_normalized: float | None = None
    analysis_status: str = "pending"
    analysis_json: dict[str, Any] = Field(default_factory=dict)
    sync_status: str = "none"
    source_fields_json: dict[str, Any] | None = Field(
        default=None, description="仅 include_source=true 时填充"
    )


class OtaReviewImportJobListResponse(BaseModel):
    items: list[OtaReviewImportJobView] = Field(default_factory=list)
    total: int = 0
    limit: int = 20
    offset: int = 0
    totals: OtaReviewImportTokenTotals = Field(default_factory=OtaReviewImportTokenTotals)


class OtaReviewImportJobDetailResponse(BaseModel):
    job: OtaReviewImportJobView
    rows: list[OtaReviewImportRowView] = Field(default_factory=list)
    total: int = 0
    row_offset: int = 0
    row_limit: int = 50


class OtaReviewImportPreviewResponse(BaseModel):
    """选文件后的解析预览：**不建任务、不落库**，只回识别结果与数量级统计。"""

    profile: OtaReviewProfileView | None = None
    headers: list[str] = Field(default_factory=list)
    column_map: dict[str, Any] = Field(default_factory=dict)
    total_rows: int = 0
    skipped_rows: int = 0
    warnings: list[str] = Field(default_factory=list)


class OtaReviewImportCreateResponse(BaseModel):
    """上传建单响应：解析已在同步链路完成，当场即可展示识别结果与预览。"""

    job: OtaReviewImportJobView
    profile: OtaReviewProfileView | None = None
    preview: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class OtaReviewImportProfilesResponse(BaseModel):
    version: str = "1"
    normalization: str = "nfkc_strip_ws"
    profiles: list[OtaReviewProfileView] = Field(default_factory=list)


class OtaReviewSyncRowView(BaseModel):
    """逐行同步结果（失败原因用 `{reason}` 文案模板在路由层渲染）。"""

    row_index: int
    sync_status: str
    sync_error: str | None = None
    idempotency_key: str | None = None


class OtaReviewSyncResponse(BaseModel):
    job_id: str
    total: int = 0
    synced: int = 0
    failed: int = 0
    skipped: int = 0
    rows: list[OtaReviewSyncRowView] = Field(default_factory=list)
