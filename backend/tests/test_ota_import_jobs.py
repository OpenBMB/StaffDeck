"""T15 验收：异步 worker、分批分析、进度回写与双通道调度。

1. 450 行 + max_batch=200 → 3 次 execute_ota_review，行数/顺序/id 契约正确；
2. 某批 5xx 全失败不影响其余批，job 终态 failed 且 failed_rows 准确；
3. 崩溃重跑只处理 analysis_status != succeeded 的行，成功行字节不变；
4. rq 优先 / Redis 不可用 / scheduler_backend=poll 走进程内兜底，双挂标 failed；
5. 全代码库除 rq_dispatch.py 外无 import rq（AST 级守卫）；
6. token 用量仍走既有 execute_ota_review 路径、每批一次，生产基线行不变。

所有 DB 操作都用注入的内存 SQLite engine；`import_jobs._session_factory` 在
pytest 下默认直接抛错，任何漏注入都会当场变红，绝不回落远端生产 PG。
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, func, select
from sqlmodel.pool import StaticPool

from app.config import get_settings
from app.db.models import FeatureLLMUsage, OtaReviewImportJob, OtaReviewImportRow
from app.llm import LLMError
from app.llm.feature_usage import (
    FeatureUsageDelta,
    bump_feature_usage,
    read_feature_usage,
)
from app.observability.spans import start_llm_call
from app.ota_review import FEATURE_KEY, POLARITY_POSITIVE, TAGGER_VERSION
from app.ota_review import import_jobs
from app.ota_review import service as service_module
from app.ota_review.catalog import TagCatalog
from app.ota_review.model_profile import FeatureModelProfile, OtaReviewError
from app.ota_review.schemas import (
    OtaReviewBatchRequest,
    OtaReviewBatchResponse,
    OtaReviewModelInfo,
    OtaReviewUsageSummary,
    ReviewResult,
)
from app.ota_review.service import reset_shared_cache
from app.scheduled_tasks import rq_dispatch

TENANT = "tenant_a"


@dataclass
class Harness:
    engine: Any
    settings: Any


class FakeSettings:
    """只填 worker / 服务层真正读的字段，读漏了会 AttributeError 而不是静默。"""

    ota_review_max_batch: int = 200
    ota_review_import_queue: str = "ota_review_import"
    ota_review_import_job_timeout_seconds: int = 1800
    scheduler_backend: str = "rq"
    ota_review_catalog_path: str = ""
    ota_review_max_chars: int = 1500
    ota_review_max_labels: int = 6
    ota_review_concurrency: int = 4
    # 与生产默认一致（ARCH-batch-prompt §5，用户拍板 20）
    ota_review_prompt_batch_size: int = 20
    ota_review_prompt_batch_chars: int = 6000
    public_base_url: str = "https://staffdeck.example.com/"

    def __init__(self, **overrides: Any) -> None:
        for key, value in overrides.items():
            if not hasattr(type(self), key):
                raise AttributeError(f"FakeSettings 没有字段 {key}")
            setattr(self, key, value)


class StubClient:
    """真发 span 事件的假模型客户端（走与 LLMClient 同一条采集通道）。"""

    def __init__(
        self,
        *,
        prompt_tokens: int = 100,
        completion_tokens: int = 20,
        fail_texts: set[str] | None = None,
    ) -> None:
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.fail_texts = fail_texts or set()
        self.texts: list[str] = []

    def generate_json(
        self, system_prompt: str, user_payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        del system_prompt, kwargs
        # 两种应答模式（ARCH-batch-prompt §2）：单条 `{"text": ...}` 与
        # 批量 `{"items": [...]}`。批量里只要有一条 fail 文本就整批失败，
        # 由 tagger 的回退路径转成逐条重试（失败条目最终仍按条落库）。
        items = user_payload.get("items") if isinstance(user_payload, dict) else None
        if isinstance(items, list):
            batch_texts = [str(entry.get("text") or "") for entry in items if isinstance(entry, dict)]
            self.texts.append(",".join(batch_texts))
            span = start_llm_call(model="stub-model")
            if any(text in self.fail_texts for text in batch_texts):
                error = LLMError("upstream 502 bad gateway")
                span.fail(error)
                raise error
            span.finish(
                status="success",
                input_tokens=self.prompt_tokens,
                output_tokens=self.completion_tokens,
                total_tokens=self.prompt_tokens + self.completion_tokens,
            )
            return {
                "results": [
                    {"index": entry.get("index"), "polarity": "正向", "tags": []}
                    for entry in items
                    if isinstance(entry, dict)
                ]
            }
        text = str(user_payload.get("text") or "")
        self.texts.append(text)
        span = start_llm_call(model="stub-model")
        if text in self.fail_texts:
            error = LLMError("upstream 502 bad gateway")
            span.fail(error)
            raise error
        span.finish(
            status="success",
            input_tokens=self.prompt_tokens,
            output_tokens=self.completion_tokens,
            total_tokens=self.prompt_tokens + self.completion_tokens,
        )
        return {"polarity": "正向", "tags": []}

    @property
    def call_count(self) -> int:
        return len(self.texts)


class RecordingExecutor:
    """替代 ``execute_ota_review`` 的可控执行器，记录分批形状。"""

    def __init__(self, *, fail_batches: tuple[int, ...] = ()) -> None:
        self.requests: list[OtaReviewBatchRequest] = []
        self.tenants: list[str] = []
        self.fail_batches = set(fail_batches)

    def __call__(
        self, request: OtaReviewBatchRequest, *, tenant_id: str, **kwargs: Any
    ) -> OtaReviewBatchResponse:
        del kwargs
        self.requests.append(request)
        self.tenants.append(tenant_id)
        if len(self.requests) - 1 in self.fail_batches:
            raise OtaReviewError(502, "MODEL_UPSTREAM_ERROR", "模拟上游 5xx")
        return OtaReviewBatchResponse(
            ok=True,
            catalog_version="1203",
            model=OtaReviewModelInfo(
                feature_key=FEATURE_KEY, model_id="deepseek", model="stub-model"
            ),
            results=[
                ReviewResult(
                    id=item.id, text=item.text, polarity=POLARITY_POSITIVE, reason="ok"
                )
                for item in request.reviews
            ],
        )


def _profile() -> FeatureModelProfile:
    return FeatureModelProfile(
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        model="stub-model",
        base_url="http://stub.local/v1",
        api_key="k-1",
        temperature=0.0,
        disable_thinking=True,
        description="",
        api_protocol="openai_chat_completions",
        max_output_tokens=4096,
        api_key_source="env:STUB_KEY",
    )


def _make_rows(count: int, *, start: int = 1) -> list[dict[str, Any]]:
    return [
        {
            "row_index": index,
            "content": f"第{index}条：味道不错，服务也很热情",
            "analysis_status": "pending",
            "analysis_json": {},
        }
        for index in range(start, start + count)
    ]


def _seed_job(
    engine: Any,
    *,
    rows: list[dict[str, Any]],
    tenant_id: str = TENANT,
    status: str = "queued",
) -> str:
    with Session(engine) as db:
        job = OtaReviewImportJob(
            tenant_id=tenant_id,
            filename="seed.xlsx",
            status=status,
            total_rows=len(rows),
            metadata_json={"catalog_version": None, "max_batch": 200},
        )
        db.add(job)
        db.flush()
        for spec in rows:
            text = str(spec.get("content") or "")
            parse_failed_json = spec.get("analysis_json") or {}
            db.add(
                OtaReviewImportRow(
                    job_id=job.id,
                    row_index=int(spec["row_index"]),
                    tenant_id=tenant_id,
                    excel_row=int(spec["row_index"]) + 1,
                    source_fields_json={"评价": text},
                    content=text,
                    analysis_status=str(spec.get("analysis_status") or "pending"),
                    analysis_json=parse_failed_json,
                )
            )
        db.commit()
        return str(job.id)


def _read_job(engine: Any, job_id: str) -> OtaReviewImportJob:
    with Session(engine) as db:
        job = db.get(OtaReviewImportJob, job_id)
        assert job is not None
        db.expunge(job)
        return job


def _read_rows(engine: Any, job_id: str) -> list[OtaReviewImportRow]:
    with Session(engine) as db:
        rows = list(
            db.exec(
                select(OtaReviewImportRow)
                .where(OtaReviewImportRow.job_id == job_id)
                .order_by(OtaReviewImportRow.row_index.asc())
            ).all()
        )
        for row in rows:
            db.expunge(row)
        return rows


@pytest.fixture(autouse=True)
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    TagCatalog.reset()
    reset_shared_cache()
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    settings = FakeSettings()

    # worker 与服务层的注入点：任何一条漏了都会落到 _session_factory 的 pytest 护栏。
    monkeypatch.setattr(import_jobs, "get_settings", lambda: settings)
    monkeypatch.setattr(import_jobs, "_session_factory", lambda: Session(engine))
    monkeypatch.setattr(import_jobs, "_usage_session_factory", lambda: engine)
    monkeypatch.setattr(service_module, "get_settings", lambda: settings)
    monkeypatch.setattr(service_module, "resolve_feature_profile", lambda *a, **k: _profile())
    monkeypatch.setattr(service_module, "resolve_feature_model", lambda *a, **k: object())
    monkeypatch.setattr(service_module, "feature_model_warnings", lambda *a, **k: [])
    monkeypatch.setattr(service_module, "_build_client", lambda _cfg: StubClient())
    # 旁路记账只能写进内存库。
    monkeypatch.setattr("app.api.app_usage.engine", engine)
    monkeypatch.setattr("app.llm.feature_usage.engine", engine)

    try:
        yield Harness(engine=engine, settings=settings)
    finally:
        engine.dispose()
        TagCatalog.reset()
        reset_shared_cache()


# ---------------------------------------------------------------- ① 分批
def test_450_rows_are_analyzed_in_three_ordered_batches(harness: Harness) -> None:
    job_id = _seed_job(harness.engine, rows=_make_rows(450))
    executor = RecordingExecutor()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "execute_ota_review", executor)
        import_jobs.run_import_job(job_id)

    assert len(executor.requests) == 3
    assert [len(request.reviews) for request in executor.requests] == [200, 200, 50]
    ids = [item.id for request in executor.requests for item in request.reviews]
    assert ids == [f"{job_id}:{index}" for index in range(1, 451)]
    assert executor.tenants == [TENANT] * 3

    rows = _read_rows(harness.engine, job_id)
    assert len(rows) == 450
    assert all(row.analysis_status == "succeeded" for row in rows)
    assert all(row.analysis_json["tagger_version"] == TAGGER_VERSION for row in rows)
    assert all(row.analysis_json["catalog_version"] == "1203" for row in rows)

    job = _read_job(harness.engine, job_id)
    assert (job.status, job.stage) == ("succeeded", "done")
    assert (job.total_rows, job.succeeded_rows, job.failed_rows) == (450, 450, 0)
    assert job.progress == 1.0
    # §7：catalog_version 建单时为 None，由 worker 回填真实值
    assert job.metadata_json["catalog_version"] == "1203"
    assert job.started_at is not None and job.finished_at is not None


# ---------------------------------------------------------------- ② 批级隔离
def test_failed_batch_does_not_affect_other_batches(harness: Harness) -> None:
    job_id = _seed_job(harness.engine, rows=_make_rows(450))
    # 第 1 批（下标 0）整批 5xx，后两批照常出结论
    executor = RecordingExecutor(fail_batches=(0,))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "execute_ota_review", executor)
        import_jobs.run_import_job(job_id)

    assert len(executor.requests) == 3
    job = _read_job(harness.engine, job_id)
    assert job.status == "failed"
    assert job.stage == "failed"
    assert (job.succeeded_rows, job.failed_rows) == (250, 200)
    assert job.progress == 1.0
    assert "MODEL_UPSTREAM_ERROR" in (job.error or "")

    rows = _read_rows(harness.engine, job_id)
    assert all(row.analysis_status == "failed" for row in rows[:200])
    assert all(row.analysis_status == "succeeded" for row in rows[200:])
    assert "模拟上游 5xx" in (rows[0].analysis_json.get("error") or "")
    assert rows[0].analysis_json["tags"] == []


def test_single_row_failure_only_breaks_that_row(harness: Harness) -> None:
    harness.settings.ota_review_max_batch = 200
    bad_text = "第2条：味道不错，服务也很热情"
    job_id = _seed_job(harness.engine, rows=_make_rows(3))
    client = StubClient(fail_texts={bad_text})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "_build_client", lambda _cfg: client)
        import_jobs.run_import_job(job_id)

    rows = _read_rows(harness.engine, job_id)
    assert [row.analysis_status for row in rows] == ["succeeded", "failed", "succeeded"]
    assert rows[1].analysis_json["error"]
    job = _read_job(harness.engine, job_id)
    assert (job.succeeded_rows, job.failed_rows) == (2, 1)
    assert job.status == "failed"


def test_parse_failed_rows_are_skipped_and_counted(harness: Harness) -> None:
    specs = _make_rows(3)
    specs[1]["analysis_status"] = "failed"
    specs[1]["analysis_json"] = {"error": "正文为空，已跳过", "parse_failed": True}
    specs[1]["content"] = ""
    job_id = _seed_job(harness.engine, rows=specs)
    executor = RecordingExecutor()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "execute_ota_review", executor)
        import_jobs.run_import_job(job_id)

    assert len(executor.requests) == 1
    assert [item.id for item in executor.requests[0].reviews] == [
        f"{job_id}:1",
        f"{job_id}:3",
    ]
    rows = _read_rows(harness.engine, job_id)
    assert [row.analysis_status for row in rows] == ["succeeded", "failed", "succeeded"]
    assert rows[1].analysis_json["parse_failed"] is True
    assert _read_job(harness.engine, job_id).progress == 1.0


# ---------------------------------------------------------------- ③ 崩溃恢复
def test_rerun_only_recomputes_incomplete_rows(harness: Harness) -> None:
    job_id = _seed_job(harness.engine, rows=_make_rows(6), status="running")
    frozen = {"tagger_version": "old-version", "reason": "已成功，不许改动"}
    with Session(harness.engine) as db:
        for index in (1, 2):
            row = db.get(OtaReviewImportRow, (job_id, index))
            assert row is not None
            row.analysis_status = "succeeded"
            row.analysis_json = frozen
            db.add(row)
        db.commit()

    executor = RecordingExecutor()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "execute_ota_review", executor)
        import_jobs.run_import_job(job_id)

    assert len(executor.requests) == 1
    assert [item.id for item in executor.requests[0].reviews] == [
        f"{job_id}:{index}" for index in range(3, 7)
    ]
    rows = _read_rows(harness.engine, job_id)
    assert rows[0].analysis_json == frozen
    assert rows[1].analysis_json == frozen
    assert all(row.analysis_status == "succeeded" for row in rows)
    job = _read_job(harness.engine, job_id)
    assert job.succeeded_rows == 6 and job.failed_rows == 0
    assert job.status == "succeeded"


def test_missing_job_is_safe_noop(harness: Harness) -> None:
    import_jobs.run_import_job("ojob_definitely_missing")


def test_worker_top_level_exception_marks_job_failed(harness: Harness) -> None:
    job_id = _seed_job(harness.engine, rows=_make_rows(1))

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("worker exploded")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "execute_ota_review", boom)
        with pytest.raises(RuntimeError, match="worker exploded"):
            import_jobs.run_import_job(job_id)

    job = _read_job(harness.engine, job_id)
    assert job.status == "failed" and job.stage == "failed"
    assert "worker exploded" in (job.error or "")


# ---------------------------------------------------------------- ④ 双通道
def test_schedule_prefers_rq(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_enqueue(queue: str, func: str, *args: Any, **kwargs: Any) -> str:
        calls.append(((queue, func, *args), kwargs))
        return "rq-job-1"

    def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("rq 可用时不应触碰进程内队列")

    monkeypatch.setattr(rq_dispatch, "enqueue_job", fake_enqueue)
    monkeypatch.setattr("app.async_jobs.enqueue_async_job", never)

    assert import_jobs.schedule_import_job("ojob_1", tenant_id=TENANT, filename="a.xlsx") is True
    settings = get_settings()
    assert calls == [
        (
            (
                settings.ota_review_import_queue,
                import_jobs.JOB_FUNC_PATH,
                "ojob_1",
            ),
            {"timeout_seconds": settings.ota_review_import_job_timeout_seconds},
        )
    ]


def test_schedule_falls_back_to_inprocess_queue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rq_dispatch, "enqueue_job", lambda *a, **k: None)
    captured: dict[str, Any] = {}

    def fake_async(name: str, func: Any, *args: Any, **kwargs: Any) -> Any:
        captured.update(name=name, func=func, args=args, metadata=kwargs.get("metadata"))
        return object()

    monkeypatch.setattr("app.async_jobs.enqueue_async_job", fake_async)

    assert import_jobs.schedule_import_job("ojob_2", tenant_id=TENANT, filename="b.xlsx") is True
    assert captured["name"] == import_jobs.JOB_NAME
    assert captured["args"] == ("ojob_2",)
    assert captured["func"] is import_jobs.run_import_job
    assert captured["metadata"] == {"tenant_id": TENANT, "filename": "b.xlsx"}


def test_poll_backend_uses_inprocess_queue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``scheduler_backend='poll'`` → 真实 enqueue_job 直接返回 None → 走兜底。"""

    harness.settings.scheduler_backend = "poll"
    monkeypatch.setattr(rq_dispatch, "get_settings", lambda: harness.settings)
    fallback_jobs: list[str] = []
    monkeypatch.setattr(
        "app.async_jobs.enqueue_async_job",
        lambda name, func, *args, **kwargs: fallback_jobs.append(args[0]) or object(),
    )

    assert import_jobs.schedule_import_job("ojob_3") is True
    assert fallback_jobs == ["ojob_3"]


