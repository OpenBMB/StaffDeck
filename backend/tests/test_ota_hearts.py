"""T16 验收：HEARTS 配置、嵌套 payload、幂等键与逐行同步占位。

全部使用内存 SQLite + 注入 Session / `get_session` 依赖覆盖；配置文件写在
`tmp_path`，不创建也不读取仓库里的真实 `integrations.json`。任何试图回落
`app.db.engine` 的路径都会在这里失败。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from types import SimpleNamespace

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, func, select
from sqlmodel.pool import StaticPool

from app.api import agent_apps
from app.db import get_session
from app.db.models import (
    FeatureLLMUsage,
    OtaReviewImportJob,
    OtaReviewImportRow,
    Tenant,
    User,
)
from app.ota_review import hearts, hearts_config, model_profile, service, tagger
from app.ota_review.import_schemas import (
    HEARTS_NOT_CONFIGURED_MESSAGE,
    HEARTS_SUCCESS_MESSAGE,
)
from app.ota_review.schemas import ReviewResult, ReviewTag
from app.security.auth import create_access_token

BASE = "/api/enterprise/agent-apps"
SYNC_PATH = f"{BASE}/ota-review:sync"
INLINE_PATH = f"{BASE}/ota-review:sync-inline"
TENANT_A = "tenant_a"
SECRET_KEY_VALUE = "super-secret-hearts-token-do-not-log"

TAGS = [
    {
        "dimension_code": "D1",
        "dimension": "菜品",
        "category_code": "D1-C1",
        "category": "口味",
        "detail_code": "T001",
        "detail": "味道很好",
        "polarity": "正向",
    },
    {
        "dimension_code": "D2",
        "dimension": "服务",
        "category_code": "D2-C1",
        "category": "态度",
        "detail_code": "T007",
        "detail": "服务热情",
        "polarity": "正向",
    },
]
ANALYSIS_JSON = {
    "polarity": "正向",
    "tags": TAGS,
    "reason": "整体满意",
    "truncated": False,
    "low_confidence": False,
    "error": None,
    "tagger_version": "llm-v4-polarity-decoupled",
    "catalog_version": "1203",
    "model_id": "deepseek",
    "model": "deepseek-v4.1-flash-1017",
    "warnings": [],
}


@dataclass
class Harness:
    client: TestClient
    engine: Any
    config_path: Path


def _token(user_id: str, tenant_id: str) -> str:
    return create_access_token(
        User(
            id=user_id,
            tenant_id=tenant_id,
            username=user_id,
            role="member",
            password_hash="x",
        )
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Harness]:
    api = FastAPI()
    api.include_router(agent_apps.router)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Tenant(id=TENANT_A, name="A"))
        db.add(User(id="user_a", tenant_id=TENANT_A, username="user_a", role="member", password_hash="x"))
        db.commit()

    def session_override() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    api.dependency_overrides[get_session] = session_override
    monkeypatch.setattr("app.api.app_usage.engine", engine)
    monkeypatch.setattr("app.llm.feature_usage.engine", engine)

    config_path = tmp_path / "integrations.json"
    monkeypatch.setattr(
        hearts_config,
        "get_settings",
        lambda: SimpleNamespace(ota_review_integrations_path=str(config_path)),
    )
    hearts_config.reset_cache()
    try:
        yield Harness(client=TestClient(api), engine=engine, config_path=config_path)
    finally:
        hearts_config.reset_cache()
        engine.dispose()


def _write_config(
    path: Path,
    *,
    enabled: bool = True,
    base_url: str = "https://hearts.example.com",
    endpoint: str = "/api/reviews/sync",
    api_key: str = "${HEARTS_TEST_TOKEN}",
    allow_url_override: bool = False,
) -> None:
    path.write_text(
        json.dumps(
            {
                "hearts": {
                    "enabled": enabled,
                    "base_url": base_url,
                    "endpoint": endpoint,
                    "api_key": api_key,
                    "timeout_seconds": 10,
                    "allow_url_override": allow_url_override,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _seed_job(
    engine: Any,
    *,
    rows: list[dict[str, Any]] | None = None,
    status: str = "succeeded",
    tenant_id: str = TENANT_A,
) -> str:
    with Session(engine) as db:
        job = OtaReviewImportJob(
            tenant_id=tenant_id, user_id="user_a", filename="seed.xlsx", status=status,
            total_rows=len(rows or []),
        )
        db.add(job)
        db.flush()
        for spec in rows or []:
            db.add(
                OtaReviewImportRow(
                    job_id=job.id,
                    row_index=spec["row_index"],
                    tenant_id=tenant_id,
                    excel_row=spec["row_index"] + 1,
                    source_fields_json=spec.get("source_fields_json", {"评价": "5星", "评分": "5星"}),
                    content=spec.get("content", "味道很好，服务也到位"),
                    rating_normalized=spec.get("rating_normalized", 5.0),
                    analysis_status=spec.get("analysis_status", "succeeded"),
                    analysis_json=spec.get("analysis_json", ANALYSIS_JSON),
                    sync_status=spec.get("sync_status", "none"),
                    idempotency_key=spec.get("idempotency_key"),
                )
            )
        db.commit()
        return str(job.id)


def _rows(engine: Any, job_id: str) -> list[OtaReviewImportRow]:
    with Session(engine) as db:
        return list(
            db.exec(
                select(OtaReviewImportRow)
                .where(OtaReviewImportRow.job_id == job_id)
                .order_by(OtaReviewImportRow.row_index)
            ).all()
        )


def _sync(
    harness: Harness,
    job_id: str,
    *,
    token: str | None = None,
    url: str | None = None,
    row_indices: list[int] | None = None,
) -> Any:
    body: dict[str, Any] = {"job_id": job_id}
    if url is not None:
        body["url"] = url
    if row_indices is not None:
        body["row_indices"] = row_indices
    return harness.client.post(
        SYNC_PATH,
        headers=_auth(token or _token("user_a", TENANT_A)),
        json=body,
    )


def _inline_results(count: int = 2, *, start: int = 1) -> list[ReviewResult]:
    """构造粘贴路径的 v1 `ReviewResult`（标签为完整对象数组）。"""

    return [
        ReviewResult(
            id=f"r{index}",
            text=f"评价原文{index}",
            polarity="正向",
            tags=[ReviewTag(**tag) for tag in TAGS],
            reason="整体满意",
        )
        for index in range(start, start + count)
    ]


def _inline_payload(
    results: list[ReviewResult],
    *,
    analysis_meta: dict[str, Any] | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    """前端实际发出的 JSON body：`ReviewResult` 先转普通 dict。"""

    body: dict[str, Any] = {"results": [result.model_dump(mode="json") for result in results]}
    if analysis_meta is not None:
        body["analysis_meta"] = analysis_meta
    if url is not None:
        body["url"] = url
    return body


def _inline_post(
    harness: Harness,
    results: list[ReviewResult],
    *,
    token: str | None = None,
    analysis_meta: dict[str, Any] | None = None,
    url: str | None = None,
    raw_body: dict[str, Any] | None = None,
) -> Any:
    return harness.client.post(
        INLINE_PATH,
        headers=_auth(token or _token("user_a", TENANT_A)),
        json=raw_body if raw_body is not None else _inline_payload(results, analysis_meta=analysis_meta, url=url),
    )


def _forbid_model_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    """三处模型入口全部装 spy；一旦被调用立即断言失败。"""

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("内联同步禁止重跑模型（会重复烧 token）")

    guards = {
        "execute_ota_review": MagicMock(side_effect=forbidden),
        "tag_many": MagicMock(side_effect=forbidden),
        "resolve_feature_model": MagicMock(side_effect=forbidden),
    }
    monkeypatch.setattr(service, "execute_ota_review", guards["execute_ota_review"])
    monkeypatch.setattr(agent_apps, "execute_ota_review", guards["execute_ota_review"])
    monkeypatch.setattr(tagger.Tagger, "tag_many", guards["tag_many"])
    monkeypatch.setattr(model_profile, "resolve_feature_model", guards["resolve_feature_model"])
    return guards


# ---------------------------------------------------------------- ① payload 结构


def test_payload_has_exactly_four_top_level_keys_and_full_tag_objects() -> None:
    job = OtaReviewImportJob(id="ojob_payload", tenant_id=TENANT_A, filename="x")
    row = OtaReviewImportRow(
        job_id=job.id,
        row_index=1,
        tenant_id=TENANT_A,
        excel_row=2,
        source_fields_json={
            "评价": "5星",
            "评价时间": "2026-12-01 10:00:00",
            "评分": "5星",
            "图片内容": "https://img/1\nhttps://img/2",
        },
        content="味道很好，服务也到位",
        rating_normalized=5.0,
        analysis_status="succeeded",
        analysis_json=ANALYSIS_JSON,
    )

    payload = hearts.build_payload(job, row)

    assert set(payload) == {"job_id", "content", "source_fields", "analysis"}
    assert payload["job_id"] == job.id
    assert payload["content"] == row.content
    # 重名原表列原样保留，语义字段没有扁平覆盖。
    assert payload["source_fields"]["评价"] == "5星"
    assert payload["source_fields"]["评价时间"] == "2026-12-01 10:00:00"
    assert payload["source_fields"]["图片内容"] == "https://img/1\nhttps://img/2"
    assert payload["analysis"]["tags"] == TAGS
    assert all(set(tag) >= {"dimension", "category", "detail", "polarity", "detail_code"} for tag in payload["analysis"]["tags"])
    assert payload["analysis"]["tagger_version"] == "llm-v4-polarity-decoupled"
    assert payload["analysis"]["catalog_version"] == "1203"
    assert payload["analysis"]["model_id"] == "deepseek"
    assert payload["analysis"]["model"] == "deepseek-v4.1-flash-1017"
    # build_payload 不修改原始行数据。
    assert "__score_normalized__" not in row.source_fields_json


def test_payload_accepts_empty_source_fields_for_inline_path() -> None:
    job = OtaReviewImportJob(id="ojob_inline", tenant_id=TENANT_A, filename="inline")
    row = OtaReviewImportRow(
        job_id=job.id, row_index=1, tenant_id=TENANT_A, excel_row=1,
        source_fields_json={}, content="原文", rating_normalized=None,
        analysis_status="succeeded", analysis_json={"polarity": "中性", "tags": []},
    )
    payload = hearts.build_payload(job, row)
    assert payload["source_fields"] == {}
    assert payload["analysis"]["tags"] == []
    assert payload["analysis"]["tagger_version"] is None


# ---------------------------------------------------------------- ② 评分原值 + 归一值


def test_score_raw_value_and_normalized_value_coexist() -> None:
    job = OtaReviewImportJob(id="ojob_score", tenant_id=TENANT_A, filename="x")
    row = OtaReviewImportRow(
        job_id=job.id, row_index=1, tenant_id=TENANT_A, excel_row=2,
        source_fields_json={"评分": "5星", "评价": "很好"}, content="很好",
        rating_normalized=5.0, analysis_status="succeeded", analysis_json=ANALYSIS_JSON,
    )
    source = hearts.build_payload(job, row)["source_fields"]
    assert source["评分"] == "5星"
    assert source["__score_normalized__"] == 5.0


# ---------------------------------------------------------------- ③ 未配置兜底


def test_missing_config_returns_503_with_exact_message(harness: Harness) -> None:
    assert not harness.config_path.exists()
    job_id = _seed_job(harness.engine, rows=[{"row_index": 1}])

    response = _sync(harness, job_id)

    assert response.status_code == 503, response.text
    assert response.headers["X-Error-Code"] == "HEARTS_NOT_CONFIGURED"
    assert response.json() == {"detail": HEARTS_NOT_CONFIGURED_MESSAGE}
    assert HEARTS_NOT_CONFIGURED_MESSAGE == "HEARTS 系统地址尚未配置，请联系管理员"


def test_plaintext_api_key_is_rejected_as_not_configured(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path, api_key=SECRET_KEY_VALUE)
    assert hearts_config.get_hearts_config() is None


def test_config_hot_reload_on_mtime_change(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path, base_url="https://hearts-a.example.com")
    first = hearts_config.get_hearts_config()
    assert first is not None and first.base_url == "https://hearts-a.example.com"
    assert first.api_key and first.api_key != "${HEARTS_TEST_TOKEN}"

    _write_config(harness.config_path, base_url="https://hearts-b.example.com")
    stat_result = harness.config_path.stat()
    os.utime(
        harness.config_path,
        ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000_000),
    )
    second = hearts_config.get_hearts_config()
    assert second is not None and second.base_url == "https://hearts-b.example.com"


# ---------------------------------------------------------------- ④ url override 防 SSRF


def test_url_override_disabled_by_default(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path, allow_url_override=False)
    job_id = _seed_job(harness.engine, rows=[{"row_index": 1}])

    blocked = _sync(harness, job_id, url="http://169.254.169.254/latest/meta-data")
    assert blocked.status_code == 400, blocked.text
    assert blocked.headers["X-Error-Code"] == "HEARTS_URL_OVERRIDE_DISABLED"

    allowed_config = hearts_config.get_hearts_config()
    assert allowed_config is not None
    assert allowed_config.resolve_url(None).startswith("https://hearts.example.com/")


def test_url_override_enabled_when_explicitly_configured(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path, allow_url_override=True)
    job_id = _seed_job(harness.engine, rows=[{"row_index": 1}])

    response = _sync(harness, job_id, url="https://heart-staging.example.com/sync/")
    assert response.status_code == 200, response.text
    assert response.json()["synced"] == 1


# ---------------------------------------------------------------- ⑤ 同步范围 / 跳过 / 补同步


def test_sync_scope_skip_synced_and_row_indices_resync(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    job_id = _seed_job(
        harness.engine,
        rows=[
            {"row_index": 1, "analysis_status": "succeeded"},
            {"row_index": 2, "analysis_status": "succeeded", "sync_status": "synced", "idempotency_key": "old-key"},
            {"row_index": 3, "analysis_status": "failed"},
            {"row_index": 4, "analysis_status": "pending"},
            {"row_index": 5, "analysis_status": "succeeded", "sync_status": "failed"},
        ],
    )

    first = _sync(harness, job_id)
    assert first.status_code == 200, first.text
    body = first.json()
    assert (body["total"], body["synced"], body["failed"], body["skipped"]) == (5, 2, 0, 3)
    assert [row["row_index"] for row in body["rows"]] == [1, 5]

    rows = _rows(harness.engine, job_id)
    assert [row.sync_status for row in rows] == ["synced", "synced", "none", "none", "synced"]
    assert rows[1].idempotency_key == "old-key"  # 已 synced 行未被触碰
    assert rows[2].analysis_status == "failed" and rows[2].sync_status == "none"  # 分析失败行不推送

    second = _sync(harness, job_id, row_indices=[1, 2, 3])
    assert second.status_code == 200, second.text
    body = second.json()
    assert (body["total"], body["synced"], body["failed"], body["skipped"]) == (3, 2, 0, 1)
    assert [row["row_index"] for row in body["rows"]] == [1, 2]

    rows = _rows(harness.engine, job_id)
    assert rows[1].idempotency_key != "old-key"  # 指定行号可补同步

    with Session(harness.engine) as db:
        job = db.get(OtaReviewImportJob, job_id)
        assert job is not None
        assert job.synced_rows == 3
        assert job.sync_status == "partial"


def test_no_syncable_rows_returns_400(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    job_id = _seed_job(harness.engine, rows=[{"row_index": 1, "analysis_status": "failed"}])

    response = _sync(harness, job_id)
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_SYNC_NO_RESULT"


def test_job_not_found_and_analysis_not_finished(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)

    missing = _sync(harness, "ojob_missing")
    assert missing.status_code == 404, missing.text
    assert missing.headers["X-Error-Code"] == "IMPORT_JOB_NOT_FOUND"

    running = _seed_job(harness.engine, rows=[{"row_index": 1}], status="running")
    unfinished = _sync(harness, running)
    assert unfinished.status_code == 409, unfinished.text
    assert unfinished.headers["X-Error-Code"] == "IMPORT_ANALYSIS_NOT_FINISHED"


# ---------------------------------------------------------------- ⑥ 幂等键


def test_idempotency_key_is_deterministic_and_persisted(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    job_id = _seed_job(harness.engine, rows=[{"row_index": 1}])

    with Session(harness.engine) as db:
        job = db.get(OtaReviewImportJob, job_id)
        row = db.get(OtaReviewImportRow, (job_id, 1))
        assert job is not None and row is not None
        payload = hearts.build_payload(job, row)

    expected = hearts.build_idempotency_key(payload, 1)
    assert expected == f"{job_id}:1:{expected.rsplit(':', 1)[-1]}"
    assert hearts.build_idempotency_key(payload, 1) == expected
    assert hearts.build_idempotency_key({**payload, "idempotency_key": "x"}, 1) == expected

    changed = {**payload, "content": "改过的原文"}
    assert hearts.build_idempotency_key(changed, 1) != expected

    first = _sync(harness, job_id)
    assert first.status_code == 200, first.text
    assert first.json()["rows"][0]["idempotency_key"] == expected

    second = _sync(harness, job_id, row_indices=[1])
    assert second.status_code == 200, second.text
    assert second.json()["rows"][0]["idempotency_key"] == expected


# ---------------------------------------------------------------- ⑦ 不泄露 api_key


def test_api_key_never_appears_in_logs_or_responses(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path, api_key="${HEARTS_TEST_TOKEN}")
    job_id = _seed_job(harness.engine, rows=[{"row_index": 1}])

    caplog.set_level(logging.DEBUG)
    response = _sync(harness, job_id)
    assert response.status_code == 200, response.text

    config = hearts_config.get_hearts_config()
    assert config is not None
    assert SECRET_KEY_VALUE not in caplog.text
    assert SECRET_KEY_VALUE not in response.text
    assert SECRET_KEY_VALUE not in repr(config)
    assert SECRET_KEY_VALUE not in repr(hearts.push_payload("https://x", {}, config.api_key, 10))
    assert "api_key" not in response.text


# ---------------------------------------------------------------- 鉴权护栏


def test_sync_requires_login(harness: Harness) -> None:
    response = harness.client.post(SYNC_PATH, json={"job_id": "ojob_any"})
    assert response.status_code == 401


# ---------------------------------------------------------------- T18 内联建单同步


def test_inline_creates_succeeded_job_and_rows_without_model_calls(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """①②：建单/建行口径正确，payload 与 Excel 同源，且模型入口一次都没被碰。"""

    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    guards = _forbid_model_calls(monkeypatch)
    results = _inline_results(2)
    meta = {
        "tagger_version": "v-inline-test",
        "catalog_version": "1203",
        "model_id": "deepseek",
        "model": "deepseek-v4.1-flash-1017",
    }

    with Session(harness.engine) as db:
        usage_before = int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one())

    response = _inline_post(harness, results, analysis_meta=meta)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["total"], body["synced"], body["failed"], body["skipped"]) == (2, 2, 0, 0)

    with Session(harness.engine) as db:
        job = db.get(OtaReviewImportJob, body["job_id"])
        rows = list(
            db.exec(
                select(OtaReviewImportRow)
                .where(OtaReviewImportRow.job_id == body["job_id"])
                .order_by(OtaReviewImportRow.row_index)
            ).all()
        )
        usage_after = int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one())

    assert job is not None
    assert job.source_sha256 == hearts.inline_batch_fingerprint(results)
    assert job.metadata_json["source"] == "inline_paste"
    assert job.metadata_json["profile_id"] is None
    assert job.metadata_json["inline_batch_sha256"] == job.source_sha256
    assert job.metadata_json["row_count"] == 2
    assert job.status == "succeeded" and job.stage == "done" and job.progress == 1.0
    assert job.started_at is not None and job.finished_at is not None

    assert [row.row_index for row in rows] == [1, 2]
    assert [row.excel_row for row in rows] == [1, 2]
    for row, result in zip(rows, results):
        assert row.source_fields_json == {}, "内联行绝不伪造原表格字段"
        assert row.content == result.text
        assert row.rating_normalized is None
        assert row.analysis_status == "succeeded"
        assert row.analysis_json["tags"] == TAGS
        assert row.analysis_json["tagger_version"] == "v-inline-test"
        assert row.analysis_json["catalog_version"] == "1203"
        assert row.analysis_json["model_id"] == "deepseek"

    payload = hearts.build_payload(job, rows[0])
    assert set(payload) == {"job_id", "content", "source_fields", "analysis"}
    assert payload["source_fields"] == {}
    assert payload["content"] == results[0].text
    assert payload["analysis"]["tags"] == TAGS
    assert payload["analysis"]["tagger_version"] == "v-inline-test"

    assert all(guard.call_count == 0 for guard in guards.values()), guards
    assert usage_after == usage_before, "内联同步不能新增 feature_llm_usage 记账行"


def test_inline_missing_meta_defaults_to_tagger_version(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    response = _inline_post(harness, _inline_results(1), analysis_meta={})
    assert response.status_code == 200, response.text

    with Session(harness.engine) as db:
        row = db.get(OtaReviewImportRow, (response.json()["job_id"], 1))
        assert row is not None
    assert row.analysis_json["tagger_version"] == tagger.TAGGER_VERSION
    assert row.analysis_json["catalog_version"] == ""
    assert row.analysis_json["model_id"] == ""
    assert row.analysis_json["model"] == ""


def test_inline_repeated_click_reuses_job_and_skips_sync(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """③：同一批结果连点两次复用同一个 job，第二次 synced=0/skipped=n。"""

    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    results = _inline_results(2)
    push_calls: list[dict[str, Any]] = []
    real_push = hearts.push_payload

    def recording_push(url: str, payload: dict[str, Any], api_key: str | None, timeout: int) -> Any:
        push_calls.append(dict(payload))
        return real_push(url, payload, api_key, timeout)

    monkeypatch.setattr(hearts, "push_payload", recording_push)

    first = _inline_post(harness, results)
    assert first.status_code == 200, first.text
    assert first.json()["synced"] == 2
    assert len(push_calls) == 2
    assert all(set(call) == {"job_id", "content", "source_fields", "analysis", "idempotency_key"} for call in push_calls)
    assert all(call["source_fields"] == {} for call in push_calls)

    second = _inline_post(harness, results)
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["job_id"] == first.json()["job_id"]
    assert (body["total"], body["synced"], body["failed"], body["skipped"]) == (2, 0, 0, 2)
    assert [row["sync_status"] for row in body["rows"]] == ["synced", "synced"]
    assert len(push_calls) == 2, "重复点击不得再次推送"
    # 前端两条路径共用成功文案，skipped 也按成功 toast 展示。
    assert HEARTS_SUCCESS_MESSAGE == "已同步至 HEARTS 系统"

    with Session(harness.engine) as db:
        jobs = list(db.exec(select(OtaReviewImportJob)).all())
        rows = list(db.exec(select(OtaReviewImportRow)).all())
    assert len(jobs) == 1 and len(rows) == 2


def test_inline_filters_failed_results_and_fingerprints_semantic_fields_only(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """②：error/无极性结果被丢弃；③：溯源字段变化不影响指纹复用。"""

    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    valid = _inline_results(1)[0]
    failed = ReviewResult(id="bad", text="模型失败", polarity=None, error="boom")

    first = _inline_post(harness, [valid, failed])
    assert first.status_code == 200, first.text
    job_id = first.json()["job_id"]
    with Session(harness.engine) as db:
        rows = list(db.exec(select(OtaReviewImportRow)).all())
    assert len(rows) == 1 and rows[0].content == valid.text

    second = _inline_post(harness, [valid], analysis_meta={"catalog_version": "另一个版本"})
    assert second.status_code == 200, second.text
    assert second.json()["job_id"] == job_id

    changed = valid.model_copy(update={"reason": "改过的理由"})
    third = _inline_post(harness, [changed])
    assert third.status_code == 200, third.text
    assert third.json()["job_id"] != job_id, "语义字段变化应视为新批次"
    with Session(harness.engine) as db:
        assert len(list(db.exec(select(OtaReviewImportJob)).all())) == 2


def test_inline_never_reuses_excel_job_with_same_fingerprint(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path)
    results = _inline_results(1)
    fingerprint = hearts.inline_batch_fingerprint(results)

    with Session(harness.engine) as db:
        excel_job = OtaReviewImportJob(
            tenant_id=TENANT_A,
            filename="sample.xlsx",
            source_sha256=fingerprint,
            status="succeeded",
            metadata_json={"source": "excel_import"},
        )
        db.add(excel_job)
        db.flush()
        excel_id = str(excel_job.id)
        db.add(
            OtaReviewImportRow(
                job_id=excel_id,
                row_index=1,
                tenant_id=TENANT_A,
                excel_row=2,
                source_fields_json={"评价": "原表字段"},
                content="Excel 行",
                analysis_status="succeeded",
                analysis_json=ANALYSIS_JSON,
            )
        )
        db.commit()

    response = _inline_post(harness, results)
    assert response.status_code == 200, response.text
    assert response.json()["job_id"] != excel_id
    with Session(harness.engine) as db:
        new_job = db.get(OtaReviewImportJob, response.json()["job_id"])
        assert new_job is not None
        assert new_job.metadata_json["source"] == "inline_paste"


def test_inline_error_codes_and_validation(
    harness: Harness,
) -> None:
    """⑤：>200 / 全失败 / 空结果 / 结构不合法四类错误口径。"""

    too_many = _inline_post(harness, _inline_results(201))
    assert too_many.status_code == 400, too_many.text
    assert too_many.headers["X-Error-Code"] == "IMPORT_INLINE_TOO_MANY_RESULTS"

    failed = ReviewResult(id="bad", text="x", polarity=None, error="boom")
    no_result = _inline_post(harness, [failed])
    assert no_result.status_code == 400, no_result.text
    assert no_result.headers["X-Error-Code"] == "IMPORT_SYNC_NO_RESULT"

    empty = _inline_post(harness, [])
    assert empty.status_code == 400, empty.text
    assert empty.headers["X-Error-Code"] == "IMPORT_SYNC_NO_RESULT"

    malformed = _inline_post(
        harness, [],
        raw_body={"results": [{"id": "x", "text": "y", "polarity": "正面"}]},
    )
    assert malformed.status_code == 422, malformed.text
    assert "X-Error-Code" not in malformed.headers

    with Session(harness.engine) as db:
        assert len(list(db.exec(select(OtaReviewImportJob)).all())) == 0, "错误请求不应建单"


def test_inline_not_configured_returns_exact_503_message(harness: Harness) -> None:
    assert not harness.config_path.exists()
    response = _inline_post(harness, _inline_results(1))
    assert response.status_code == 503, response.text
    assert response.headers["X-Error-Code"] == "HEARTS_NOT_CONFIGURED"
    assert response.json() == {"detail": HEARTS_NOT_CONFIGURED_MESSAGE}
    assert HEARTS_NOT_CONFIGURED_MESSAGE == "HEARTS 系统地址尚未配置，请联系管理员"

    with Session(harness.engine) as db:
        assert len(list(db.exec(select(OtaReviewImportJob)).all())) == 0


def test_inline_url_override_disabled(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTS_TEST_TOKEN", SECRET_KEY_VALUE)
    _write_config(harness.config_path, allow_url_override=False)
    response = _inline_post(harness, _inline_results(1), url="https://attacker.example.com/sync")
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "HEARTS_URL_OVERRIDE_DISABLED"


def test_inline_requires_login(harness: Harness) -> None:
    response = harness.client.post(INLINE_PATH, json={"results": []})
    assert response.status_code == 401
