"""OTA 渠道评价分析的开放 API。

与企业端 `POST /api/enterprise/agent-apps/ota-review:run` 共用
`app.ota_review.service.execute_ota_review`——同一套校验、同一份后处理、同一个
响应结构，只是换一种认证：这里用账号级全量密钥（`sd_live_*`，scope
`ota-review:run`），无需登录会话。

路径经 `main.py` 的 `app.mount("/api/v1", create_public_api_app())` 挂载后，
对外是 `POST /api/v1/ota-review` 与 `GET /api/v1/ota-review/catalog`。

## 为什么 `tenant_id` 取 principal 而不是请求体

开放 API 的调用方是外部系统，请求体若能带 `tenant_id`，一个租户的密钥就能把
用量（以及 `feature_llm_usage` 的成本归属）写到另一个租户账上。所以租户**只能**
来自密钥本身；密钥绑定哪个租户，用量就记在哪个租户。

## 为什么 catalog 不需要 scope

标签口径是对外契约：调用方得能对着同一份标签表做二次聚合，否则「服务端判了
`上菜慢` 但我这边没这个键」这种扯皮永远扯不清。

但它**仍然需要一个有效 API key**（`get_public_principal`，不校验 scope）：
「无需 scope」是说「不必为它单独申请 `ota-review:run`」，不是「匿名可读」。
标签库是业务资产（54 条明细 + 906 个关键词 + 247 条参考语句），
匿名端点只要被扫到就会被整份抓走；`/api/v1` 下也没有第二个匿名端点，
多开这个先例会让「开放 API 一律要 key」这条口径失效。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.ota_review.model_profile import OtaReviewError
from app.ota_review.schemas import (
    OtaReviewBatchRequest,
    OtaReviewBatchResponse,
    OtaReviewCatalogResponse,
)
from app.ota_review.service import (
    OTA_REVIEW_OPEN_API_SCOPE,
    catalog_response,
    execute_ota_review,
)
from app.public_api.auth import PublicPrincipal, get_public_principal, require_scopes
from app.public_api.errors import PublicAPIError

router = APIRouter(tags=["ota-review"])


def _public_error(exc: OtaReviewError) -> PublicAPIError:
    """`OtaReviewError → PublicAPIError`：状态码与 `code` 都原样带过去。

    路由层**只搬运不加工**：任何「这个错该不该报 409」的判断如果写在这里，
    企业端就会漏掉同一份判断（它走 `_ota_http_error`）。
    `code` 会原样进 `problem+json` 的 `code` 字段，外部按它分支。
    """

    return PublicAPIError(exc.status_code, exc.code, exc.message)


@router.get(
    "/ota-review/catalog",
    response_model=OtaReviewCatalogResponse,
    summary="OTA review tag catalog",
    description=(
        "返回打标用的标签库全量（维度 / 分类 / 明细，含 keywords 与 examples）"
        "与 `catalog_version`。**不需要 `ota-review:run` scope**：标签口径是对外契约，"
        "调用方需要它做二次聚合；但仍需一个有效 API key。"
    ),
)
def get_ota_review_catalog(
    principal: PublicPrincipal = Depends(get_public_principal),
) -> OtaReviewCatalogResponse:
    # principal 仅用于鉴权（证明这是个已授权的调用方），标签库与租户无关
    del principal
    try:
        return catalog_response()
    except OtaReviewError as exc:
        raise _public_error(exc) from exc


@router.post(
    "/ota-review",
    response_model=OtaReviewBatchResponse,
    summary="Analyze OTA channel reviews",
    description=(
        "批量把 OTA 渠道评价打成「整条极性 + 命中标签」。单条失败不影响整批"
        "（该条 `error` 有值、`polarity` 为 null、`tags` 为空，批次 `ok=false`，HTTP 仍 200）；"
        "只有**全部条目都失败**才返回 5xx。模型由平台按功能统一配置，请求体不接受 "
        "`model_config_id`。"
    ),
)
def run_ota_review(
    request: OtaReviewBatchRequest,
    principal: PublicPrincipal = Depends(require_scopes(OTA_REVIEW_OPEN_API_SCOPE)),
) -> OtaReviewBatchResponse:
    # principal 只用于鉴权与租户归属（中间件从 request.state 取做审计）
    try:
        return execute_ota_review(request, tenant_id=principal.tenant_id)
    except OtaReviewError as exc:
        raise _public_error(exc) from exc