def test_redis_unavailable_uses_inprocess_queue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """测试环境 REDIS_HOST="" → 真实 rq_dispatch.enqueue_job 返回 None。"""

    rq_dispatch.reset_caches()
    fallback_jobs: list[str] = []
    monkeypatch.setattr(
        "app.async_jobs.enqueue_async_job",
        lambda name, func, *args, **kwargs: fallback_jobs.append(args[0]) or object(),
    )
    try:
        assert import_jobs.schedule_import_job("ojob_4") is True
    finally:
        rq_dispatch.reset_caches()
    assert fallback_jobs == ["ojob_4"]


def test_both_channels_down_marks_job_failed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _seed_job(harness.engine, rows=_make_rows(1))

    monkeypatch.setattr(rq_dispatch, "enqueue_job", lambda *a, **k: None)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("queue closed")

    monkeypatch.setattr("app.async_jobs.enqueue_async_job", boom)

    assert import_jobs.schedule_import_job(job_id) is False
    job = _read_job(harness.engine, job_id)
    assert job.status == "failed" and job.stage == "failed"
    assert "调度失败" in (job.error or "")
    assert job.finished_at is not None


def test_rq_worker_consumes_import_queue() -> None:
    names = rq_dispatch.consume_queue_names()
    assert get_settings().ota_review_import_queue in names
    assert len(names) == len(set(names))


