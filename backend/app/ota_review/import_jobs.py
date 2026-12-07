"""OTA Excel 导入的异步 worker 与调度入口（T15）。

## 为什么 worker 只接 job_id

rq 用 pickle 序列化 job 参数，进程内兜底队列还要把参数写进 Redis 做重启恢复。
所以入队参数必须是**可 JSON 序列化的标量**：这里只传 ``job_id``，任务的
tenant / 文件名 / 全部待分析行都由 worker 从 PG 回读（见 §8 第 1、6、8 条）。
绝不把 Excel 字节塞进队列。

## 自建 Session 与测试注入

worker 在请求结束之后才执行，请求期 Session 早已关闭，必须自建 Session。
生产用 :func:`_session_factory` 懒加载 ``app.db.engine``；**pytest 下该函数直接
抛错**，单测必须把它 monkeypatch 成内存库 Session，杜绝静默写远端生产 PG
（2026-12-04 `feature_llm_usage` 事故的同款护栏）。

`:func:`_usage_session_factory` 是 token 计数的注入点：生产返回 ``None``，
让 :func:`app.ota_review.service.execute_ota_review` 走既有全局 engine；单测传
内存 engine，验证「每批一次用量」而不碰生产基线行。

## 失败粒度

* 单行模型失败 → 只坏该行（`ReviewResult.error`），其余照常出结论；
* 整批上游失败（`OtaReviewError`）→ 只标该批行失败，继续下一批；
* 解析阶段就失败的空正文行 → worker / 重试都跳过；
* worker 顶层异常 → 整单 failed。

每批处理完立即 commit 行结果 + 计数，所以进程崩溃后重跑只会处理
``analysis_status != succeeded`` 的行，已完成批次不重烧 token。
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from typing import Any

from sqlmodel import Session, func, select

from app.config import get_settings
from app.db.models import OtaReviewImportJob, OtaReviewImportRow, utc_now
from app.ota_review import TAGGER_VERSION
from app.ota_review.model_profile import OtaReviewError
from app.ota_review.schemas import OtaReviewBatchRequest, ReviewItem

logger = logging.getLogger(__name__)

#: 进程内兜底通道的任务名（与既有 ingest / attachment_parse 同款命名）。
JOB_NAME = "ota_review_import"
#: rq 用点分路径跨进程解析函数；必须是模块级函数，不能是 bound method。
JOB_FUNC_PATH = "app.ota_review.import_jobs.run_import_job"

#: 写进 job.error 的上限，避免把整批错误拼成几万字符。
MAX_ERROR_CHARS = 1000


def _session_factory() -> Session:
    """worker 自建 Session。

    生产路径懒加载全局 engine（模块导入期不碰库）；pytest 下直接拒绝回落，
    单测必须 monkeypatch 本函数注入内存库 Session。
    """

    if "pytest" in sys.modules:
        raise RuntimeError(
            "import_jobs must not fall back to the production engine under pytest; "
            "monkeypatch app.ota_review.import_jobs._session_factory with an "
            "in-memory Session factory."
        )
    from app.db import engine

    return Session(engine)


def _usage_session_factory() -> Any | None:
    """``execute_ota_review`` 的用量写入工厂；生产 ``None``（走既有默认路径）。

    单测 monkeypatch 成本地 engine 才能断言「每批一次用量」，同时保证生产
    ``feature_llm_usage`` 基线行一个字都不会被测试改动。
    """

    return None


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, OtaReviewError):
        return f"{exc.code}: {exc.message}"
    return f"{type(exc).__name__}: {exc}"


def _mark_schedule_failed(job_id: str, reason: str) -> None:
    """双通道都失败时把 job 标 failed；本函数永不抛异常给调用方。"""

    try:
        db = _session_factory()
    except Exception:  # noqa: BLE001 - 记账失败不能拖垮上传接口
        logger.warning("导入任务调度失败后无法回写状态 job=%s", job_id, exc_info=True)
        return

    try:
        job = db.get(OtaReviewImportJob, job_id)
        if job is None:
            return
        now = utc_now()
        job.status = "failed"
        job.stage = "failed"
        job.error = reason[:MAX_ERROR_CHARS]
        job.finished_at = now
        job.updated_at = now
        db.add(job)
        db.commit()
    except Exception:  # noqa: BLE001 - 同上，调度失败已是终态，别再抛
        logger.warning("导入任务调度失败状态回写失败 job=%s", job_id, exc_info=True)
        db.rollback()
    finally:
        db.close()


def schedule_import_job(
    job_id: str, *, tenant_id: str | None = None, filename: str | None = None
) -> bool:
    """rq 优先入队，Redis 不可用 / ``scheduler_backend="poll"`` 时走进程内兜底。

    两条通道都失败时本函数把 job 标 failed 并返回 ``False``；调用方
    （建单 / 重试）照常返回业务结果，不因为后台队列抖动而 500。
    """

    settings = get_settings()

    try:
        from app.scheduled_tasks import rq_dispatch

        rq_job_id = rq_dispatch.enqueue_job(
            settings.ota_review_import_queue,
            JOB_FUNC_PATH,
            job_id,
            timeout_seconds=settings.ota_review_import_job_timeout_seconds,
        )
        if rq_job_id:
            logger.debug("导入任务已入 rq 队列 job=%s rq_job=%s", job_id, rq_job_id)
            return True
    except Exception:  # noqa: BLE001 - rq 装配异常不该影响上传接口
        logger.warning("rq 导入任务入队失败，降级进程内队列 job=%s", job_id, exc_info=True)

    try:
        from app.async_jobs import enqueue_async_job

        enqueue_async_job(
            JOB_NAME,
            run_import_job,
            job_id,
            metadata={"tenant_id": tenant_id, "filename": filename},
        )
        return True
    except Exception:  # noqa: BLE001 - 后台调度失败不该让上传接口 500
        logger.warning("导入任务调度失败 job=%s", job_id, exc_info=True)

    _mark_schedule_failed(job_id, "导入任务调度失败：rq 与进程内队列均不可用")
    return False


def run_import_job(job_id: str) -> None:
    """worker 入口：只接 ``job_id``，自建 Session，分批分析并回写进度。"""

    db = _session_factory()
    try:
        job = db.get(OtaReviewImportJob, job_id)
        if job is None:
            logger.warning("导入任务不存在，worker 跳过 job=%s", job_id)
            return

        now = utc_now()
        job.status = "running"
        job.stage = "analyzing"
        job.error = None
        job.finished_at = None
        # 重跑是一次新的 worker 运行；但保留首次开工时间，审计链不断。
        if job.started_at is None:
            job.started_at = now
        job.updated_at = now
        db.add(job)
        db.commit()

        analyze_pending_rows(db, job)
    except Exception as exc:  # noqa: BLE001 - 顶层异常才把整单标 failed
        logger.exception("导入任务 worker 顶层异常 job=%s", job_id)
        try:
            db.rollback()
            job = db.get(OtaReviewImportJob, job_id)
            if job is not None:
                now = utc_now()
                job.status = "failed"
                job.stage = "failed"
                job.error = _error_text(exc)[:MAX_ERROR_CHARS]
                job.finished_at = now
                job.updated_at = now
                db.add(job)
                db.commit()
        except Exception:  # noqa: BLE001 - 回写失败只记日志，原异常继续上抛
            logger.exception("导入任务失败状态回写失败 job=%s", job_id)
            db.rollback()
        raise
    finally:
        db.close()


def analyze_pending_rows(db: Session, job: OtaReviewImportJob) -> None:
    """按 ``ota_review_max_batch`` 分批调用 ``execute_ota_review`` 并回写。

    只处理 ``analysis_status != succeeded`` 的行 —— 这正是崩溃恢复与「仅失败行
    重试」共用的扫描口径。每批提交一次行结果与计数，已完成批次不会被重跑。
    """

    from app.ota_review import service as ota_service

    settings = get_settings()
    batch_size = max(1, int(getattr(settings, "ota_review_max_batch", 200) or 200))

    pending = list(
        db.exec(
            select(OtaReviewImportRow)
            .where(
                OtaReviewImportRow.job_id == job.id,
                OtaReviewImportRow.analysis_status != "succeeded",
            )
            .order_by(OtaReviewImportRow.row_index.asc())
        ).all()
    )

    # 解析阶段就失败的空正文行永远不进模型（重试也修不好），且必须计为失败行。
    now = utc_now()
    rows: list[OtaReviewImportRow] = []
    for row in pending:
        already_skipped = bool((row.analysis_json or {}).get("parse_failed"))
        if already_skipped or not (row.content or "").strip():
            if not already_skipped:
                row.analysis_status = "failed"
                row.analysis_json = {"error": "正文为空，已跳过", "parse_failed": True}
                row.updated_at = now
                db.add(row)
            continue
        rows.append(row)
    db.commit()

    if not rows:
        advance_job(db, job)
        return

    batch_errors: list[str] = []
    for start in range(0, len(rows), batch_size):
        chunk = rows[start : start + batch_size]
        request = build_batch_request(job, chunk)
        try:
            response = ota_service.execute_ota_review(
                request,
                tenant_id=job.tenant_id,
                session_factory=_usage_session_factory(),
            )
        except OtaReviewError as exc:
            # 整批上游失败：只坏这一批，其余批继续跑。
            message = _error_text(exc)
            batch_errors.append(f"第 {start // batch_size + 1} 批：{message}")
            _mark_batch_failed(db, chunk, message)
            db.commit()
            logger.warning("导入任务批次失败，继续下一批 job=%s error=%s", job.id, message)
            continue

        apply_batch_results(db, job, chunk, response)
        # 每批提交一次：进度与行结论同事务落库，崩溃时已完成批次不重跑。
        db.commit()

    if batch_errors:
        job.error = "; ".join(batch_errors)[:MAX_ERROR_CHARS]
        db.add(job)
    advance_job(db, job)


def build_batch_request(
    job: OtaReviewImportJob, rows: list[OtaReviewImportRow]
) -> OtaReviewBatchRequest:
    """组装一批请求；``ReviewItem.id = job:row_index`` 用于结果回写定位。"""

    return OtaReviewBatchRequest(
        reviews=[
            ReviewItem(id=f"{job.id}:{row.row_index}", text=row.content or "")
            for row in rows
        ],
        catalog_version=(job.metadata_json or {}).get("catalog_version"),
    )


def _mark_batch_failed(
    db: Session, rows: list[OtaReviewImportRow], message: str
) -> None:
    """整批失败：逐行写失败结论，不抛出，交给调用方 commit。"""

    now = utc_now()
    for row in rows:
        row.analysis_status = "failed"
        row.analysis_json = {
            "polarity": None,
            "tags": [],
            "reason": "",
            "truncated": False,
            "low_confidence": False,
            "error": message,
            "tagger_version": TAGGER_VERSION,
            "catalog_version": None,
            "model_id": None,
            "model": None,
            "warnings": [],
        }
        row.updated_at = now
        db.add(row)


def _metadata_counter(metadata: dict[str, Any], key: str) -> int:
    """metadata 计数容错读取（历史数据/手写 JSON 可能是字符串或空值）。"""

    try:
        return max(0, int(metadata.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _usage_delta(response: Any) -> tuple[int, int, float]:
    """取一批调用的 usage 增量：`(prompt_tokens, completion_tokens, elapsed_ms)`。

    假执行器（测试里的 RecordingExecutor 等）可能不填 usage，按 0 处理。
    """

    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0, 0.0

    def _as_int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    def _as_float(value: Any) -> float:
        try:
            return max(0.0, float(value or 0.0))
        except (TypeError, ValueError):
            return 0.0

    return (
        _as_int(getattr(usage, "prompt_tokens", 0)),
        _as_int(getattr(usage, "completion_tokens", 0)),
        _as_float(getattr(usage, "elapsed_ms", 0.0)),
    )


def apply_batch_results(
    db: Session,
    job: OtaReviewImportJob,
    rows: list[OtaReviewImportRow],
    response: Any,
) -> None:
    """按 id 回填单行完整结果 + 溯源；批次级字段不塞进行级 JSON。

    token 与模型耗时按批累加进 `job.metadata_json`（不给存量表加列），重试会继续
    累加——这反映真实花费，而不是「最后一次运行」的花费。
    """

    metadata = dict(job.metadata_json or {})
    metadata_changed = False
    catalog_version = str(response.catalog_version or "")
    if catalog_version and metadata.get("catalog_version") != catalog_version:
        metadata["catalog_version"] = catalog_version
        metadata_changed = True

    prompt_tokens, completion_tokens, elapsed_ms = _usage_delta(response)
    if prompt_tokens or completion_tokens or elapsed_ms:
        metadata["prompt_tokens"] = _metadata_counter(metadata, "prompt_tokens") + prompt_tokens
        metadata["completion_tokens"] = (
            _metadata_counter(metadata, "completion_tokens") + completion_tokens
        )
        metadata["total_tokens"] = (
            _metadata_counter(metadata, "total_tokens") + prompt_tokens + completion_tokens
        )
        try:
            previous_elapsed = float(metadata.get("elapsed_ms") or 0.0)
        except (TypeError, ValueError):
            previous_elapsed = 0.0
        metadata["elapsed_ms"] = round(previous_elapsed + elapsed_ms, 1)
        metadata_changed = True

    if metadata_changed:
        job.metadata_json = metadata
        db.add(job)

    results_by_id = {result.id: result for result in response.results}
    now = utc_now()
    for row in rows:
        result = results_by_id.get(f"{job.id}:{row.row_index}")
        if result is None:
            # 模型少了结果也不能把行留在 pending（否则进度永远到不了 1）。
            _mark_batch_failed(db, [row], "结果缺失：模型未返回该行")
            continue
        row.analysis_json = {
            "polarity": result.polarity,
            "tags": [tag.model_dump() for tag in result.tags],
            "reason": result.reason,
            "truncated": bool(result.truncated),
            "low_confidence": bool(result.low_confidence),
            "error": result.error,
            "tagger_version": TAGGER_VERSION,
            "catalog_version": catalog_version,
            "model_id": response.model.model_id,
            "model": response.model.model,
            "warnings": list(response.warnings),
        }
        row.analysis_status = "failed" if result.error else "succeeded"
        row.updated_at = now
        db.add(row)

    _refresh_counts(db, job)


def _refresh_counts(db: Session, job: OtaReviewImportJob) -> None:
    """从 DB 重算计数与进度（0–1），不靠内存累加，崩溃恢复天然正确。"""

    grouped = dict(
        db.exec(
            select(OtaReviewImportRow.analysis_status, func.count())
            .where(OtaReviewImportRow.job_id == job.id)
            .group_by(OtaReviewImportRow.analysis_status)
        ).all()
    )
    succeeded = int(grouped.get("succeeded") or 0)
    failed = int(grouped.get("failed") or 0)
    total = int(job.total_rows or 0)
    job.succeeded_rows = succeeded
    job.failed_rows = failed
    job.progress = round((succeeded + failed) / total, 6) if total > 0 else 0.0
    job.updated_at = utc_now()
    db.add(job)


def advance_job(db: Session, job: OtaReviewImportJob) -> None:
    """终态推进：有任一失败行 / 批次错误 → failed，否则 succeeded。"""

    _refresh_counts(db, job)
    now: datetime = utc_now()
    has_failure = bool(job.error) or (job.failed_rows or 0) > 0
    job.status = "failed" if has_failure else "succeeded"
    job.stage = "failed" if has_failure else "done"
    job.finished_at = now
    job.updated_at = now
    db.add(job)
    db.commit()
