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

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from app.api import agent_apps
from app.db import get_session
from app.db.models import OtaReviewImportJob, OtaReviewImportRow, Tenant, User
from app.ota_review import hearts, hearts_config
from app.ota_review.import_schemas import HEARTS_NOT_CONFIGURED_MESSAGE
from app.security.auth import create_access_token

BASE = "/api/enterprise/agent-apps"
SYNC_PATH = f"{BASE}/ota-review:sync"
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
