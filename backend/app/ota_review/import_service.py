"""Excel 导入的业务编排：建任务、列表、详情、重试、profile 下拉。

## 薄路由 / 厚服务的边界

`agent_apps.py` 只负责鉴权、取 `tenant_id`、读上传字节、翻译 `OtaReviewError`；
所有「能不能建」「哪些行要重试」「错误码是什么」的判断都在这里。这样开放 API
以后若复用同一套逻辑，不必把判断再抄一遍。

## 测试护栏（2026-12-04 事故）

本模块**从不 import 全局 engine**：`db: Session` 必须由调用方（企业端路由的
`get_session`，测试的内存 SQLite）显式注入。`_require_session()` 在收到 None 时
直接抛错，pytest 下尤其明确——绝不悄悄回落到远端生产 PG。

## 调度留口

`schedule_import_job()` 现在委托给 `import_jobs`（T15：rq 优先 + 进程内兜底）。
本模块只在 job **commit 之后**调用它，保证 worker 一定能看到已落库的行；建单与
重试共用同一入口，重试后的重新入队也走这里。
"""

from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime
from typing import Any

from sqlmodel import Session, func, select

from app.config import get_settings
from app.db.models import OtaReviewImportJob, OtaReviewImportRow, utc_now
from app.ota_review.excel_reader import ParsedWorkbook, build_preview, read_workbook
from app.ota_review.import_profiles import NORMALIZATION_ID, get_registry
from app.ota_review.import_schemas import (
    ERR_IMPORT_EMPTY_SHEET,
    ERR_IMPORT_FILE_INVALID,
    ERR_IMPORT_JOB_NOT_FOUND,
    ERR_IMPORT_JOB_RUNNING,
    ERR_IMPORT_NO_RETRYABLE_ROWS,
    ERR_IMPORT_TOO_LARGE,
    ERR_IMPORT_TOO_MANY_RUNNING_JOBS,
    OtaReviewImportColumnMap,
    OtaReviewImportCreateResponse,
    OtaReviewImportJobDetailResponse,
    OtaReviewImportJobListResponse,
    OtaReviewImportJobView,
    OtaReviewImportPreviewResponse,
    OtaReviewImportProfilesResponse,
    OtaReviewImportRowView,
    OtaReviewImportTokenTotals,
    OtaReviewProfileView,
)
from app.ota_review.model_profile import OtaReviewError

#: metadata_json 只放摘要，不把 5000 行的 warning 全塞进去。
MAX_METADATA_WARNINGS = 50


def _require_session(db: Session | None) -> Session:
    """强制使用注入的 Session；不存在时抛错而不是回落全局 engine。"""

    if db is not None:
        return db
    if "pytest" in sys.modules:
        raise RuntimeError(
            "import_service requires an injected Session; refusing to fall back to the "
            "production engine under pytest. Pass db=<in-memory Session> explicitly."
        )
    raise RuntimeError("import_service requires an injected Session (db=None)")


def schedule_import_job(
    job_id: str, *, tenant_id: str | None = None, filename: str | None = None
) -> bool:
    """委托给 T15 的真实调度器（rq 优先、进程内兜底、双挂则 job failed）。

    保留函数壳是为了让本模块保持「薄路由 / 厚服务」的边界：建单与重试只认
    本模块的同名函数，真正的队列实现集中在 `import_jobs`。局部导入避免
    `import_jobs` → `service` → 本模块的循环依赖。
    """

    from app.ota_review.import_jobs import schedule_import_job as _schedule

    return _schedule(job_id, tenant_id=tenant_id, filename=filename)