def test_job_func_path_is_resolvable_by_rq_dispatch() -> None:
    resolved = rq_dispatch._resolve_job_func(import_jobs.JOB_FUNC_PATH)
    assert resolved == (import_jobs.JOB_FUNC_PATH, import_jobs.run_import_job)


# ---------------------------------------------------------------- ⑤ 单一入口
def test_rq_is_only_imported_in_rq_dispatch() -> None:
    """业务代码不得 import rq（§8.8）。

    ``rq_worker.py`` 是**既有的 worker 进程入口**（基础设施，T15 明确不改它），
    它必须 import rq 才能构造 ``Worker``；本守卫只拦业务模块里新冒出来的 rq
    依赖。T15 新增的 ``import_jobs.py`` / 改造的 ``import_service.py`` 都必须干净。
    """

    app_root = Path(import_jobs.__file__).resolve().parents[1]
    dispatch_path = Path(rq_dispatch.__file__).resolve()
    # 既有基础设施例外：worker 进程入口天然要 import rq，不在 T15 改动范围。
    infrastructure = {dispatch_path, app_root / "scheduled_tasks" / "rq_worker.py"}
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
        if path.resolve() in infrastructure:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                alias.name == "rq" or alias.name.startswith("rq.")
                for alias in node.names
            ):
                offenders.append(str(path))
            elif isinstance(node, ast.ImportFrom) and (
                node.module == "rq" or (node.module or "").startswith("rq.")
            ):
                offenders.append(str(path))
    assert offenders == [], f"rq 只能在 rq_dispatch.py 里 import：{offenders}"


