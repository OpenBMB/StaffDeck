"""T8：开放 API（`/api/v1/ota-review` 与 `/api/v1/ota-review/catalog`）。

与企业端共用 `execute_ota_review`，所以这里守的是「换一种认证不出岔子」：

1. **没 key → 401**（登录 token 也不行）；
2. **员工级密钥（`AGENT_RUNTIME_SCOPES`）→ 403 `INSUFFICIENT_SCOPE`**，且必须在
   打到模型之前就被拒（否则白烧一次 token 才算「没权限」）；
3. **账号级全量密钥默认带 `ota-review:run`**（`USER_FULL_ACCESS_SCOPES`），
   但**不**进 `AGENT_RUNTIME_SCOPES`；
4. 错误统一 `application/problem+json`，字段齐 `type/title/status/code/detail/request_id`；
5. 响应与企业端**同构**（同一份 `OtaReviewBatchResponse`）；
6. `catalog` 公开只读、无需 scope，但**仍需 API key**（不是匿名端点）。

## 一处容易搞错的细节

`require_scopes` 报 403 时会带 `WWW-Authenticate: Bearer scope="..."`。
这不是装饰：外部 SDK 靠它区分「key 有效但权限不够」和「key 无效」，
少这个头会让人反复换 key 而不是去改 scope。
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.db import get_session
from app.db.models import Tenant, User
from app.ota_review import FEATURE_KEY
from app.ota_review import service as service_module
from app.ota_review.catalog import TagCatalog
from app.ota_review.model_profile import OtaReviewError
from app.ota_review.schemas import OtaReviewBatchResponse, OtaReviewModelInfo
from app.public_api.app import create_public_api_app
from app.public_api.credential_profiles import (
    AGENT_RUNTIME_SCOPES,
    USER_FULL_ACCESS_SCOPES,
)
from app.security.auth import create_access_token

RUN_PATH = "/ota-review"
CATALOG_PATH = "/ota-review/catalog"


@pytest.fixture(autouse=True)
def _reset_catalog() -> Iterator[None]:
    TagCatalog.reset()
    yield
    TagCatalog.reset()


@pytest.fixture(autouse=True)
def _isolate_global_engines() -> Iterator[None]:
    """把计数与用量表的默认 engine 指向一次性库（有两条用例走真实执行体）。"""

    workdir = Path(tempfile.mkdtemp(prefix="ota_pub_isolate_"))
    isolated = create_engine(
        f"sqlite:///{workdir / 'isolated.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    SQLModel.metadata.create_all(isolated)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.api.app_usage.engine", isolated)
        patch.setattr("app.llm.feature_usage.engine", isolated)
        try:
            yield
        finally:
            isolated.dispose()
            shutil.rmtree(workdir, ignore_errors=True)


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """不用 `tmp_path`：沙箱运行时里它依赖的父目录已存在，会抛 `FileExistsError`。"""
    path = Path(tempfile.mkdtemp(prefix="ota_pub_"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Tenant(id="tenant_ota", name="OTA Tenant"))
        db.add(
            User(
                id="user_ota_admin",
                tenant_id="tenant_ota",
                username="ota_admin",
                role="admin",
                password_hash="x",
            )
        )
        db.commit()

    api = create_public_api_app()

    def session_override() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    api.dependency_overrides[get_session] = session_override
    # 审计中间件用全局 engine 写日志表；指向本用例的临时库，避免污染真实库
    monkeypatch.setattr("app.public_api.app.engine", engine)
    return TestClient(api)


@pytest.fixture()
def admin_token() -> str:
    return create_access_token(
        User(
            id="user_ota_admin",
            tenant_id="tenant_ota",
            username="ota_admin",
            role="admin",
            password_hash="x",
        )
    )


def _api_key(client: TestClient, admin_token: str, scopes: list[str]) -> str:
    created = client.post(
        "/api-clients",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "ota-review", "scopes": ["*"]},
    )
    assert created.status_code == 201, created.text
    credential = client.post(
        f"/api-clients/{created.json()['id']}/credentials",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "ota caller", "scopes": scopes},
    )
    assert credential.status_code == 201, credential.text
    return credential.json()["api_key"]


def _ok_response() -> OtaReviewBatchResponse:
    return OtaReviewBatchResponse(
        ok=True,
        catalog_version="1203",
        model=OtaReviewModelInfo(
            feature_key=FEATURE_KEY, model_id="deepseek", model="deepseek-v4.1-flash-1017"
        ),
        results=[],
        warnings=[],
    )


# ---------------------------------------------------------------- scope 归属


def test_scope_is_granted_by_account_keys_only() -> None:
    assert "ota-review:run" in USER_FULL_ACCESS_SCOPES
    assert "ota-review:run" not in AGENT_RUNTIME_SCOPES


def test_scope_does_not_leak_into_agent_full_access() -> None:
    """`AGENT_FULL_ACCESS_SCOPES` 是从 `AGENT_RUNTIME_SCOPES` 展开的，也不该带它。"""

    from app.public_api.credential_profiles import AGENT_FULL_ACCESS_SCOPES

    assert "ota-review:run" not in AGENT_FULL_ACCESS_SCOPES


# ---------------------------------------------------------------- 鉴权


def test_run_without_key_is_401(client: TestClient) -> None:
    response = client.post(RUN_PATH, json={"reviews": [{"text": "还不错"}]})

    assert response.status_code == 401, response.text
    assert response.headers["content-type"].startswith("application/problem+json")


def test_run_rejects_login_token(client: TestClient, admin_token: str) -> None:
    """登录 token 不是 API key：开放 API 只认 `sd_live_*`。"""

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == 401, response.text
    assert response.json()["code"] == "API_KEY_REQUIRED"


def test_run_requires_the_scope_before_reaching_the_service(
    client: TestClient, admin_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没 scope 必须**在调用执行体之前**被拒（否则白烧一次模型调用）。"""

    key = _api_key(client, admin_token, ["agents:read"])
    called: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        called.append((args, kwargs))
        return _ok_response()

    monkeypatch.setattr("app.public_api.ota_review.execute_ota_review", spy)

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {key}"},
        json={"reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == 403, response.text
    body = response.json()
    assert body["code"] == "INSUFFICIENT_SCOPE"
    assert "ota-review:run" in body["detail"]
    assert called == []


def test_scope_error_carries_www_authenticate_header(
    client: TestClient, admin_token: str
) -> None:
    key = _api_key(client, admin_token, ["agents:read"])

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {key}"},
        json={"reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == 403
    assert 'scope="ota-review:run"' in response.headers.get("WWW-Authenticate", "")


# ---------------------------------------------------------------- 成功路径


def test_run_uses_principal_tenant_and_returns_same_shape(
    client: TestClient, admin_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """租户来自密钥（principal），响应结构与企业端**完全同构**。"""

    key = _api_key(client, admin_token, ["ota-review:run"])
    seen: dict[str, Any] = {}

    def fake_execute(request: Any, *, tenant_id: str | None = None, **kwargs: Any) -> Any:
        seen["tenant_id"] = tenant_id
        seen["request"] = request
        return _ok_response()

    monkeypatch.setattr("app.public_api.ota_review.execute_ota_review", fake_execute)

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "reviews": [{"id": "a", "text": "还不错", "channel": "携程", "store_id": "S-1"}],
            "max_tags": 3,
        },
    )

    assert response.status_code == 200, response.text
    assert seen["tenant_id"] == "tenant_ota"
    assert seen["request"].max_tags == 3
    assert seen["request"].reviews[0].channel == "携程"

    body = response.json()
    # 与企业端同一份 OtaReviewBatchResponse：字段名逐字一致
    assert set(body) == {"ok", "catalog_version", "model", "results", "usage", "warnings"}
    assert set(body["model"]) == {"feature_key", "model_id", "model"}
    assert set(body["usage"]) == {
        "total",
        "succeeded",
        "failed",
        "elapsed_ms",
        "prompt_tokens",
        "completion_tokens",
    }


def test_run_rejects_model_config_id(client: TestClient, admin_token: str) -> None:
    """模型由平台按功能配置；外部传 `model_config_id` 必须被拒（extra=forbid）。"""

    key = _api_key(client, admin_token, ["ota-review:run"])

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {key}"},
        json={"model_config_id": "m-1", "reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == 422, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------- 错误映射


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "INVALID_REQUEST"),
        (409, "CATALOG_NOT_READY"),
        (503, "FEATURE_MODEL_NOT_CONFIGURED"),
        (502, "MODEL_UPSTREAM_ERROR"),
        (504, "MODEL_TIMEOUT"),
    ],
)
def test_service_errors_become_problem_json(
    client: TestClient,
    admin_token: str,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: str,
) -> None:
    key = _api_key(client, admin_token, ["ota-review:run"])

    def boom(_request: Any, **_kwargs: Any) -> Any:
        raise OtaReviewError(status, code, "服务层的原始文案")

    monkeypatch.setattr("app.public_api.ota_review.execute_ota_review", boom)

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {key}"},
        json={"reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")

    body = response.json()
    assert body["status"] == status
    assert body["code"] == code
    assert body["detail"] == "服务层的原始文案"
    assert body["type"] == f"urn:staffdeck:error:{code.lower()}"
    assert body["title"] == code
    assert body["request_id"]  # 排障要能对上日志