def _metadata_int(metadata: dict[str, Any], key: str) -> int:
    """metadata 里的计数容错读取：历史数据/手写配置可能是字符串或空值。"""

    try:
        return max(0, int(metadata.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _metadata_float(metadata: dict[str, Any], key: str) -> float:
    try:
        return max(0.0, float(metadata.get(key) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _fallback_elapsed_ms(job: OtaReviewImportJob) -> float:
    """旧任务没有累计 `elapsed_ms` 时按时间戳兜底（running 任务取到当前时刻）。"""

    started = job.started_at
    if started is None:
        return 0.0
    finished = job.finished_at
    if finished is None:
        if job.status != "running":
            return 0.0
        finished = utc_now()
    try:
        return max(0.0, (finished - started).total_seconds() * 1000.0)
    except TypeError:  # naive/aware 混用等历史脏数据：不因展示字段炸接口
        return 0.0


def _job_view(job: OtaReviewImportJob) -> OtaReviewImportJobView:
    """ORM → 视图：只带摘要字段，`metadata_json` 已由建单阶段裁剪。"""

    metadata = job.metadata_json or {}
    prompt_tokens = _metadata_int(metadata, "prompt_tokens")
    completion_tokens = _metadata_int(metadata, "completion_tokens")
    total_tokens = _metadata_int(metadata, "total_tokens") or (prompt_tokens + completion_tokens)
    elapsed_ms = _metadata_float(metadata, "elapsed_ms") or _fallback_elapsed_ms(job)
    return OtaReviewImportJobView(
        id=job.id,
        filename=job.filename,
        status=job.status,
        stage=job.stage,
        progress=float(job.progress or 0.0),
        total_rows=int(job.total_rows or 0),
        succeeded_rows=int(job.succeeded_rows or 0),
        failed_rows=int(job.failed_rows or 0),
        synced_rows=int(job.synced_rows or 0),
        sync_status=job.sync_status or "none",
        error=job.error,
        metadata_json=metadata,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        elapsed_ms=round(elapsed_ms, 1),
    )


def _profile_view(profile: dict[str, Any]) -> OtaReviewProfileView:
    return OtaReviewProfileView(
        id=str(profile.get("id", "")),
        name=str(profile.get("name", "")),
        channel=str(profile.get("channel", "")),
        sheet_name_hint=str(profile.get("sheet_name_hint", "") or ""),
        score_parser=profile.get("score_parser", "none"),
        required_headers=list(profile.get("required_headers") or []),
        optional_headers=list(profile.get("optional_headers") or []),
        semantic_fields=dict(profile.get("semantic_fields") or {}),
    )


def _validate_upload(filename: str, data: bytes, settings: Any) -> None:
    """上传前置校验：后缀、非空、字节上限。行数是解析后才知道的，见 `create_import_job`。"""

    if not filename or not filename.lower().endswith(".xlsx"):
        raise OtaReviewError(
            400, ERR_IMPORT_FILE_INVALID, "仅支持 .xlsx 格式的 Excel 文件"
        )
    if not data:
        raise OtaReviewError(400, ERR_IMPORT_FILE_INVALID, "Excel 文件内容为空")
    if len(data) > settings.ota_review_import_max_bytes:
        raise OtaReviewError(
            400,
            ERR_IMPORT_TOO_LARGE,
            f"Excel 文件超过 {settings.ota_review_import_max_bytes // (1024 * 1024)}MB 上限",
        )


def _parse_or_raise(
    data: bytes, override: OtaReviewImportColumnMap | None, settings: Any
) -> ParsedWorkbook:
    """解析工作簿并做行数校验；预览与建单两条路径共用，抛错顺序与文案逐字一致。

    抽出来的唯一目的就是让 `preview_import()` 与 `create_import_job()` 对同一个
    文件给出**完全相同**的识别结果与错误码：若各写一份，哪天改了上限文案，两条
    路径就会对同一个文件给出不同的 400。
    """

    parsed = read_workbook(data, override=override)
    if not parsed.rows:
        raise OtaReviewError(400, ERR_IMPORT_EMPTY_SHEET, "Excel 中没有有效数据行")
    if len(parsed.rows) > settings.ota_review_import_max_rows:
        raise OtaReviewError(
            400,
            ERR_IMPORT_FILE_INVALID,
            f"Excel 数据行数 {len(parsed.rows)} 超过上限 {settings.ota_review_import_max_rows}",
        )
    return parsed


def _metadata(parsed: ParsedWorkbook, settings: Any) -> dict[str, Any]:
    """任务摘要：原表字段逐行存 rows，这里只放列名与映射。"""

    return {
        "profile_id": parsed.profile_id,
        "profile_name": parsed.profile.get("name"),
        "sheet_name": parsed.sheet_name,
        "headers": parsed.headers,
        "column_map": parsed.column_map,
        "row_count": len(parsed.rows),
        "skipped_rows": len(parsed.skipped),
        "warnings": parsed.warnings[:MAX_METADATA_WARNINGS],
        # worker 在 T15 分析时回填真实标签库版本；建单阶段不读标签库文件。
        "catalog_version": None,
        "max_batch": settings.ota_review_max_batch,
        "retry_count": 0,
    }


def create_import_job(
    db: Session,
    *,
    tenant_id: str,
    user_id: str,
    filename: str,
    data: bytes,
    override: OtaReviewImportColumnMap | None,
) -> OtaReviewImportCreateResponse:
    """校验 → 解析 → 建 job + 逐行 rows → commit → 触发调度。

    `tenant_id` 只能由调用方从登录态传入；请求体/id 参数永远不参与。租户并发
    上限统计 `queued + running`，防止一次拖十个文件把 worker 占满。
    """

    session = _require_session(db)
    settings = get_settings()
    _validate_upload(filename, data, settings)

    running_count = session.exec(
        select(func.count())
        .select_from(OtaReviewImportJob)
        .where(
            OtaReviewImportJob.tenant_id == tenant_id,
            OtaReviewImportJob.status.in_(("queued", "running")),
        )
    ).one()
    if int(running_count or 0) >= settings.ota_review_import_max_running_per_tenant:
        raise OtaReviewError(
            400,
            ERR_IMPORT_TOO_MANY_RUNNING_JOBS,
            f"该租户已有 {running_count} 个进行中的导入任务，请等待完成再上传",
        )

    parsed = _parse_or_raise(data, override, settings)

    now = datetime.now(UTC).replace(tzinfo=None)
    job = OtaReviewImportJob(
        tenant_id=tenant_id,
        user_id=user_id or None,
        filename=filename,
        source_sha256=hashlib.sha256(data).hexdigest(),
        status="queued",
        stage="queued",
        progress=0.0,
        total_rows=len(parsed.rows),
        metadata_json=_metadata(parsed, settings),
        created_at=now,
        updated_at=now,
    )
    session.add(job)
    session.flush()  # 取 job.id，复合 PK 的 rows 依赖它

    for row in parsed.rows:
        parse_failed_json: dict[str, Any] | None = (
            {"error": "正文为空，已跳过", "parse_failed": True} if row.parse_failed else None
        )
        session.add(
            OtaReviewImportRow(
                job_id=job.id,
                row_index=row.row_index,
                tenant_id=tenant_id,
                excel_row=row.excel_row,
                source_fields_json=row.source_fields,
                content=row.content,
                rating_normalized=row.rating_normalized,
                analysis_status="failed" if row.parse_failed else "pending",
                analysis_json=parse_failed_json or {},
                created_at=now,
                updated_at=now,
            )
        )

    session.commit()
    session.refresh(job)
    schedule_import_job(job.id, tenant_id=tenant_id, filename=filename)

    return OtaReviewImportCreateResponse(
        job=_job_view(job),
        profile=_profile_view(parsed.profile),
        preview=build_preview(parsed),
        warnings=parsed.warnings,
    )


def preview_import(
    *, filename: str, data: bytes, override: OtaReviewImportColumnMap | None
) -> OtaReviewImportPreviewResponse:
    """选文件后的解析预览：**只解析、不建任务、不落库、不调度**。

    刻意不接收 `db` 参数——没有 Session 就不可能「顺手」写库；这也是本函数与
    `create_import_job()` 在签名上的差别，一眼能看出谁碰数据库、谁不碰。

    预览接口不建任务，所以也不校验租户并发上限——上限在真正建单时才生效
    （否则用户只是选个文件就会被挡住，且并发名额也没被占用）。

    上传前置校验（后缀/空文件/字节上限）与解析校验（空表/行数上限）仍照跑：
    预览的价值就在于「点确认之前就知道会不会失败」。
    """

    settings = get_settings()
    _validate_upload(filename, data, settings)
    parsed = _parse_or_raise(data, override, settings)
    return OtaReviewImportPreviewResponse(
        profile=_profile_view(parsed.profile),
        headers=parsed.headers,
        column_map=parsed.column_map,
        total_rows=len(parsed.rows),
        skipped_rows=len(parsed.skipped),
        warnings=parsed.warnings,
    )


def list_jobs(
    db: Session,
    *,
    tenant_id: str,
    status: str | None,
    limit: int,
    offset: int,
) -> OtaReviewImportJobListResponse:
    """当前租户的任务列表，按创建时间倒序；未知 status 自然返回空列表。"""

    session = _require_session(db)
    conditions = [OtaReviewImportJob.tenant_id == tenant_id]
    if status:
        conditions.append(OtaReviewImportJob.status == status)

    total = int(
        session.exec(
            select(func.count()).select_from(OtaReviewImportJob).where(*conditions)
        ).one()
        or 0
    )
    jobs = session.exec(
        select(OtaReviewImportJob)
        .where(*conditions)
        .order_by(OtaReviewImportJob.created_at.desc(), OtaReviewImportJob.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    return OtaReviewImportJobListResponse(
        items=[_job_view(job) for job in jobs],
        total=total,
        limit=limit,
        offset=offset,
        totals=_job_totals(session, tenant_id),
    )


def _job_totals(session: Session, tenant_id: str) -> OtaReviewImportTokenTotals:
    """列表页顶部累计：当前租户**全部**任务（不受 status 筛选影响）。

    token 计数存在 `metadata_json`（不给存量表加列），用 JSON 取值的 SQL 聚合，
    避免把每个任务的整份 metadata 拉回 Python。缺 key 的老任务按 0 计。
    """

    prompt_sum, completion_sum = session.exec(
        select(
            func.coalesce(
                func.sum(OtaReviewImportJob.metadata_json["prompt_tokens"].as_integer()), 0
            ),
            func.coalesce(
                func.sum(OtaReviewImportJob.metadata_json["completion_tokens"].as_integer()), 0
            ),
        ).where(OtaReviewImportJob.tenant_id == tenant_id)
    ).one()
    jobs_count = session.exec(
        select(func.count())
        .select_from(OtaReviewImportJob)
        .where(OtaReviewImportJob.tenant_id == tenant_id)
    ).one()
    prompt_tokens = int(prompt_sum or 0)
    completion_tokens = int(completion_sum or 0)
    return OtaReviewImportTokenTotals(
        jobs=int(jobs_count or 0),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )


def _get_tenant_job(
    session: Session, tenant_id: str, job_id: str
) -> OtaReviewImportJob:
    """详情/重试共用：跨租户一律当不存在（404），不泄露别人的任务。"""

    job = session.get(OtaReviewImportJob, job_id)
    if job is None or job.tenant_id != tenant_id:
        raise OtaReviewError(404, ERR_IMPORT_JOB_NOT_FOUND, "导入任务不存在")
    return job


def get_job(
    db: Session,
    *,
    tenant_id: str,
    job_id: str,
    row_offset: int,
    row_limit: int,
    analysis_status: str | None,
    sync_status: str | None,
    include_source: bool,
) -> OtaReviewImportJobDetailResponse:
    """任务详情 + 行明细分页；`include_source=false` 时不下发原表字段。"""

    session = _require_session(db)
    job = _get_tenant_job(session, tenant_id, job_id)

    conditions = [
        OtaReviewImportRow.job_id == job_id,
        OtaReviewImportRow.tenant_id == tenant_id,
    ]
    if analysis_status:
        conditions.append(OtaReviewImportRow.analysis_status == analysis_status)
    if sync_status:
        conditions.append(OtaReviewImportRow.sync_status == sync_status)

    total = int(
        session.exec(
            select(func.count()).select_from(OtaReviewImportRow).where(*conditions)
        ).one()
        or 0
    )
    rows = session.exec(
        select(OtaReviewImportRow)
        .where(*conditions)
        .order_by(OtaReviewImportRow.row_index.asc())
        .offset(row_offset)
        .limit(row_limit)
    ).all()

    views = [
        OtaReviewImportRowView(
            row_index=row.row_index,
            excel_row=row.excel_row,
            content=row.content,
            rating_normalized=row.rating_normalized,
            analysis_status=row.analysis_status,
            analysis_json=row.analysis_json or {},
            sync_status=row.sync_status or "none",
            source_fields_json=row.source_fields_json if include_source else None,
        )
        for row in rows
    ]
    return OtaReviewImportJobDetailResponse(
        job=_job_view(job),
        rows=views,
        total=total,
        row_offset=row_offset,
        row_limit=row_limit,
    )


def retry_job(
    db: Session, *, tenant_id: str, job_id: str, only_failed: bool
) -> OtaReviewImportJobView:
    """重置失败行并重新入队；成功行（含 `analysis_json`）字节不动。

    `only_failed=false` 是显式全量重试：重置所有非 succeeded 行；解析阶段就
    失败的空正文行（`parse_failed=true`）两种模式都跳过——重试修不好空正文。
    """

    session = _require_session(db)
    job = _get_tenant_job(session, tenant_id, job_id)
    if job.status in ("queued", "running"):
        raise OtaReviewError(
            409, ERR_IMPORT_JOB_RUNNING, "导入任务正在执行中，不能重试"
        )

    rows = session.exec(
        select(OtaReviewImportRow).where(
            OtaReviewImportRow.job_id == job_id,
            OtaReviewImportRow.tenant_id == tenant_id,
        )
    ).all()
    targets: list[OtaReviewImportRow] = []
    for row in rows:
        if (row.analysis_json or {}).get("parse_failed"):
            continue
        if only_failed:
            if row.analysis_status == "failed":
                targets.append(row)
        elif row.analysis_status != "succeeded":
            targets.append(row)

    if not targets:
        raise OtaReviewError(
            400, ERR_IMPORT_NO_RETRYABLE_ROWS, "没有可重试的数据行"
        )

    now = datetime.now(UTC).replace(tzinfo=None)
    for row in targets:
        row.analysis_status = "pending"
        row.analysis_json = {}
        row.updated_at = now
        session.add(row)

    metadata = dict(job.metadata_json or {})
    metadata["retry_count"] = int(metadata.get("retry_count") or 0) + 1
    job.status = "running"
    job.stage = "analyzing"
    job.error = None
    job.metadata_json = metadata
    job.updated_at = now
    session.add(job)
    session.commit()
    session.refresh(job)

    schedule_import_job(job.id, tenant_id=tenant_id, filename=job.filename)
    return _job_view(job)


def list_import_profiles() -> OtaReviewImportProfilesResponse:
    """`GET /ota-review:import-profiles`：P1 手工映射下拉的数据源。"""

    registry = get_registry()
    return OtaReviewImportProfilesResponse(
        version=registry.version,
        normalization=NORMALIZATION_ID,
        profiles=[_profile_view(profile) for profile in registry.profiles],
    )
