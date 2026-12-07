"""T14 验收③④⑤⑥：企业端导入/列表/详情/重试/profile 端点。

全部用内存 SQLite + `get_session` 依赖覆盖；`pytest` 下任何试图回落
`app.db.engine` 的代码都会失败（见末尾护栏用例），绝不碰远端生产 PG。
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, func, select
from sqlmodel.pool import StaticPool

from app.api import agent_apps
from app.db import get_session
from app.db.models import FeatureLLMUsage, OtaReviewImportJob, OtaReviewImportRow, Tenant, User
from app.ota_review import hearts_config, import_service
from app.ota_review.excel_reader import PREVIEW_VALUE_CHARS
from app.ota_review.import_service import _require_session
from app.security.auth import create_access_token

BASE = "/api/enterprise/agent-apps"
IMPORT_PATH = f"{BASE}/ota-review:import"
INLINE_PATH = f"{BASE}/ota-review:sync-inline"
SYNC_PATH = f"{BASE}/ota-review:sync"
JOBS_PATH = f"{BASE}/ota-review:jobs"
PROFILES_PATH = f"{BASE}/ota-review:import-profiles"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
MEITUAN_BYTES = (FIXTURES / "meituan_sample.xlsx").read_bytes()
DOUYIN_BYTES = (FIXTURES / "douyin_sample.xlsx").read_bytes()
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

TENANT_A = "tenant_a"
TENANT_B = "tenant_b"


@dataclass
class Harness:
    client: TestClient
    engine: Any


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


def _upload(
    client: TestClient,
    token: str,
    data: bytes = MEITUAN_BYTES,
    filename: str = "meituan_sample.xlsx",
    column_map_json: str | None = None,
) -> Any:
    files = {"file": (filename, data, XLSX_MIME)}
    form: dict[str, str] = {}
    if column_map_json is not None:
        form["column_map_json"] = column_map_json
    return client.post(IMPORT_PATH, headers=_auth(token), files=files, data=form)


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    api = FastAPI()
    api.include_router(agent_apps.router)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Tenant(id=TENANT_A, name="A"))
        db.add(Tenant(id=TENANT_B, name="B"))
        db.add(User(id="user_a", tenant_id=TENANT_A, username="user_a", role="member", password_hash="x"))
        db.add(User(id="user_b", tenant_id=TENANT_B, username="user_b", role="member", password_hash="x"))
        db.commit()

    def session_override() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    api.dependency_overrides[get_session] = session_override
    # 万一有用例意外触发旁路记账，也只能写进内存库。
    monkeypatch.setattr("app.api.app_usage.engine", engine)
    monkeypatch.setattr("app.llm.feature_usage.engine", engine)
    try:
        yield Harness(client=TestClient(api), engine=engine)
    finally:
        engine.dispose()


def _seed_job(
    engine: Any,
    *,
    tenant_id: str,
    filename: str = "seed.xlsx",
    status: str = "succeeded",
    rows: list[dict[str, Any]] | None = None,
) -> str:
    """直接建 job/rows，绕过调度（T15 才是 worker 的活）。"""

    with Session(engine) as db:
        job = OtaReviewImportJob(tenant_id=tenant_id, filename=filename, status=status)
        db.add(job)
        db.flush()
        for row in rows or []:
            db.add(
                OtaReviewImportRow(
                    job_id=job.id,
                    row_index=row["row_index"],
                    tenant_id=tenant_id,
                    excel_row=row["row_index"] + 1,
                    source_fields_json=row.get("source_fields_json", {"评价": "x"}),
                    content=row.get("content", "x"),
                    analysis_status=row.get("analysis_status", "succeeded"),
                    analysis_json=row.get("analysis_json", {"reason": "ok"}),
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


# ---------------------------------------------------------------- ⑤ 鉴权 / 上传错误码


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", IMPORT_PATH, {"files": {"file": ("a.xlsx", MEITUAN_BYTES, XLSX_MIME)}}),
        ("get", JOBS_PATH, {}),
        ("get", f"{JOBS_PATH}:ojob_any", {}),
        ("post", f"{JOBS_PATH}:ojob_any:retry", {"json": {"only_failed": True}}),
        ("post", SYNC_PATH, {"json": {"job_id": "ojob_any"}}),
        ("post", INLINE_PATH, {"json": {"results": []}}),
        ("get", PROFILES_PATH, {}),
    ],
)
def test_all_new_endpoints_require_login(
    harness: Harness, method: str, path: str, kwargs: dict[str, Any]
) -> None:
    response = getattr(harness.client, method)(path, **kwargs)
    assert response.status_code == 401, response.text


def test_import_meituan_creates_job_rows_and_preview(harness: Harness) -> None:
    token = _token("user_a", TENANT_A)
    response = _upload(harness.client, token)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["profile"]["id"] == "meituan-dianping-v1"
    assert len(payload["preview"]) == 4
    assert payload["job"]["status"] == "queued"
    assert payload["job"]["total_rows"] == 4
    assert payload["job"]["metadata_json"]["profile_id"] == "meituan-dianping-v1"
    assert payload["job"]["metadata_json"]["headers"]  # 摘要，不含原表全量字段

    job_id = payload["job"]["id"]
    rows = _rows(harness.engine, job_id)
    assert len(rows) == 4
    assert all(len(row.source_fields_json) == 13 for row in rows)
    assert all(row.analysis_status == "pending" for row in rows)


def test_import_douyin_keeps_verbatim_image_urls(harness: Harness) -> None:
    response = _upload(
        harness.client,
        _token("user_a", TENANT_A),
        data=DOUYIN_BYTES,
        filename="douyin_sample.xlsx",
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["profile"]["id"] == "douyin-v1"
    assert len(payload["preview"][0]["source_fields"]["图片内容"]) <= PREVIEW_VALUE_CHARS + 1

    job_id = payload["job"]["id"]
    stored = _rows(harness.engine, job_id)[0].source_fields_json["图片内容"]
    detail = harness.client.get(
        f"{JOBS_PATH}:{job_id}",
        headers=_auth(_token("user_a", TENANT_A)),
        params={"include_source": "true"},
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["rows"][0]["source_fields_json"]["图片内容"] == stored
    assert "\n" in stored and len(stored) > PREVIEW_VALUE_CHARS


def test_non_xlsx_rejected(harness: Harness) -> None:
    response = _upload(
        harness.client, _token("user_a", TENANT_A), data=b"hello", filename="bad.txt"
    )
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_FILE_INVALID"
    assert set(response.json()) == {"detail"}


def test_oversized_file_rejected(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    settings = SimpleNamespace(
        ota_review_import_max_bytes=10,
        ota_review_import_max_rows=5000,
        ota_review_import_max_running_per_tenant=3,
        ota_review_max_batch=200,
    )
    monkeypatch.setattr(import_service, "get_settings", lambda: settings)

    response = _upload(harness.client, _token("user_a", TENANT_A))
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_TOO_LARGE"


def test_fourth_running_job_rejected(harness: Harness) -> None:
    for index in range(3):
        _seed_job(harness.engine, tenant_id=TENANT_A, status="queued", filename=f"q{index}.xlsx")
    response = _upload(harness.client, _token("user_a", TENANT_A))
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_TOO_MANY_RUNNING_JOBS"

    # 其他租户不受影响
    other = _upload(harness.client, _token("user_b", TENANT_B))
    assert other.status_code == 200, other.text


def test_malformed_column_map_is_422(harness: Harness) -> None:
    response = _upload(
        harness.client,
        _token("user_a", TENANT_A),
        column_map_json='{"content": "评价", "extra": 1}',
    )
    assert response.status_code == 422, response.text
    assert "X-Error-Code" not in response.headers


def test_manual_column_map_import(harness: Harness) -> None:
    column_map = json.dumps({"content": "评价", "rating": "评分", "score_parser": "float_0_5"})
    response = _upload(
        harness.client, _token("user_a", TENANT_A), column_map_json=column_map
    )
    assert response.status_code == 200, response.text
    assert response.json()["profile"]["id"] == "manual"
    assert response.json()["job"]["metadata_json"]["column_map"]["rating"] == "评分"


# ---------------------------------------------------------------- ③④ 租户隔离 / 重试


def test_list_and_detail_are_tenant_isolated(harness: Harness) -> None:
    foreign_id = _seed_job(
        harness.engine,
        tenant_id=TENANT_B,
        filename="foreign.xlsx",
        rows=[{"row_index": 1, "content": "别人的数据"}],
    )
    own_id = _seed_job(harness.engine, tenant_id=TENANT_A, filename="mine.xlsx")

    token_a = _token("user_a", TENANT_A)
    listing = harness.client.get(JOBS_PATH, headers=_auth(token_a))
    assert listing.status_code == 200, listing.text
    assert [item["id"] for item in listing.json()["items"]] == [own_id]
    assert listing.json()["total"] == 1

    for method, path, kwargs in [
        ("get", f"{JOBS_PATH}:{foreign_id}", {}),
        ("post", f"{JOBS_PATH}:{foreign_id}:retry", {"json": {"only_failed": True}}),
    ]:
        response = getattr(harness.client, method)(path, headers=_auth(token_a), **kwargs)
        assert response.status_code == 404, response.text
        assert response.headers["X-Error-Code"] == "IMPORT_JOB_NOT_FOUND"
        assert set(response.json()) == {"detail"}

    allowed = harness.client.get(
        f"{JOBS_PATH}:{foreign_id}", headers=_auth(_token("user_b", TENANT_B))
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["job"]["filename"] == "foreign.xlsx"


def test_detail_pagination_filters_and_source_switch(harness: Harness) -> None:
    job_id = _seed_job(
        harness.engine,
        tenant_id=TENANT_A,
        rows=[
            {"row_index": 1, "content": "a", "analysis_status": "succeeded", "sync_status": "none"},
            {"row_index": 2, "content": "b", "analysis_status": "failed", "sync_status": "none"},
            {"row_index": 3, "content": "c", "analysis_status": "succeeded", "sync_status": "synced"},
        ],
    )
    response = harness.client.get(
        f"{JOBS_PATH}:{job_id}",
        headers=_auth(_token("user_a", TENANT_A)),
        params={"analysis_status": "succeeded", "row_offset": 1, "row_limit": 1, "include_source": "false"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 2
    assert [row["row_index"] for row in payload["rows"]] == [3]
    assert payload["rows"][0]["source_fields_json"] is None
    assert payload["row_limit"] == 1


def test_retry_resets_only_failed_rows_and_preserves_success(harness: Harness) -> None:
    success_analysis = {"reason": "ok", "tags": [{"detail": "x"}]}
    job_id = _seed_job(
        harness.engine,
        tenant_id=TENANT_A,
        status="failed",
        rows=[
            {"row_index": 1, "analysis_status": "succeeded", "analysis_json": success_analysis},
            {"row_index": 2, "analysis_status": "failed", "analysis_json": {"error": "boom"}},
        ],
    )
    token = _token("user_a", TENANT_A)
    response = harness.client.post(
        f"{JOBS_PATH}:{job_id}:retry", headers=_auth(token), json={"only_failed": True}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    assert response.json()["metadata_json"]["retry_count"] == 1

    rows = _rows(harness.engine, job_id)
    assert rows[0].analysis_status == "succeeded"
    assert json.dumps(rows[0].analysis_json, sort_keys=True, ensure_ascii=False) == json.dumps(
        success_analysis, sort_keys=True, ensure_ascii=False
    )
    assert rows[1].analysis_status == "pending" and rows[1].analysis_json == {}

    conflict = harness.client.post(
        f"{JOBS_PATH}:{job_id}:retry", headers=_auth(token), json={"only_failed": True}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.headers["X-Error-Code"] == "IMPORT_JOB_RUNNING"


def test_retry_without_retryable_rows_returns_400(harness: Harness) -> None:
    job_id = _seed_job(
        harness.engine,
        tenant_id=TENANT_A,
        rows=[{"row_index": 1, "analysis_status": "succeeded", "analysis_json": {"reason": "ok"}}],
    )
    response = harness.client.post(
        f"{JOBS_PATH}:{job_id}:retry",
        headers=_auth(_token("user_a", TENANT_A)),
        json={"only_failed": True},
    )
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_NO_RETRYABLE_ROWS"


# ---------------------------------------------------------------- ⑥ profile / 路由薄壳


def test_profiles_endpoint(harness: Harness) -> None:
    response = harness.client.get(PROFILES_PATH, headers=_auth(_token("user_a", TENANT_A)))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["normalization"] == "nfkc_strip_ws"
    assert [item["id"] for item in payload["profiles"]] == [
        "meituan-dianping-v1",
        "douyin-v1",
    ]
    assert all(item["required_headers"] for item in payload["profiles"])


def test_new_routes_contain_no_polarity_logic() -> None:
    """AST 级守卫：极性判断只能活在 tagger，路由层连常量都不许出现。"""

    source = Path(agent_apps.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    new_routes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name.startswith("ota_review_import")
    ]
    assert len(new_routes) == 5, [node.name for node in new_routes]
    for node in new_routes:
        segment = ast.get_source_segment(source, node) or ""
        assert "POLARITY_" not in segment
        for word in ("正向", "负向", "中性"):
            assert word not in segment, node.name


def test_service_requires_injected_session_and_never_imports_engine() -> None:
    source = Path(import_service.__file__).read_text(encoding="utf-8")
    assert "app.db.engine" not in source
    assert "from app.db.database import" not in source

    with pytest.raises(RuntimeError, match="injected Session"):
        _require_session(None)


def test_feature_usage_table_untouched(harness: Harness) -> None:
    """跑完新端点后记账表仍为空（生产库基线 1 行，本套测试从不连它）。"""

    _upload(harness.client, _token("user_a", TENANT_A))
    harness.client.get(JOBS_PATH, headers=_auth(_token("user_a", TENANT_A)))
    with Session(harness.engine) as db:
        count = int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one())
    assert count == 0


def test_inline_and_excel_sync_share_response_shape(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """④⑥：两条同步路径响应同构，且内联路径同样不产生模型记账行。"""

    config_path = tmp_path / "integrations.json"
    config_path.write_text(
        json.dumps(
            {
                "hearts": {
                    "enabled": True,
                    "base_url": "https://hearts.example.com",
                    "endpoint": "/api/reviews/sync",
                    "api_key": "",
                    "timeout_seconds": 10,
                    "allow_url_override": False,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        hearts_config,
        "get_settings",
        lambda: SimpleNamespace(ota_review_integrations_path=str(config_path)),
    )
    hearts_config.reset_cache()
    try:
        token = _token("user_a", TENANT_A)
        job_id = _seed_job(
            harness.engine,
            tenant_id=TENANT_A,
            rows=[{"row_index": 1, "analysis_json": {"polarity": "正向", "tags": []}}],
        )
        excel = harness.client.post(
            SYNC_PATH, headers=_auth(token), json={"job_id": job_id}
        )
        inline = harness.client.post(
            INLINE_PATH,
            headers=_auth(token),
            json={
                "results": [
                    {
                        "id": "r1",
                        "text": "原文",
                        "polarity": "正向",
                        "tags": [],
                        "reason": "",
                        "truncated": False,
                        "low_confidence": False,
                    }
                ]
            },
        )
        assert excel.status_code == 200, excel.text
        assert inline.status_code == 200, inline.text
        assert set(excel.json()) == set(inline.json())
        assert set(excel.json()["rows"][0]) == set(inline.json()["rows"][0])
        assert inline.json()["total"] == 1 and inline.json()["synced"] == 1
    finally:
        hearts_config.reset_cache()

    with Session(harness.engine) as db:
        assert int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one()) == 0
