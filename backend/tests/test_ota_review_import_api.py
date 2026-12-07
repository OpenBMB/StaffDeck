"""T14 验收③④⑤⑥：企业端导入/列表/详情/重试/profile 端点。

全部用内存 SQLite + `get_session` 依赖覆盖；`pytest` 下任何试图回落
`app.db.engine` 的代码都会失败（见末尾护栏用例），绝不碰远端生产 PG。
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from io import BytesIO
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
PREVIEW_PATH = f"{BASE}/ota-review:import:preview"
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
    path: str = IMPORT_PATH,
) -> Any:
    """同一份 multipart 表单同时喂给 `:import` 与 `:import:preview`（参数签名一致）。"""

    files = {"file": (filename, data, XLSX_MIME)}
    form: dict[str, str] = {}
    if column_map_json is not None:
        form["column_map_json"] = column_map_json
    return client.post(path, headers=_auth(token), files=files, data=form)


def _preview(
    client: TestClient,
    token: str,
    data: bytes = MEITUAN_BYTES,
    filename: str = "meituan_sample.xlsx",
    column_map_json: str | None = None,
) -> Any:
    """选文件即预览：走 `:import:preview`，不建任务。"""

    return _upload(
        client,
        token,
        data=data,
        filename=filename,
        column_map_json=column_map_json,
        path=PREVIEW_PATH,
    )


def _workbook_bytes(
    headers: list[str], *, with_data_row: bool = True, blank_rows_before: int = 0
) -> bytes:
    """造一份 .xlsx：可选在前置空白行，再放表头，再可选一行数据。

    `with_data_row=False` 用来构造「表头正常、但没有任何数据行」的文件——它与
    「表头定位不到」共用 `IMPORT_EMPTY_SHEET` 这个码，两者的处置方式完全不同。
    `blank_rows_before` 用来把表头行推到第 5 行之后，验证表头扫描窗的边界。
    """

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    for _ in range(blank_rows_before):
        sheet.append([])
    sheet.append(headers)
    if with_data_row:
        sheet.append([f"v{index}" for index in range(len(headers))])
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _headers_of(data: bytes) -> list[str]:
    """读样本 Excel 的首行表头，避免在测试里硬编码 13 个中文字段名。"""

    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(data), read_only=True)
    try:
        first_row = next(workbook.worksheets[0].iter_rows(min_row=1, max_row=1))
        return ["" if cell.value is None else str(cell.value) for cell in first_row]
    finally:
        workbook.close()


def _job_count(engine: Any) -> int:
    with Session(engine) as db:
        return int(db.exec(select(func.count()).select_from(OtaReviewImportJob)).one() or 0)


def _row_count(engine: Any) -> int:
    with Session(engine) as db:
        return int(db.exec(select(func.count()).select_from(OtaReviewImportRow)).one() or 0)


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
    metadata_json: dict[str, Any] | None = None,
) -> str:
    """直接建 job/rows，绕过调度（T15 才是 worker 的活）。"""

    with Session(engine) as db:
        job = OtaReviewImportJob(
            tenant_id=tenant_id,
            filename=filename,
            status=status,
            metadata_json=metadata_json or {},
        )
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
        ("post", PREVIEW_PATH, {"files": {"file": ("a.xlsx", MEITUAN_BYTES, XLSX_MIME)}}),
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


# ---------------------------------------------------------------- 预览：只解析不建单


def test_preview_returns_stats_without_creating_job(harness: Harness) -> None:
    """选文件只预览：回识别结果 + 行数统计，任务表与行表都不能多出一行。"""

    token = _token("user_a", TENANT_A)
    baseline_total = harness.client.get(JOBS_PATH, headers=_auth(token)).json()["total"]
    baseline_jobs = _job_count(harness.engine)

    response = _preview(harness.client, token)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["profile"]["id"] == "meituan-dianping-v1"
    assert payload["profile"]["name"]
    assert payload["total_rows"] == 4
    assert payload["headers"], "预览必须回识别到的表头"
    assert payload["column_map"]
    assert isinstance(payload["skipped_rows"], int)
    assert isinstance(payload["warnings"], list)
    # 建单响应才有 job；预览绝不带 job，免得前端误以为已经建好任务。
    assert "job" not in payload

    # 既没有新任务，也没有新行（预览不落库）。
    after = harness.client.get(JOBS_PATH, headers=_auth(token)).json()
    assert after["total"] == baseline_total
    assert _job_count(harness.engine) == baseline_jobs
    assert _row_count(harness.engine) == 0

    # 预览与建单对同一个文件给出同一套识别结果（共用 `_parse_or_raise`）。
    created = _upload(harness.client, token).json()
    assert created["job"]["total_rows"] == payload["total_rows"]
    assert created["job"]["metadata_json"]["profile_id"] == payload["profile"]["id"]


def test_preview_unmatched_headers_returns_400(harness: Harness) -> None:
    """能定位到表头行（含正文列「评价」），但缺 `评分`/`门店` → 识别失败 400。"""

    data = _workbook_bytes(["评价", "用户昵称", "城市"])
    response = _preview(harness.client, _token("user_a", TENANT_A), data=data, filename="unknown.xlsx")

    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_PROFILE_NOT_MATCHED"
    assert set(response.json()) == {"detail"}
    assert _job_count(harness.engine) == 0


def test_preview_malformed_column_map_is_422_without_error_code(harness: Harness) -> None:
    """结构不合法走框架口径 422：没有 X-Error-Code（与 create 的既有约定一致）。"""

    response = _preview(
        harness.client,
        _token("user_a", TENANT_A),
        column_map_json='{"content": "评价", "extra": 1}',
    )
    assert response.status_code == 422, response.text
    assert "X-Error-Code" not in response.headers
    assert _job_count(harness.engine) == 0


def test_preview_header_only_file_surfaces_empty_sheet_with_rows_message(
    harness: Harness,
) -> None:
    """表头正常、一行数据都没有 → 也是 `IMPORT_EMPTY_SHEET`，但 detail 是「没有有效数据行」。

    `IMPORT_EMPTY_SHEET` 这一个码在后端其实对应 4 种不同成因（表头定位不到 / 工作簿
    无可解析工作表 / 注册表异常 / 表头正常但零数据行），本用例把第 4 种钉住：前端若把
    这个码统一按「未定位到表头、正文列可能选错」引导，这类用户会拿到**相反**的方向
    （他该查的是文件为什么没有数据，而不是重选正文列）。

    口径决策记录：team-lead 已定「本版不改契约」，即不新增 `IMPORT_HEADER_NOT_FOUND`。
    前端引导语只描述**结果**、不指认单一成因，当前 UI 原文（逐字，改动须先动 team-lead
    的措辞决定）为：「未能定位表头，或表中没有数据行；可手工指定各列后重试」。
    成因区分继续由后端这 4 句不同 `detail` 承担——那 4 句带的是后端已算出的诊断结论，
    前端**不覆写**，分工是「引导语给方向、detail 给事实」。将来若批准拆分语义，划分是
    「成因 2/3 → 新码，成因 4 留在 EMPTY_SHEET」，届时要一并改的断言只有 3 处
    （本文件 2 处 + `test_ota_excel_reader.py::test_workbook_without_header_returns_empty_sheet`），
    其中**本用例断言不变**——它锁的正是「成因 4 不许漂移」。
    """

    data = _workbook_bytes(_headers_of(MEITUAN_BYTES), with_data_row=False)
    response = _preview(harness.client, _token("user_a", TENANT_A), data=data, filename="header_only.xlsx")

    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_EMPTY_SHEET"
    # 与「未在前 5 行找到表头行」不是同一句：表头其实定位到了，只是没有数据行。
    assert "没有有效数据行" in response.json()["detail"]
    assert _job_count(harness.engine) == 0


def test_header_row_beyond_scan_window_is_rescued_by_manual_map(
    harness: Harness,
) -> None:
    """表头在第 7 行：自动识别仍只扫前 5 行，手工映射则扫整表——两侧边界都在本用例里。

    分界线在 `_find_header_row`：`override is None` 时扫描窗是
    `min(MAX_HEADER_SCAN_ROWS=5, max_row)`；`override is not None` 时扫整表。放宽只对
    手工映射生效，因为列名已由用户明确指定、候选取集只有一个归一化表头，**不存在
    「把多级标题/前置说明行误认成表头」的风险**；自动识别必须维持 5 行窗，否则标题行
    照样布满文字、`MIN_HEADER_FILL_RATIO` 挡不住。

    因此本用例有两半，缺一不可：
    * 前半：同一文件**不带映射**仍然 400 `IMPORT_EMPTY_SHEET` + detail 含「未在前 5 行」
      —— 钉死「放宽没有漏到自动识别路径」，这是回归护栏；
    * 后半：带 `column_map_json` 预览 → 200，识别结果与真实数据行数都对 —— 证明手工
      映射确实拿到了自救路径。
    """

    data = _workbook_bytes(_headers_of(MEITUAN_BYTES), blank_rows_before=6)  # 表头在第 7 行
    token = _token("user_a", TENANT_A)

    # 前半：自动识别仍是 5 行窗（放宽绝不能漏到这条路径）。
    auto = _preview(harness.client, token, data=data, filename="preamble.xlsx")
    assert auto.status_code == 400, auto.text
    assert auto.headers["X-Error-Code"] == "IMPORT_EMPTY_SHEET"
    assert "未在前 5 行" in auto.json()["detail"]

    # 后半：手工映射扫整表，表头在第 7 行也能救回来。
    manual = _preview(
        harness.client,
        token,
        data=data,
        filename="preamble.xlsx",
        column_map_json=json.dumps({"content": "评价", "score_parser": "float_0_5"}),
    )
    assert manual.status_code == 200, manual.text
    payload = manual.json()
    assert payload["profile"]["id"] == "manual"
    assert payload["column_map"]["content"] == "评价"
    # 表头在 7 行、数据从第 8 行起共 1 行：证明定位到的是真表头而非别的行。
    assert payload["total_rows"] == 1
    assert payload["headers"] and payload["headers"][0] == "评价ID"

    # 预览仍不建单。
    assert _job_count(harness.engine) == 0


def test_import_rescues_header_beyond_scan_window_with_manual_map(
    harness: Harness,
) -> None:
    """建单路径与预览同构：表头在第 7 行 + 手工映射 → 真能建出任务与行。

    预览成功只证明「能解析」，建单要证明「能落地」：job 与 rows 都得写进库。
    """

    data = _workbook_bytes(_headers_of(MEITUAN_BYTES), blank_rows_before=6)
    column_map_json = json.dumps({"content": "评价", "score_parser": "float_0_5"})
    response = _upload(
        harness.client,
        _token("user_a", TENANT_A),
        data=data,
        filename="preamble.xlsx",
        column_map_json=column_map_json,
    )
    assert response.status_code == 200, response.text
    job = response.json()["job"]
    assert job["total_rows"] == 1
    assert job["status"] == "queued"
    assert job["metadata_json"]["profile_id"] == "manual"
    assert job["metadata_json"]["column_map"]["content"] == "评价"
    # 行确实落库了，不只是计数：excel_row 是第 8 行（表头第 7 行下一行）。
    rows = _rows(harness.engine, job["id"])
    assert len(rows) == 1
    assert rows[0].excel_row == 8


def test_preview_column_map_header_missing_returns_400(harness: Harness) -> None:
    """手工映射里的可选列（`rating`）不存在 → 400 `IMPORT_COLUMN_MAP_INVALID`（带错误码头）。

    前端靠这个 `X-Error-Code` 打开手工映射下拉，所以预览路径也必须发头。
    注意 stimulus：正文列「评价」必须真实存在，表头行才定位得到，`_match_manual`
    才会跑到「表头不存在」这步；若连正文列都不存在，错误会在更早的表头定位阶段
    变成 `IMPORT_EMPTY_SHEET`（见下一个用例，与 `:import` 行为一致）。
    """

    response = _preview(
        harness.client,
        _token("user_a", TENANT_A),
        column_map_json=json.dumps(
            {"content": "评价", "rating": "不存在的列", "score_parser": "float_0_5"}
        ),
    )
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_COLUMN_MAP_INVALID"
    assert "不存在的列" in response.json()["detail"]
    assert _job_count(harness.engine) == 0


def test_preview_missing_content_header_surfaces_empty_sheet(harness: Harness) -> None:
    """正文列本身不存在时，错误停在更早的「表头定位」阶段：`IMPORT_EMPTY_SHEET`。

    这是**既有**行为（`_find_header_row` 的正文候选只来自 `override.content`），
    `:import` 与预览完全一致，本用例只是把口径钉住，避免后续重构悄悄改成
    `IMPORT_COLUMN_MAP_INVALID` 而让前端的手工映射入口判据失效。
    """

    response = _preview(
        harness.client,
        _token("user_a", TENANT_A),
        column_map_json=json.dumps({"content": "不存在的列", "score_parser": "none"}),
    )
    assert response.status_code == 400, response.text
    assert response.headers["X-Error-Code"] == "IMPORT_EMPTY_SHEET"

    created = _upload(
        harness.client,
        _token("user_a", TENANT_A),
        column_map_json=json.dumps({"content": "不存在的列", "score_parser": "none"}),
    )
    assert created.status_code == 400, created.text
    assert created.headers["X-Error-Code"] == response.headers["X-Error-Code"]


def test_preview_and_create_agree_on_manual_column_map(harness: Harness) -> None:
    """同一份 `column_map_json` 先预览后建单，识别结果必须一致；且预览不留痕。"""

    token = _token("user_a", TENANT_A)
    column_map_json = json.dumps(
        {"content": "评价", "rating": "评分", "score_parser": "float_0_5"}
    )

    preview = _preview(harness.client, token, column_map_json=column_map_json)
    assert preview.status_code == 200, preview.text
    preview_payload = preview.json()
    assert preview_payload["profile"]["id"] == "manual"
    # 前端按 `column_map.content` / `.rating` 读表头字符串来展示手工映射。
    assert preview_payload["column_map"]["content"] == "评价"
    assert preview_payload["column_map"]["rating"] == "评分"

    created = _upload(harness.client, token, column_map_json=column_map_json)
    assert created.status_code == 200, created.text
    created_payload = created.json()
    assert created_payload["profile"]["id"] == preview_payload["profile"]["id"]
    assert (
        created_payload["job"]["metadata_json"]["column_map"]
        == preview_payload["column_map"]
    )

    # 「请求级覆盖不落租户配置」：再建一单不带 column_map_json，必须回到自动识别。
    auto = _upload(harness.client, token)
    assert auto.status_code == 200, auto.text
    assert auto.json()["profile"]["id"] == "meituan-dianping-v1"


def test_preview_does_not_consume_running_job_quota(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预览不占并发名额：名额满了 create 被挡，preview 照样能预览。"""

    settings = SimpleNamespace(
        ota_review_import_max_bytes=20 * 1024 * 1024,
        ota_review_import_max_rows=5000,
        ota_review_import_max_running_per_tenant=1,
        ota_review_max_batch=200,
    )
    monkeypatch.setattr(import_service, "get_settings", lambda: settings)
    _seed_job(harness.engine, tenant_id=TENANT_A, status="queued", filename="busy.xlsx")

    token = _token("user_a", TENANT_A)
    blocked = _upload(harness.client, token)
    assert blocked.status_code == 400, blocked.text
    assert blocked.headers["X-Error-Code"] == "IMPORT_TOO_MANY_RUNNING_JOBS"

    preview = _preview(harness.client, token)
    assert preview.status_code == 200, preview.text
    assert preview.json()["total_rows"] == 4
    assert _job_count(harness.engine) == 1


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
    assert len(new_routes) == 6, [node.name for node in new_routes]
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


