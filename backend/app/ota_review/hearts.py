"""HEARTS 同步（占位实现）：payload 组装、幂等键、逐行状态回写。

## 结构约定（PRD 结论 6）

payload 顶层**恰为** `job_id / content / source_fields / analysis` 四键：

* `source_fields` 是原表头→原值的保序拷贝，评分原值（`5星` / `5.0`）留在原表头 key
  下，归一值放保留命名空间 `__score_normalized__`。重名列（美团已有「评价」、
  抖音已有「评价时间」）因此不会被语义字段扁平覆盖。
* `analysis.tags` 是完整 `ReviewTag` 对象数组；溯源字段（tagger_version /
  catalog_version / model_id / model）随行保存，同步时不再查标签库或模型配置。
* 幂等键 `job_id:row_index:sha1(canonical_json(payload_without_key))[:16]` 由内容
  决定；同一行重复点同步得到同一个 key，真实 HTTP 推送启用后可据此去重。

`push_payload()` 本期是 TODO stub：配置存在即成功，不真发请求；api_key 只作为
参数传给 stub，**绝不打印、不写日志、不进 payload**。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from app.config import get_settings
from app.db.models import OtaReviewImportJob, OtaReviewImportRow, utc_now
from app.ota_review.hearts_config import get_hearts_config
from app.ota_review.import_schemas import (
    ERR_IMPORT_ANALYSIS_NOT_FINISHED,
    ERR_IMPORT_INLINE_TOO_MANY_RESULTS,
    ERR_IMPORT_JOB_NOT_FOUND,
    ERR_IMPORT_SYNC_NO_RESULT,
    HEARTS_NOT_CONFIGURED_MESSAGE,
    OtaReviewInlineAnalysisMeta,
    OtaReviewSyncInlineRequest,
    OtaReviewSyncResponse,
    OtaReviewSyncRowView,
)
from app.ota_review.model_profile import OtaReviewError
from app.ota_review.schemas import ReviewResult
from app.ota_review.tagger import TAGGER_VERSION

#: 保留命名空间：与任何原表头都不可能撞名。
SCORE_NORMALIZED_KEY = "__score_normalized__"

_ANALYSIS_FIELDS: tuple[str, str, str, str, str] = (
    "polarity",
    "tags",
    "tagger_version",
    "catalog_version",
    "model_id",
    "model",
)

_ANALYSIS_NOT_FINISHED_MESSAGE = "任务分析尚未完成，请稍后同步"
_JOB_NOT_FOUND_MESSAGE = "导入任务不存在或无权访问"
_SYNC_NO_RESULT_MESSAGE = "没有可同步的分析结果"
_PUSH_STUB_DETAIL = "TODO: 真实 HTTP 推送待启用（P2-4）；配置校验已通过"

#: 内联建单的标识：与 Excel job 共用表，只靠 metadata_json.source 区分来源。
INLINE_SOURCE = "inline_paste"
INLINE_FILENAME = "粘贴点评分析（内联）"
#: 批量指纹只取「参与同步的语义字段」；溯源/渠道等非语义字段变化不产生新 job。
INLINE_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "id",
    "text",
    "polarity",
    "tags",
    "reason",
    "truncated",
    "low_confidence",
)


@dataclass(frozen=True)
class PushResult:
    """一次推送的结果（占位期只有成功路径）。"""

    ok: bool = True
    transport: str = "TODO_STUB"
    detail: str = _PUSH_STUB_DETAIL


def _analysis_payload(raw: dict[str, Any] | None) -> dict[str, Any]:
    """从行内分析结果抽取 6 个字段；tags 保持完整对象，不丢 `detail_code`。"""

    analysis = raw if isinstance(raw, dict) else {}
    result: dict[str, Any] = {}
    for field in _ANALYSIS_FIELDS:
        result[field] = analysis.get(field)

    tags = analysis.get("tags") or []
    normalized_tags: list[dict[str, Any]] = []
    for tag in tags:
        if isinstance(tag, dict):
            normalized_tags.append(dict(tag))
        elif hasattr(tag, "model_dump"):
            normalized_tags.append(dict(tag.model_dump()))
    result["tags"] = normalized_tags
    return result


def build_payload(job: OtaReviewImportJob, row: OtaReviewImportRow) -> dict[str, Any]:
    """组装单行 payload；只读取，不修改 job / row 及其 JSON 字段。"""

    source_fields = dict(row.source_fields_json or {})
    if row.rating_normalized is not None:
        source_fields[SCORE_NORMALIZED_KEY] = row.rating_normalized

    return {
        "job_id": job.id,
        "content": row.content,
        "source_fields": source_fields,
        "analysis": _analysis_payload(row.analysis_json),
    }


def build_idempotency_key(payload: dict[str, Any], row_index: int | None = None) -> str:
    """`job_id:row_index:sha1(canonical_json_without_key)[:16]`，同内容同 key。

    `build_payload()` 的四键 payload 不含行号，因此行号由调用方显式传入
    （未传时读保留键 `__row_index__`，再缺省为 0）。入参若已带
    `idempotency_key` 会先剔除，避免把 key 自己算进去。
    """

    without_key = {
        key: value
        for key, value in payload.items()
        if key not in ("idempotency_key", "__row_index__")
    }
    canonical = json.dumps(
        without_key,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:16]
    job_id = str(without_key.get("job_id") or "")
    index = row_index if row_index is not None else int(payload.get("__row_index__") or 0)
    return f"{job_id}:{index}:{digest}"


def push_payload(url: str, payload: dict[str, Any], api_key: str | None, timeout: int) -> PushResult:
    """TODO stub：配置完整即视为成功，不发送 HTTP、不打印 api_key。

    真实推送在 P2-4 补：届时 `api_key` 只放进请求头，`detail` 也不得回显它。
    """

    del url, payload, api_key, timeout
    return PushResult()


def _require_session(db: Session | None) -> Session:
    """强制注入 Session；pytest 下禁止隐式回落 `app.db.engine`。"""

    if db is not None:
        return db
    raise RuntimeError("sync_job requires an injected Session; refusing to fall back to a global engine")


def sync_job(
    db: Session,
    *,
    tenant_id: str,
    job_id: str,
    url_override: str | None,
    row_indices: list[int] | None,
) -> OtaReviewSyncResponse:
    """逐行同步一份导入任务，回写行状态并聚合 job.sync_status。

    默认只处理 `analysis_status=succeeded` 且未 `synced` 的行；显式 `row_indices`
    用于补同步，此时忽略历史 `sync_status`（但不放宽分析状态限制，避免把失败
    结果推到下游）。已 synced / 分析未成功的行计入 `skipped`。
    """

    session = _require_session(db)
    job = session.exec(
        select(OtaReviewImportJob).where(
            OtaReviewImportJob.id == job_id,
            OtaReviewImportJob.tenant_id == tenant_id,
        )
    ).first()
    if job is None:
        raise OtaReviewError(404, ERR_IMPORT_JOB_NOT_FOUND, _JOB_NOT_FOUND_MESSAGE)
    if job.status in ("queued", "running"):
        raise OtaReviewError(409, ERR_IMPORT_ANALYSIS_NOT_FINISHED, _ANALYSIS_NOT_FINISHED_MESSAGE)

    all_rows = list(
        session.exec(
            select(OtaReviewImportRow)
            .where(
                OtaReviewImportRow.job_id == job_id,
                OtaReviewImportRow.tenant_id == tenant_id,
            )
            .order_by(OtaReviewImportRow.row_index)
        ).all()
    )
    requested = set(row_indices or []) if row_indices is not None else None
    candidates: list[OtaReviewImportRow] = []
    skipped = 0
    for row in all_rows:
        if requested is not None and row.row_index not in requested:
            continue
        if row.analysis_status != "succeeded":
            skipped += 1
            continue
        if requested is None and row.sync_status == "synced":
            skipped += 1
            continue
        candidates.append(row)

    if not candidates:
        raise OtaReviewError(400, ERR_IMPORT_SYNC_NO_RESULT, _SYNC_NO_RESULT_MESSAGE)

    config = get_hearts_config()
    if config is None:
        raise OtaReviewError(503, "HEARTS_NOT_CONFIGURED", HEARTS_NOT_CONFIGURED_MESSAGE)
    url = config.resolve_url(url_override)

    synced = 0
    failed = 0
    row_views: list[OtaReviewSyncRowView] = []
    now: datetime = utc_now()
    for row in candidates:
        try:
            payload = build_payload(job, row)
            key = build_idempotency_key(payload, row.row_index)
            # key 由四键 payload 决定；发给下游时才附加，保证 build_payload 契约稳定。
            outbound = {**payload, "idempotency_key": key}
            result = push_payload(url, outbound, config.api_key, config.timeout_seconds)
            if not result.ok:
                raise RuntimeError(result.detail)
            row.sync_status = "synced"
            row.sync_error = None
            row.synced_at = now
            row.idempotency_key = key
            row.updated_at = now
            synced += 1
        except Exception as exc:  # 单行失败不拖垮其余行
            failed += 1
            row.sync_status = "failed"
            row.sync_error = str(exc)[:500]
            row.synced_at = None
            row.updated_at = utc_now()
        row_views.append(
            OtaReviewSyncRowView(
                row_index=row.row_index,
                sync_status=str(row.sync_status),
                sync_error=row.sync_error,
                idempotency_key=row.idempotency_key,
            )
        )

    synced_rows = sum(1 for row in all_rows if row.sync_status == "synced")
    failed_rows = sum(1 for row in all_rows if row.sync_status == "failed")
    total_rows = len(all_rows)
    if total_rows and synced_rows == total_rows:
        job.sync_status = "synced"
    elif synced_rows == 0 and failed_rows and failed_rows == total_rows:
        job.sync_status = "failed"
    elif synced_rows or failed_rows:
        job.sync_status = "partial"
    else:
        job.sync_status = "none"
    job.synced_rows = synced_rows
    job.updated_at = utc_now()
    session.add_all([*candidates, job])
    session.commit()

    return OtaReviewSyncResponse(
        job_id=job.id,
        total=sum(1 for row in all_rows if requested is None or row.row_index in requested),
        synced=synced,
        failed=failed,
        skipped=skipped,
        rows=row_views,
    )


# ---------------------------------------------------------------------------
# T18：粘贴点评路径的内联建单同步
# ---------------------------------------------------------------------------
#
# 结果在浏览器里已经分析完，这里只做「落库 → 复用同一 sync_job」。全程禁止调用
# execute_ota_review() / Tagger.tag_many() / resolve_feature_model()：重跑等于重复
# 烧 token，且缺模型配置不应阻断同步。


def inline_batch_fingerprint(results: list[ReviewResult]) -> str:
    """语义字段规范化 JSON 后 SHA-256，得整批的稳定指纹。

    只取 `INLINE_FINGERPRINT_FIELDS`；`error` / `channel` / `store_id` / 溯源字段
    不参与——过滤后留下的都是已成功分析的结果，重复点击的 payload 完全一致。
    列表顺序参与指纹（同一批结果换个顺序视为不同批）。
    """

    normalized = [
        result.model_dump(mode="json", include=set(INLINE_FINGERPRINT_FIELDS))
        for result in results
    ]
    canonical = json.dumps(
        normalized,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _inline_analysis_json(
    result: ReviewResult, analysis_meta: OtaReviewInlineAnalysisMeta | None
) -> dict[str, Any]:
    """把 v1 `ReviewResult` 全字段 + 溯源落进行级 `analysis_json`。

    `build_payload()` 只读其中 6 个同步字段，其余字段留存便于详情回溯；缺省
    `tagger_version` 取 v1 常量，其余溯源字段为空串（与 T15 的 None 口径不同，
    内联路径没有真实批次响应可取，不能凭空造）。
    """

    meta = analysis_meta or OtaReviewInlineAnalysisMeta()
    return {
        "id": result.id,
        "text": result.text,
        "channel": result.channel,
        "store_id": result.store_id,
        "polarity": result.polarity,
        "truncated": bool(result.truncated),
        "tags": [tag.model_dump() for tag in result.tags],
        "reason": result.reason,
        "low_confidence": bool(result.low_confidence),
        "error": result.error,
        "tagger_version": meta.tagger_version or TAGGER_VERSION,
        "catalog_version": meta.catalog_version or "",
        "model_id": meta.model_id or "",
        "model": meta.model or "",
        "warnings": [],
    }


def create_or_reuse_inline_job(
    db: Session,
    *,
    tenant_id: str,
    user_id: str,
    results: list[ReviewResult],
    analysis_meta: OtaReviewInlineAnalysisMeta | None,
    batch_sha256: str,
) -> OtaReviewImportJob:
    """按 `tenant_id + source_sha256` 查复用；未命中才建 succeeded job + rows。

    Python 侧再校验 `metadata_json["source"] == INLINE_SOURCE`，避免误把同一份
    SHA-256 的 Excel 任务当成本批的 job。只 `flush()` 不 `commit()`：由后续
    `sync_job()` 统一提交；配置缺失导致同步失败时整批回滚，不留半成品任务。
    """

    session = _require_session(db)
    existing = list(
        session.exec(
            select(OtaReviewImportJob)
            .where(
                OtaReviewImportJob.tenant_id == tenant_id,
                OtaReviewImportJob.source_sha256 == batch_sha256,
            )
            .order_by(OtaReviewImportJob.created_at)
        ).all()
    )
    for candidate in existing:
        metadata = candidate.metadata_json if isinstance(candidate.metadata_json, dict) else {}
        if metadata.get("source") == INLINE_SOURCE:
            return candidate

    now = utc_now()
    row_count = len(results)
    job = OtaReviewImportJob(
        tenant_id=tenant_id,
        user_id=user_id,
        filename=INLINE_FILENAME,
        source_sha256=batch_sha256,
        status="succeeded",
        stage="done",
        progress=1.0,
        total_rows=row_count,
        succeeded_rows=row_count,
        failed_rows=0,
        synced_rows=0,
        sync_status="none",
        error=None,
        metadata_json={
            "source": INLINE_SOURCE,
            "profile_id": None,
            "sheet_name": None,
            "headers": [],
            "column_map": None,
            "row_count": row_count,
            "max_batch": int(get_settings().ota_review_max_batch),
            "inline_batch_sha256": batch_sha256,
        },
        created_at=now,
        started_at=now,
        finished_at=now,
        updated_at=now,
    )
    session.add(job)
    session.flush()

    for index, result in enumerate(results, start=1):
        session.add(
            OtaReviewImportRow(
                job_id=job.id,
                row_index=index,
                tenant_id=tenant_id,
                excel_row=index,
                source_fields_json={},
                content=result.text,
                rating_normalized=None,
                analysis_status="succeeded",
                analysis_json=_inline_analysis_json(result, analysis_meta),
                sync_status="none",
                created_at=now,
                updated_at=now,
            )
        )
    session.flush()
    return job


def _all_rows_synced(session: Session, *, tenant_id: str, job_id: str) -> list[OtaReviewImportRow]:
    """复用 job 的所有行都已成功同步时返回这些行，否则返回空列表。"""

    rows = list(
        session.exec(
            select(OtaReviewImportRow)
            .where(
                OtaReviewImportRow.job_id == job_id,
                OtaReviewImportRow.tenant_id == tenant_id,
            )
            .order_by(OtaReviewImportRow.row_index)
        ).all()
    )
    if rows and all(
        row.analysis_status == "succeeded" and row.sync_status == "synced" for row in rows
    ):
        return rows
    return []


def _skipped_sync_response(job_id: str, rows: list[OtaReviewImportRow]) -> OtaReviewSyncResponse:
    """重复点击的预期响应：`synced=0 / skipped=n`，前端仍按成功 toast 展示。"""

    return OtaReviewSyncResponse(
        job_id=job_id,
        total=len(rows),
        synced=0,
        failed=0,
        skipped=len(rows),
        rows=[
            OtaReviewSyncRowView(
                row_index=row.row_index,
                sync_status=str(row.sync_status),
                sync_error=row.sync_error,
                idempotency_key=row.idempotency_key,
            )
            for row in rows
        ],
    )


def sync_inline(
    db: Session,
    *,
    tenant_id: str,
    user_id: str,
    request: OtaReviewSyncInlineRequest,
) -> OtaReviewSyncResponse:
    """粘贴路径：校验 → 过滤 → 指纹去重 → 建/复用 job → 走同一 `sync_job()`。

    顺序固定（ARCH §3.4.1），业务错误统一抛 `OtaReviewError` 由路由翻译。
    重复点击复用旧 job 且全部行已 synced 时，`sync_job()` 会按 Excel 路径的
    口径抛 `IMPORT_SYNC_NO_RESULT`；这里转成 `skipped=n, synced=0` 的成功响应，
    与 §3.4.1 的注释一致，且不修改 T16 的 `sync_job()` 行为。
    """

    session = _require_session(db)
    max_batch = max(1, int(get_settings().ota_review_max_batch))
    if len(request.results) > max_batch:
        raise OtaReviewError(
            400,
            ERR_IMPORT_INLINE_TOO_MANY_RESULTS,
            f"单次同步的分析结果不能超过 {max_batch} 条",
        )

    valid = [
        result
        for result in request.results
        if result.error is None and result.polarity is not None
    ]
    if not valid:
        raise OtaReviewError(400, ERR_IMPORT_SYNC_NO_RESULT, _SYNC_NO_RESULT_MESSAGE)

    batch_sha256 = inline_batch_fingerprint(valid)
    job = create_or_reuse_inline_job(
        session,
        tenant_id=tenant_id,
        user_id=user_id,
        results=valid,
        analysis_meta=request.analysis_meta,
        batch_sha256=batch_sha256,
    )

    repeated_rows = _all_rows_synced(session, tenant_id=tenant_id, job_id=job.id)
    try:
        return sync_job(
            session,
            tenant_id=tenant_id,
            job_id=job.id,
            url_override=request.url,
            row_indices=None,
        )
    except OtaReviewError as exc:
        if exc.code == ERR_IMPORT_SYNC_NO_RESULT and repeated_rows:
            return _skipped_sync_response(job.id, repeated_rows)
        raise
