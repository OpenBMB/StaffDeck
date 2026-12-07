"""T7：企业端三个接口（`/api/enterprise/agent-apps/ota-review:*`）。

守的验收点（对应 `docs/ota-review/ARCH.md` T7）：

1. **三条路径都需登录态**，未登录 401；
2. `:catalog` 返回 7 维 / 24 分类 / 54 明细 + `catalog_version="1203"`，且带
   `keywords` / `examples`（前端标签树要用）；
3. 标签库缺失时 `:run` → 409 `CATALOG_NOT_READY`；
4. 模型未配置时 `:run` → 503 `FEATURE_MODEL_NOT_CONFIGURED`；
5. **路由层不含任何极性判断**：AST 级扫描 `agent_apps.py` 的 OTA 段，断言不出现
   `POLARITY_*` / `正向` / `负向` / `中性` —— 极性取舍只允许在 `ota_review.tagger`
   的后处理里（否则开放 API 抄一遍就漂移了）。

另外守两件容易忘的事：

* `:api-access` 在**模型未配置时也不能报错**（弹窗得能打开说明缺什么）；
* `:run` 的 `tenant_id` 取自**登录态**而不是请求体（请求体能指定租户 = 用量记到别人账上）。

## 为什么打桩 `execute_ota_review` 而不是打桩模型

本文件测的是「路由层有没有正确搬运」。模型与后处理已在 T4/T6 单测里验过，
在这里重复一遍只会让失败信息变成「模型今天心情不好」。
所以除 `:catalog` / `:api-access`（纯读，直接走真实标签库）外，
`:run` 的用例替换 `agent_apps.execute_ota_review` 为记录入参的假函数。
"""

from __future__ import annotations

import ast
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api import agent_apps
from app.db import get_session
from app.db.models import Tenant, User
from app.ota_review import FEATURE_KEY
from app.ota_review.catalog import TagCatalog
from app.ota_review.model_profile import OtaReviewError
from app.ota_review.schemas import (
    OtaReviewBatchRequest,
    OtaReviewBatchResponse,
    OtaReviewModelInfo,
)
from app.security import agent_app_access
from app.security.agent_app_access import ACCESS_DENIED_DETAIL
from app.security.auth import create_access_token

AGENT_APPS_PATH = Path(__file__).resolve().parent.parent / "app" / "api" / "agent_apps.py"
BASE = "/api/enterprise/agent-apps"
RUN_PATH = f"{BASE}/ota-review:run"
CATALOG_PATH = f"{BASE}/ota-review:catalog"
ACCESS_PATH = f"{BASE}/ota-review:api-access"


# ---------------------------------------------------------------- fixture


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """临时目录。

    不用 `tmp_path`：本仓库的沙箱运行时里它依赖的父目录已存在，会抛
    `FileExistsError`。`mkdtemp` 本身可用，所以自己造。
    """
    path = Path(tempfile.mkdtemp(prefix="ota_api_"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def _reset_catalog() -> Iterator[None]:
    TagCatalog.reset()
    yield
    TagCatalog.reset()


@pytest.fixture(autouse=True)
def _isolate_global_engines() -> Iterator[None]:
    """把计数与用量表的默认 engine 指向一次性库。

    本文件有两条用例走**真实** `execute_ota_review`（验 409/503 穿透），
    它会把 `bump_app_usage` / `bump_feature_usage` 落到模块级 engine。
    不隔离就会静默写进开发者的真实库，而且不会变红。
    """

    workdir = Path(tempfile.mkdtemp(prefix="ota_api_isolate_"))
    isolated = create_engine(
        f"sqlite:///{workdir / 'isolated.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    SQLModel.metadata.create_all(isolated)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.api.app_usage.engine", isolated)
        patch.setattr("app.llm.feature_usage.engine", isolated)
        # 真实执行体也要用临时库（否则它会去解析真实标签库路径以外的环境）
        try:
            yield
        finally:
            isolated.dispose()
            shutil.rmtree(workdir, ignore_errors=True)


@pytest.fixture()
def app() -> FastAPI:
    """只挂 agent_apps 的 router。

    不 import `app.main`：那会连带拉起全部路由、后台任务与真实 DB 引擎，
    一个用例几秒钟，而且失败原因常常跟本文件无关。
    """
    api = FastAPI()
    api.include_router(agent_apps.router)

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
                id="user_ota",
                tenant_id="tenant_ota",
                username="ota_user",
                role="member",
                password_hash="x",
            )
        )
        db.add(
            User(
                id="user_admin",
                tenant_id="tenant_ota",
                username="ota_admin",
                role="admin",
                password_hash="x",
            )
        )
        db.commit()

    def session_override() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    api.dependency_overrides[get_session] = session_override
    return api