# ---------------------------------------------------------------- ⑥ 用量路径
def test_usage_is_recorded_per_batch_via_existing_path(harness: Harness) -> None:
    """真实 execute_ota_review 路径：3 批 → 每批写一次 feature_llm_usage。

    批量送评（ARCH-batch-prompt）打开后，一次 execute_ota_review 内的 2 条
    只发 1 次批量调用（整额 100/20 记一次）；第 3 批只剩 1 条，走单条分支。
    """
    bump_feature_usage(
        tenant_id="prod_baseline",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        model="stub-model",
        delta=FeatureUsageDelta(calls=1, prompt_tokens=7),
        session_factory=harness.engine,
    )
    baseline_before = read_feature_usage(
        tenant_id="prod_baseline",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=harness.engine,
    )
    assert baseline_before is not None

    harness.settings.ota_review_max_batch = 2
    client = StubClient(prompt_tokens=100, completion_tokens=20)
    job_id = _seed_job(harness.engine, rows=_make_rows(5))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service_module, "_build_client", lambda _cfg: client)
        import_jobs.run_import_job(job_id)

    # 3 个 rq 分批（2+2+1）→ 前两批各 1 次批量调用 + 最后 1 条单条调用 = 3 次
    assert client.call_count == 3
    row = read_feature_usage(
        tenant_id=TENANT,
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=harness.engine,
    )
    assert row is not None
    assert row["calls"] == 3
    assert row["prompt_tokens"] == 300
    assert row["completion_tokens"] == 60

    # 任务级用量同步累加到 job.metadata_json（列表页的「耗时 / token」来源）
    job = _read_job(harness.engine, job_id)
    assert job.metadata_json["prompt_tokens"] == 300
    assert job.metadata_json["completion_tokens"] == 60
    assert job.metadata_json["total_tokens"] == 360
    assert job.metadata_json["elapsed_ms"] >= 0

    # 生产基线行一个字都没被测试改动（我们只写注入的内存 engine）
    baseline_after = read_feature_usage(
        tenant_id="prod_baseline",
        feature_key=FEATURE_KEY,
        model_id="deepseek",
        session_factory=harness.engine,
    )
    assert baseline_after == baseline_before
    with Session(harness.engine) as db:
        total = int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one())
    assert total == 2