# ---------------------------------------------------------------- 列表：耗时 / token / 分页


def test_list_pagination_and_token_totals(harness: Harness) -> None:
    """列表每页 10 条；任务视图带耗时与 token；totals 覆盖**全部**任务（不受筛选影响）。"""

    token = _token("user_a", TENANT_A)
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "elapsed_ms": 1234.5,
    }
    for index in range(12):
        _seed_job(
            harness.engine,
            tenant_id=TENANT_A,
            filename=f"job-{index}.xlsx",
            metadata_json=usage,
        )
    # 老任务没有用量字段：计入任务数，token 按 0 计
    _seed_job(harness.engine, tenant_id=TENANT_A, filename="legacy.xlsx")
    # 别的租户不能进本租户的 totals
    _seed_job(
        harness.engine,
        tenant_id=TENANT_B,
        filename="foreign.xlsx",
        metadata_json=usage,
    )

    page1 = harness.client.get(
        JOBS_PATH, headers=_auth(token), params={"limit": 10, "offset": 0}
    )
    assert page1.status_code == 200, page1.text
    payload = page1.json()
    assert len(payload["items"]) == 10
    assert payload["total"] == 13
    assert payload["limit"] == 10 and payload["offset"] == 0
    assert payload["totals"] == {
        "jobs": 13,
        "prompt_tokens": 1200,
        "completion_tokens": 600,
        "total_tokens": 1800,
    }
    # 最新一条是刚插入的 legacy 任务（无用量），其余任务都带 150 token
    assert {item["total_tokens"] for item in payload["items"]} == {0, 150}
    tokened = next(item for item in payload["items"] if item["total_tokens"] == 150)
    assert (
        tokened["prompt_tokens"],
        tokened["completion_tokens"],
        tokened["total_tokens"],
    ) == (100, 50, 150)
    assert tokened["elapsed_ms"] == 1234.5

    page2 = harness.client.get(
        JOBS_PATH, headers=_auth(token), params={"limit": 10, "offset": 10}
    )
    assert page2.status_code == 200, page2.text
    assert len(page2.json()["items"]) == 3

    # 筛选只影响 items/total，totals 仍是全租户累计
    filtered = harness.client.get(
        JOBS_PATH, headers=_auth(token), params={"status": "failed"}
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["items"] == []
    assert filtered.json()["totals"]["total_tokens"] == 1800