@pytest.fixture()
def token() -> str:
    return create_access_token(
        User(
            id="user_ota",
            tenant_id="tenant_ota",
            username="ota_user",
            role="member",
            password_hash="x",
        )
    )


@pytest.fixture()
def admin_token() -> str:
    return create_access_token(
        User(
            id="user_admin",
            tenant_id="tenant_ota",
            username="ota_admin",
            role="admin",
            password_hash="x",
        )
    )


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


# ---------------------------------------------------------------- 鉴权


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", CATALOG_PATH),
        ("get", ACCESS_PATH),
        ("post", RUN_PATH),
    ],
)
def test_all_three_endpoints_require_login(
    client: TestClient, method: str, path: str
) -> None:
    """未登录必须 401，且顺序上要在「读配置 / 调模型」之前。"""

    kwargs: dict[str, Any] = {"json": {"reviews": [{"text": "还不错"}]}} if method == "post" else {}
    response = getattr(client, method)(path, **kwargs)

    assert response.status_code == 401, response.text


def test_run_ignores_tenant_id_in_body(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """请求体能指定租户 = 一个成员就能把用量记到别人账上。所以字段被禁且不读。"""

    seen: dict[str, Any] = {}

    def fake_execute(request: Any, *, tenant_id: str, **_kwargs: Any) -> OtaReviewBatchResponse:
        seen["tenant_id"] = tenant_id
        seen["request"] = request
        return _ok_response()

    monkeypatch.setattr(agent_apps, "execute_ota_review", fake_execute)

    # ① 带上 tenant_id 直接被 Pydantic 拒（extra="forbid"）
    with_tenant = client.post(
        RUN_PATH,
        headers=_auth(token),
        json={"tenant_id": "tenant_evil", "reviews": [{"text": "还不错"}]},
    )
    assert with_tenant.status_code == 422, with_tenant.text

    # ② 不带时用的是登录态里的租户
    response = client.post(
        RUN_PATH, headers=_auth(token), json={"reviews": [{"text": "还不错"}]}
    )
    assert response.status_code == 200, response.text
    assert seen["tenant_id"] == "tenant_ota"


def test_run_body_has_no_model_config_id(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型由平台按功能统一配置；用户传 `model_config_id` 必须被拒。"""

    monkeypatch.setattr(
        agent_apps, "execute_ota_review", lambda request, **kwargs: _ok_response()
    )

    response = client.post(
        RUN_PATH,
        headers=_auth(token),
        json={"model_config_id": "model-1", "reviews": [{"text": "还不错"}]},
    )

    assert response.status_code == 422, response.text


# ---------------------------------------------------------------- :catalog


def test_catalog_returns_full_tree(client: TestClient, token: str) -> None:
    response = client.get(CATALOG_PATH, headers=_auth(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["catalog_version"] == "1203"
    assert body["content_sha1"] == "e0dabd52cbc1e48b8a50d8b8b653f373602a4018"
    assert body["stats"]["dimensions"] == 7
    assert body["stats"]["categories"] == 24
    assert body["stats"]["details"] == 54
    assert len(body["dimensions"]) == 7

    # 前端标签树要 keywords / examples（没有就只能显示明细名，运营没法校对）
    detail = body["dimensions"][0]["categories"][0]["details"][0]
    assert set(detail) >= {"detail_code", "detail", "polarity", "keywords", "examples"}
    assert isinstance(detail["keywords"], list)
    assert isinstance(detail["examples"], list)


def test_catalog_missing_is_409(
    client: TestClient, token: str, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.ota_review import service as service_module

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

    response = client.get(CATALOG_PATH, headers=_auth(token))

    assert response.status_code == 409, response.text
    assert response.headers["X-Error-Code"] == "CATALOG_NOT_READY"
    assert "标签库文件不存在" in response.json()["detail"]


# ---------------------------------------------------------------- :api-access


def test_api_access_returns_endpoint_and_limits(client: TestClient, token: str) -> None:
    response = client.get(ACCESS_PATH, headers=_auth(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["feature_key"] == FEATURE_KEY
    assert body["required_scope"] == "ota-review:run"
    assert body["endpoint_path"] == "/api/v1/ota-review"
    assert body["docs_path"] == "/api/v1/docs"
    assert body["catalog_version"] == "1203"
    assert body["max_batch"] == 200
    assert body["max_chars"] == 1500
    assert body["max_labels"] == 6
    assert body["model_id"] == "deepseek"
    # 密钥绝不能出现在响应里（弹窗会截全屏发给别人）
    assert "api_key" not in body
    assert "k-1" not in response.text


def test_api_access_stays_200_when_model_missing(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型没配时弹窗仍要能打开并说明原因（前端不能白屏）。"""

    from app.ota_review import service as service_module

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OtaReviewError(
            503, "FEATURE_MODEL_NOT_CONFIGURED", "功能 ota-review 的模型未配置完整：model 为空"
        )

    monkeypatch.setattr(service_module, "resolve_feature_profile", boom)

    response = client.get(ACCESS_PATH, headers=_auth(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model_id"] == ""
    assert any("model 为空" in warning for warning in body["warnings"])
    # 标签库信息照常给（两者互不依赖，弹窗要同时展示）
    assert body["catalog_version"] == "1203"


# ---------------------------------------------------------------- :run


def test_run_returns_service_payload_verbatim(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路由层只搬运：服务层给什么形状，响应就是什么形状（不许自己加判断）。"""

    def fake_execute(request: OtaReviewBatchRequest, **_kwargs: Any) -> OtaReviewBatchResponse:
        return OtaReviewBatchResponse.model_validate(
            {
                "ok": True,
                "catalog_version": "1203",
                "model": {
                    "feature_key": FEATURE_KEY,
                    "model_id": "deepseek",
                    "model": "deepseek-v4.1-flash-1017",
                },
                "results": [
                    {
                        "id": "x-1",
                        "text": "上菜太慢了",
                        "channel": "携程",
                        "store_id": "S-1",
                        "polarity": "负向",
                        "truncated": False,
                        "tags": [
                            {
                                "dimension_code": "D5",
                                "dimension": "服务体验",
                                "category_code": "C05-03",
                                "category": "服务效率",
                                "detail_code": "T05-03-02",
                                "detail": "上菜慢",
                                "polarity": "负向",
                            }
                        ],
                        "reason": "等待时间过久",
                        "low_confidence": False,
                        "error": None,
                    }
                ],
                "usage": {
                    "total": 1,
                    "succeeded": 1,
                    "failed": 0,
                    "elapsed_ms": 812.3,
                    "prompt_tokens": 900,
                    "completion_tokens": 40,
                },
                "warnings": ["请求的标签库版本是 1099，服务端当前是 1203；结果按服务端版本给出。"],
            }
        )

    monkeypatch.setattr(agent_apps, "execute_ota_review", fake_execute)

    response = client.post(
        RUN_PATH,
        headers=_auth(token),
        json={"reviews": [{"id": "x-1", "text": "上菜太慢了", "channel": "携程"}]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["results"][0]["polarity"] == "负向"
    assert body["results"][0]["channel"] == "携程"
    assert body["usage"]["prompt_tokens"] == 900
    assert body["warnings"]


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (400, "INVALID_REQUEST", "reviews 不能为空，至少需要一条评价"),
        (409, "CATALOG_NOT_READY", "标签库文件不存在：/nope.json"),
        (503, "FEATURE_MODEL_NOT_CONFIGURED", "功能 ota-review 的模型未配置完整：model 为空"),
        (502, "MODEL_UPSTREAM_ERROR", "模型调用全部失败，请稍后重试"),
        (504, "MODEL_TIMEOUT", "模型调用超时，请稍后重试"),
    ],
)
def test_run_translates_service_error_to_http(
    client: TestClient,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: str,
    message: str,
) -> None:
    """服务层只抛 `OtaReviewError(status, code, message)`，路由层**只搬运**。"""

    def boom(_request: Any, **_kwargs: Any) -> Any:
        raise OtaReviewError(status, code, message)

    monkeypatch.setattr(agent_apps, "execute_ota_review", boom)

    response = client.post(
        RUN_PATH, headers=_auth(token), json={"reviews": [{"text": "还不错"}]}
    )

    assert response.status_code == status, response.text
    assert response.headers["X-Error-Code"] == code
    assert response.json()["detail"] == message


def test_run_missing_catalog_is_409(
    client: TestClient, token: str, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """走真实执行体（不 stub）：这条验的是「服务层的 409 能穿到 HTTP 层」。"""

    from app.ota_review import service as service_module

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
        RUN_PATH, headers=_auth(token), json={"reviews": [{"text": "还不错"}]}
    )

    assert response.status_code == 409, response.text
    assert response.headers["X-Error-Code"] == "CATALOG_NOT_READY"


def test_run_missing_model_config_is_503(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """走真实执行体：标签库能读到，但功能模型没配 → 503（不是每条各报一次错）。"""

    from app.ota_review import service as service_module

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OtaReviewError(
            503, "FEATURE_MODEL_NOT_CONFIGURED", "功能 ota-review 的模型未配置完整：model 为空"
        )

    monkeypatch.setattr(service_module, "resolve_feature_profile", boom)

    response = client.post(
        RUN_PATH, headers=_auth(token), json={"reviews": [{"text": "还不错"}]}
    )

    assert response.status_code == 503, response.text
    assert response.headers["X-Error-Code"] == "FEATURE_MODEL_NOT_CONFIGURED"


def test_run_passes_request_object_to_service(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`max_tags` / `catalog_version` / `channel` / `store_id` 原样交给服务层。"""

    seen: dict[str, Any] = {}

    def fake_execute(request: OtaReviewBatchRequest, **_kwargs: Any) -> OtaReviewBatchResponse:
        seen["request"] = request
        return _ok_response()

    monkeypatch.setattr(agent_apps, "execute_ota_review", fake_execute)

    response = client.post(
        RUN_PATH,
        headers=_auth(token),
        json={
            "reviews": [
                {"id": "a", "text": "还不错", "channel": "携程", "store_id": "S-1"},
                {"text": "也挺好"},
            ],
            "max_tags": 3,
            "catalog_version": "1203",
        },
    )

    assert response.status_code == 200, response.text
    request = seen["request"]
    assert request.max_tags == 3
    assert request.catalog_version == "1203"
    assert request.reviews[0].channel == "携程"
    assert request.reviews[0].store_id == "S-1"
    assert request.reviews[1].id is None  # 服务端补序号，路由层不代劳


# ---------------------------------------------------------------- 静态检查


def _ota_segment_source() -> str:
    """取出 `agent_apps.py` 里 OTA 段的源码（从段注释到文件末尾）。"""

    source = AGENT_APPS_PATH.read_text(encoding="utf-8")
    marker = "# OTA 渠道评价分析（capability: ``ota-review``）"
    index = source.index(marker)
    return source[index:]


def _ota_nodes() -> list[ast.AST]:
    """OTA 段里所有**可执行节点**（函数体、常量赋值）。

    只取模块顶层的三个路由函数与 `_ota_http_error`：注释与 docstring 不算——
    注释里写「这里不许判正向」正是我们想鼓励的，不该被自己这条用例判成违规。
    所以断言扫的是 `ast.Constant` 值 + 标识符，而不是原始文本。
    """

    tree = ast.parse(AGENT_APPS_PATH.read_text(encoding="utf-8"))
    wanted = {
        "_ota_http_error",
        "ota_review_catalog",
        "ota_review_api_access",
        "ota_review_run",
    }
    nodes: list[ast.AST] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            nodes.append(node)
        elif isinstance(node, ast.Assign):
            names = {
                target.id
                for target in node.targets
                if isinstance(target, ast.Name)
            }
            if names & {
                "OTA_REVIEW_OPEN_API_SCOPE",
                "OTA_REVIEW_OPEN_API_ENDPOINT_PATH",
                "OTA_REVIEW_OPEN_API_DOCS_PATH",
                "OTA_REVIEW_APP_KEY",
            }:
                nodes.append(node)
    return nodes


def _code_tokens(nodes: list[ast.AST]) -> list[str]:
    """把 OTA 段的可执行代码摊成字符串列表（docstring 排除在外）。"""

    tokens: list[str] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            # 跳过函数体第一句 docstring
            if (
                isinstance(child, ast.Expr)
                and isinstance(child.value, ast.Constant)
                and isinstance(child.value.value, str)
            ):
                continue
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                tokens.append(child.value)
            elif isinstance(child, ast.Name):
                tokens.append(child.id)
            elif isinstance(child, ast.Attribute):
                tokens.append(child.attr)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                tokens.append(child.name)
            visit(child)

    for node in nodes:
        visit(node)
    return tokens


def test_route_layer_contains_no_polarity_logic() -> None:
    """路由层的**可执行代码**不许出现极性字面量或 `POLARITY_*` 常量。

    这条守的是「一份实现」：极性取舍只在 `ota_review.tagger` 的后处理里。
    路由层一旦自己判极性（哪怕只是 `if result.polarity == "中性": ...`），
    开放 API 就会漏掉同一份逻辑，两边结果开始不一致。

    扫的是 AST 节点而不是原始文本：OTA 段的注释里**故意**写了
    「这里不许判正向」这类话，文本匹配会把它自己判成违规。
    """

    tokens = _code_tokens(_ota_nodes())

    for forbidden in (
        "POLARITY_POSITIVE",
        "POLARITY_NEGATIVE",
        "POLARITY_NEUTRAL",
        "正向",
        "负向",
        "中性",
        "polarity",
    ):
        for token in tokens:
            assert forbidden not in token, f"路由层出现极性判断：{token!r}"


def test_ota_segment_has_no_business_judgement() -> None:
    """OTA 段不许直接碰打标层 / 标签库 / 模型客户端（那是服务层的活）。"""

    tokens = _code_tokens(_ota_nodes())

    for forbidden in (
        "TagCatalog",
        "Tagger",
        "LLMClient",
        "postprocess",
        "prompt_catalog",
        "bump_app_usage",
        "bump_feature_usage",
    ):
        for token in tokens:
            assert forbidden not in token, f"路由层越界调用了 {forbidden}（{token!r}）"


def test_ota_segment_imports_are_used() -> None:
    """静态扫一遍：OTA 段用到的符号都在文件头 import 了（防「改了实现忘了 import」）。"""

    tree = ast.parse(AGENT_APPS_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update((alias.asname or alias.name).split(".")[0] for alias in node.names)

    segment = _ota_segment_source()
    for symbol in (
        "OtaReviewError",
        "OtaReviewApiAccessResponse",
        "OtaReviewBatchRequest",
        "OtaReviewBatchResponse",
        "OtaReviewCatalogResponse",
        "access_response",
        "catalog_response",
        "execute_ota_review",
    ):
        assert symbol in segment, f"OTA 段没用到 {symbol}"
        assert symbol in imported, f"{symbol} 没有 import"


def test_ota_constants_match_single_source() -> None:
    """路径常量单点维护：`:api-access` 与开放 API 的示例共用同一份。"""

    from app.ota_review.service import (
        OTA_REVIEW_OPEN_API_DOCS_PATH,
        OTA_REVIEW_OPEN_API_ENDPOINT_PATH,
        OTA_REVIEW_OPEN_API_SCOPE,
    )

    assert agent_apps.OTA_REVIEW_OPEN_API_SCOPE == OTA_REVIEW_OPEN_API_SCOPE == "ota-review:run"
    assert (
        agent_apps.OTA_REVIEW_OPEN_API_ENDPOINT_PATH
        == OTA_REVIEW_OPEN_API_ENDPOINT_PATH
        == "/api/v1/ota-review"
    )
    assert agent_apps.OTA_REVIEW_OPEN_API_DOCS_PATH == OTA_REVIEW_OPEN_API_DOCS_PATH
    # app key 必须等于 catalog id，否则热门榜反查不到工作台路由
    assert agent_apps.OTA_REVIEW_APP_KEY == FEATURE_KEY

# ---------------------------------------------------------------- 使用权限（agent-catalog.json access）


def _fake_ok_execute(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake_execute(request: Any, *, tenant_id: str, **_kwargs: Any) -> OtaReviewBatchResponse:
        seen["tenant_id"] = tenant_id
        return _ok_response()

    monkeypatch.setattr(agent_apps, "execute_ota_review", fake_execute)
    return seen


def test_run_rejected_for_member_not_in_allowlist(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清单 access 没列这个成员 → 403，文案与前端「无权限，请联系管理员」一致。"""

    monkeypatch.setattr(
        agent_app_access, "load_agent_access_rules", lambda: {"ota-review": []}
    )
    called: dict[str, Any] = {}
    monkeypatch.setattr(
        agent_apps,
        "execute_ota_review",
        lambda *a, **k: called.update(k) or _ok_response(),
    )

    response = client.post(
        RUN_PATH, headers=_auth(token), json={"reviews": [{"text": "还不错"}]}
    )

    assert response.status_code == 403, response.text
    assert response.json() == {"detail": ACCESS_DENIED_DETAIL}
    assert called == {}, "权限校验必须在调模型之前"


def test_jobs_endpoint_rejected_for_member_not_in_allowlist(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        agent_app_access, "load_agent_access_rules", lambda: {"ota-review": ["someone-else"]}
    )
    response = client.get(f"{BASE}/ota-review:jobs", headers=_auth(token))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == ACCESS_DENIED_DETAIL


def test_configured_member_and_admin_can_run(
    client: TestClient,
    token: str,
    admin_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_app_access,
        "load_agent_access_rules",
        lambda: {"ota-review": ["ota_user"]},
    )
    _fake_ok_execute(monkeypatch)

    member = client.post(
        RUN_PATH, headers=_auth(token), json={"reviews": [{"text": "还不错"}]}
    )
    assert member.status_code == 200, member.text

    admin = client.post(
        RUN_PATH, headers=_auth(admin_token), json={"reviews": [{"text": "还不错"}]}
    )
    assert admin.status_code == 200, admin.text


def test_catalog_endpoint_stays_open_for_denied_member(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标签库是只读参考资料，不挂使用权限；被拒成员仍可打开标签树。"""

    monkeypatch.setattr(
        agent_app_access, "load_agent_access_rules", lambda: {"ota-review": []}
    )
    response = client.get(CATALOG_PATH, headers=_auth(token))
    assert response.status_code == 200, response.text