def test_usage_session_factory_is_callable_once_per_batch(harness: Harness) -> None:
    """计数写到哪由 `_usage_session_factory` 唯一决定，绝不隐式用全局 engine。"""

    harness.settings.ota_review_max_batch = 200
    calls: list[int] = []
    original = import_jobs._usage_session_factory

    def counting_factory() -> Any:
        calls.append(1)
        return original()

    import_jobs._usage_session_factory = counting_factory  # type: ignore[assignment]
    job_id = _seed_job(harness.engine, rows=_make_rows(3))
    executor = RecordingExecutor()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(service_module, "execute_ota_review", executor)
            import_jobs.run_import_job(job_id)
    finally:
        import_jobs._usage_session_factory = original  # type: ignore[assignment]
    assert len(calls) == 1


def test_job_usage_accumulates_across_batches(harness: Harness) -> None:
    """`apply_batch_results` 按批累加 token / 耗时（重试也继续累加，反映真实花费）。"""

    job_id = _seed_job(harness.engine, rows=_make_rows(2))

    with Session(harness.engine) as db:
        job = db.get(OtaReviewImportJob, job_id)
        assert job is not None
        rows = list(
            db.exec(
                select(OtaReviewImportRow)
                .where(OtaReviewImportRow.job_id == job_id)
                .order_by(OtaReviewImportRow.row_index)
            ).all()
        )

        def response(prompt: int, completion: int, elapsed: float) -> OtaReviewBatchResponse:
            return OtaReviewBatchResponse(
                ok=True,
                catalog_version="1203",
                model=OtaReviewModelInfo(
                    feature_key=FEATURE_KEY, model_id="deepseek", model="stub-model"
                ),
                results=[
                    ReviewResult(
                        id=f"{job_id}:{row.row_index}",
                        text=row.content,
                        polarity=POLARITY_POSITIVE,
                        reason="ok",
                    )
                    for row in rows
                ],
                usage=OtaReviewUsageSummary(
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    elapsed_ms=elapsed,
                ),
            )

        import_jobs.apply_batch_results(db, job, rows, response(10, 4, 12.5))
        import_jobs.apply_batch_results(db, job, rows, response(7, 3, 7.5))
        db.commit()
        db.refresh(job)

        assert job.metadata_json["prompt_tokens"] == 17
        assert job.metadata_json["completion_tokens"] == 7
        assert job.metadata_json["total_tokens"] == 24
        assert job.metadata_json["elapsed_ms"] == 20.0
