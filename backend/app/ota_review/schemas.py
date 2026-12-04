"""对外契约（Pydantic）+ 服务内数据结构。

分两类，混用会出问题：

* **响应模型**（`ReviewResult` / `OtaReviewBatchResponse` / …）—— 直接序列化给前端
  与开放 API。字段名一旦发布就不能改。
* **请求模型**（`OtaReviewBatchRequest` / `ReviewItem`）—— 只做形状校验，
  业务校验（数量上限 / `max_tags` 区间 / `text` 长度）留给服务层，
  这样企业端与开放 API 报错口径完全一致（同一个 `OtaReviewError`）。

`polarity` 在三处出现，口径统一为三个中文字面量 `正向` / `负向` / `中性`；
模型返回的 `positive` / `负面` 在打标后处理第 1 步就被归一，不会泄漏到响应里。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ota_review import POLARITY_VALUES

#: 极性类型（响应里出现的地方都用它，前端 TS 联合类型与之逐字对应）。
Polarity = Literal["正向", "负向", "中性"]

#: 兜底：`Literal` 与常量表必须保持一致，不一致说明有人只改了一边。
assert tuple(POLARITY_VALUES) == ("正向", "负向", "中性")


class ReviewItem(BaseModel):
    """一条待打标的评价。

    `id` / `channel` / `store_id` 全部**原样回显**，不参与任何判定——
    渠道聚合是后续需求，现在只保证契约不丢字段。
    """

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(
        default=None,
        max_length=64,
        description="调用方自定义的稳定标识；缺省时服务端按序号生成",
    )
    text: str = Field(description="评价原文（超长会被截断并标 truncated）")
    channel: str | None = Field(
        default=None, max_length=64, description="渠道名（携程/美团/抖音…），仅回显"
    )
    store_id: str | None = Field(
        default=None, max_length=64, description="门店标识，仅回显"
    )


class OtaReviewBatchRequest(BaseModel):
    """批量打标请求。

    **没有 `model_config_id`**：模型由平台按功能统一配置，用户不选模型。
    """

    model_config = ConfigDict(extra="forbid")

    reviews: list[ReviewItem] = Field(description="待打标评价列表（上限见服务层配置）")
    max_tags: int | None = Field(
        default=None, description="单条最多标签数（1..6）；缺省用服务端默认值"
    )
    catalog_version: str | None = Field(
        default=None,
        max_length=32,
        description="调用方期望的标签库版本；与服务端不一致时进 warnings，不拒绝",
    )


class ReviewTag(BaseModel):
    """一个命中标签。`detail` 是唯一键，`detail_code` 只是对外稳定标识。"""

    dimension_code: str
    dimension: str
    category_code: str
    category: str
    detail_code: str
    detail: str
    polarity: str


class ReviewResult(BaseModel):
    """单条评价的打标结果。

    失败隔离的契约：`error` 有值 → `polarity` 为 None、`tags` 为 []，
    HTTP 仍是 200（整批 `ok=false`），前端据此提供「重试失败项」。

    `channel` / `store_id` **原样回显**，不参与任何判定——渠道聚合是后续需求，
    现在只保证契约不丢字段（调用方传了什么就回什么，没传就是 None）。
    """

    id: str
    text: str
    channel: str | None = None
    store_id: str | None = None
    polarity: Polarity | None = None
    truncated: bool = False
    tags: list[ReviewTag] = Field(default_factory=list)
    reason: str = ""
    low_confidence: bool = False
    error: str | None = None


class OtaReviewModelInfo(BaseModel):
    """本次调用实际用的模型（配置维度 `model_id` + 实际 `model`，不含 key）。"""

    feature_key: str
    model_id: str
    model: str


class OtaReviewUsageSummary(BaseModel):
    """批次自身的耗时与成功/失败计数（token 用量在 `feature_llm_usage` 表里）。"""

    total: int = 0
    succeeded: int = 0
    failed: int = 0
    elapsed_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class OtaReviewBatchResponse(BaseModel):
    """批量打标响应。企业端与开放 API **同构**（同一份对象）。"""

    ok: bool
    catalog_version: str
    model: OtaReviewModelInfo
    results: list[ReviewResult] = Field(default_factory=list)
    usage: OtaReviewUsageSummary = Field(default_factory=OtaReviewUsageSummary)
    warnings: list[str] = Field(default_factory=list)


class OtaReviewCatalogResponse(BaseModel):
    """标签库全量（含 `keywords` / `examples`），供前端标签树与外部对齐口径。"""

    catalog_version: str
    content_sha1: str
    stats: dict[str, Any] = Field(default_factory=dict)
    dimensions: list[dict[str, Any]] = Field(default_factory=list)


class OtaReviewApiAccessResponse(BaseModel):
    """「API 接入」弹窗需要的全部信息（值全部由后端给出，前端只做兜底占位）。"""

    feature_key: str
    required_scope: str
    endpoint_path: str
    docs_path: str
    public_base_url: str = ""
    catalog_version: str = ""
    content_sha1: str = ""
    max_batch: int = 200
    max_chars: int = 1500
    max_labels: int = 6
    model_id: str = ""
    model: str = ""
    warnings: list[str] = Field(default_factory=list)