"""T14 验收①②：两份样本的 golden 解析、超长图片 URL 原样保留、预览截断。

只用仓库内的 fixture 与内存 SQLite；不读桌面路径、不连生产 PG。
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from sqlmodel import Session, SQLModel, create_engine, func, select
from sqlmodel.pool import StaticPool

from app.db.models import FeatureLLMUsage
from app.ota_review.excel_reader import (
    PREVIEW_VALUE_CHARS,
    build_preview,
    read_workbook,
)
from app.ota_review.import_schemas import OtaReviewImportColumnMap
from app.ota_review.model_profile import OtaReviewError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MEITUAN_FIXTURE = FIXTURES / "meituan_sample.xlsx"
DOUYIN_FIXTURE = FIXTURES / "douyin_sample.xlsx"


def _raw_image_cell(path: Path) -> str:
    """直接从 xlsx 读原始单元格，避免测试自己拼一份「期望值」。"""

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = workbook.worksheets[0]
        headers = [cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))]
        index = headers.index("图片内容")
        value = next(ws.iter_rows(min_row=2, max_row=2, values_only=True))[index]
        return str(value)
    finally:
        workbook.close()


# ---------------------------------------------------------------- ① 全量解析


def test_meituan_fixture_all_rows_and_columns() -> None:
    parsed = read_workbook(MEITUAN_FIXTURE.read_bytes())

    assert parsed.profile_id == "meituan-dianping-v1"
    assert parsed.profile["name"] == "美团-大众点评"
    assert parsed.sheet_name == "表1"
    assert len(parsed.headers) == 13
    assert len(parsed.rows) == 4
    assert parsed.skipped == []
    assert all(len(row.source_fields) == 13 for row in parsed.rows)
    assert [row.excel_row for row in parsed.rows] == [2, 3, 4, 5]
    assert [row.row_index for row in parsed.rows] == [1, 2, 3, 4]
    assert [row.rating_normalized for row in parsed.rows] == [5.0, 3.5, 5.0, 4.0]
    assert parsed.rows[0].source_fields["评分"] == "5.0"
    assert "环境好" in parsed.rows[0].content
    assert parsed.column_map["content"] == "评价"


def test_douyin_fixture_all_rows_and_columns() -> None:
    parsed = read_workbook(DOUYIN_FIXTURE.read_bytes())

    assert parsed.profile_id == "douyin-v1"
    assert parsed.profile["name"] == "抖音点评"
    assert parsed.sheet_name == "门店评价-1"
    assert len(parsed.headers) == 20
    assert len(parsed.rows) == 4
    assert all(len(row.source_fields) == 20 for row in parsed.rows)
    assert [row.rating_normalized for row in parsed.rows] == [5.0, 4.0, 5.0, 3.0]
    assert parsed.rows[0].source_fields["推荐等级"] == "5星"
    assert parsed.column_map["content"] == "文本内容"


# ---------------------------------------------------------------- ② URL 原样 / 预览截断


def test_multi_url_cell_kept_verbatim_and_truncated_in_preview() -> None:
    parsed = read_workbook(DOUYIN_FIXTURE.read_bytes())
    raw = _raw_image_cell(DOUYIN_FIXTURE)

    assert "\n" in raw and len(raw) > PREVIEW_VALUE_CHARS
    # 落库值逐字符相等（含换行与 query string 里的 %3D / %2F）
    assert parsed.rows[0].source_fields["图片内容"] == raw

    preview = build_preview(parsed)
    assert len(preview) == 5 or len(preview) == len(parsed.rows)
    shown = preview[0]["source_fields"]["图片内容"]
    assert shown == raw[:PREVIEW_VALUE_CHARS] + "…"
    assert len(shown) < len(raw)
    # 预览的对象本身不能改坏原值
    assert parsed.rows[0].source_fields["图片内容"] == raw


def test_preview_accepts_custom_row_count() -> None:
    parsed = read_workbook(MEITUAN_FIXTURE.read_bytes())
    preview = build_preview(parsed, n=2)
    assert len(preview) == 2
    assert preview[0]["row_index"] == 1 and preview[1]["row_index"] == 2
    assert set(preview[0]) == {"row_index", "excel_row", "content", "rating_normalized", "source_fields"}


# ---------------------------------------------------------------- 表头 / 归一化


def test_header_row_found_below_preamble_rows() -> None:
    workbook = Workbook()
    ws = workbook.active
    ws.append(["某平台导出报告"])  # 单行标题：非空占比 100% 但没有正文表头
    ws.append([None, None, None])
    ws.append(["评价ID", "评分", "评价", "门店"])
    ws.append(["1", "4.5", "味道不错", "A店"])
    ws.append(["2", "5.0", "服务很好", "B店"])
    buffer = BytesIO()
    workbook.save(buffer)

    parsed = read_workbook(buffer.getvalue())
    assert parsed.profile_id == "meituan-dianping-v1"
    assert [row.excel_row for row in parsed.rows] == [4, 5]
    assert len(parsed.rows[0].source_fields) == 4


def test_manual_override_skips_profile_matching() -> None:
    workbook = Workbook()
    ws = workbook.active
    ws.append(["测评正文", "星级"])
    ws.append(["口感不错", "4星"])
    buffer = BytesIO()
    workbook.save(buffer)

    override = OtaReviewImportColumnMap(content="测评正文", rating="星级", score_parser="star_cn_1_5")
    parsed = read_workbook(buffer.getvalue(), override=override)

    assert parsed.profile_id == "manual"
    assert parsed.rows[0].content == "口感不错"
    assert parsed.rows[0].rating_normalized == 4.0
    assert set(parsed.rows[0].source_fields) == {"测评正文", "星级"}


def test_date_cell_becomes_iso_string() -> None:
    from datetime import datetime

    workbook = Workbook()
    ws = workbook.active
    ws.append(["评价ID", "评分", "评价", "门店", "评价时间"])
    ws.append(["1", "5.0", "很好", "A店", datetime(2026, 11, 30, 20, 32, 6)])
    buffer = BytesIO()
    workbook.save(buffer)

    parsed = read_workbook(buffer.getvalue())
    assert parsed.rows[0].source_fields["评价时间"] == "2026-11-30 20:32:06"


def test_empty_content_row_is_recorded_as_parse_failed() -> None:
    workbook = Workbook()
    ws = workbook.active
    ws.append(["评价ID", "评分", "评价", "门店"])
    ws.append(["1", "5.0", "", "A店"])  # 有数据但正文为空
    ws.append([None, None, None, None])  # 整行空白
    buffer = BytesIO()
    workbook.save(buffer)

    parsed = read_workbook(buffer.getvalue())
    assert len(parsed.rows) == 1
    assert parsed.rows[0].parse_failed is True
    assert parsed.skipped == [{"excel_row": 3, "reason": "整行空白"}]


# ---------------------------------------------------------------- 错误码


def test_corrupt_file_returns_file_invalid() -> None:
    with pytest.raises(OtaReviewError) as caught:
        read_workbook(b"not-an-xlsx")
    assert caught.value.code == "IMPORT_FILE_INVALID"
    assert caught.value.status_code == 400


def test_workbook_without_header_returns_empty_sheet() -> None:
    workbook = Workbook()
    ws = workbook.active
    ws.append([None, None])
    ws.append(["随便", "内容"])
    buffer = BytesIO()
    workbook.save(buffer)

    with pytest.raises(OtaReviewError) as caught:
        read_workbook(buffer.getvalue())
    assert caught.value.code == "IMPORT_EMPTY_SHEET"


# ---------------------------------------------------------------- 测试护栏


def test_reader_never_touches_database() -> None:
    source = Path(__import__("app.ota_review.excel_reader", fromlist=["__file__"]).__file__).read_text(
        encoding="utf-8"
    )
    assert "app.db.engine" not in source
    assert "from app.db.database import" not in source

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        before = int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one())
        assert before == 0

    read_workbook(MEITUAN_FIXTURE.read_bytes())
    read_workbook(DOUYIN_FIXTURE.read_bytes())

    with Session(engine) as db:
        assert int(db.exec(select(func.count()).select_from(FeatureLLMUsage)).one()) == before