def test_run_real_service_missing_catalog_is_409(
    client: TestClient,
    admin_token: str,
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """走真实执行体：验「服务层的 409 + code 能穿到 problem+json」。"""

    key = _api_key(client, admin_token, ["ota-review:run"])
    monkeypatch.setattr(
        service_module,
        "get_settings",
        lambda: type(
            "S",
            (),
            {
                "ota_review_catalog_path": str(workdir / "nope.json"),
                "ota_review_max_batch": 200,
                "ota_review_max_chars": 1500,
                "ota_review_max_labels": 6,
                "ota_review_concurrency": 6,
                "public_base_url": "",
            },
        )(),
    )

    response = client.post(
        RUN_PATH,
        headers={"Authorization": f"Bearer {key}"},
        json={"reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "CATALOG_NOT_READY"
    assert "标签库文件不存在" in body["detail"]


# ---------------------------------------------------------------- catalog


def test_catalog_is_public_but_still_needs_a_key(
    client: TestClient, admin_token: str
) -> None:
    """「公开只读」= 不需要额外 scope，不是「匿名可访问」。"""

    anonymous = client.get(CATALOG_PATH)
    assert anonymous.status_code == 401

    key = _api_key(client, admin_token, ["agents:read"])  # 没有 ota-review:run
    response = client.get(CATALOG_PATH, headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["catalog_version"] == "1203"
    assert body["stats"]["details"] == 54
    assert len(body["dimensions"]) == 7


def test_catalog_missing_is_problem_json_409(
    client: TestClient, admin_token: str, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _api_key(client, admin_token, ["ota-review:run"])
    monkeypatch.setattr(
        service_module,
        "get_settings",
        lambda: type(
            "S",
            (),
            {
                "ota_review_catalog_path": str(workdir / "nope.json"),
                "ota_review_max_batch": 200,
                "ota_review_max_chars": 1500,
                "ota_review_max_labels": 6,
                "ota_review_concurrency": 6,
                "public_base_url": "",
            },
        )(),
    )

    response = client.get(CATALOG_PATH, headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 409, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "CATALOG_NOT_READY"


# ---------------------------------------------------------------- 发布面


def test_both_paths_are_published_in_openapi(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()

    assert "post" in schema["paths"]["/ota-review"]
    assert "get" in schema["paths"]["/ota-review/catalog"]


def test_agent_apps_constants_match_public_paths() -> None:
    """`api-access` 里给外部的路径必须与这里真实挂载的一致（否则示例抄不通）。"""

    from app.api.agent_apps import (
        OTA_REVIEW_OPEN_API_DOCS_PATH,
        OTA_REVIEW_OPEN_API_ENDPOINT_PATH,
        OTA_REVIEW_OPEN_API_SCOPE,
    )

    assert OTA_REVIEW_OPEN_API_ENDPOINT_PATH == f"/api/v1{RUN_PATH}"
    assert OTA_REVIEW_OPEN_API_SCOPE == "ota-review:run"
    assert OTA_REVIEW_OPEN_API_DOCS_PATH == "/api/v1/docs"