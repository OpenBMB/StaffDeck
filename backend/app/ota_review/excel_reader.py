"""Excel 读取：定位表头行、按原表头抽值、逐行解析评分并生成预览。

## 职责边界

`import_profiles.py` 负责「表头字符串 → profile / 语义列映射」；本模块负责
「字节 → 表头行 → 逐行原值」。**格式判定只看表头字符串**，sheet 名只用于加速
选 sheet；列序号只用于定位某个表头在本次文件里的位置。

## 为什么 `source_fields_json` 必须是原值

`图片内容` 单元格是若干条 URL 用换行拼起来的长串（实测 500+ 字符）。下游
HEARTS payload 与问题排查都要逐字符还原它，所以这里只做「Python 值 → 文本」
的类型归一化（日期转 ISO、None 转空串），**不 strip、不截断、不合并多列**。
截断只发生在 `build_preview()` ——那是给弹窗看的，不是落库数据。

## 不碰数据库

本模块没有 DB import，也没有 session factory 参数；纯字节进、纯 dataclass 出。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time
from io import BytesIO
from typing import Any
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from app.ota_review.import_profiles import (
    get_registry,
    match_profile,
    normalize_header,
    parse_score,
)
from app.ota_review.import_schemas import (
    ERR_IMPORT_EMPTY_SHEET,
    ERR_IMPORT_FILE_INVALID,
    OtaReviewImportColumnMap,
)
from app.ota_review.model_profile import OtaReviewError

logger = logging.getLogger(__name__)

#: 前 5 行找表头（架构 §3.3 识别算法第 2 步）。
MAX_HEADER_SCAN_ROWS = 5
#: 表头行非空单元格占比下限；用「首末非空列之间」作分母，避免尾部格式化空列误判。
MIN_HEADER_FILL_RATIO = 0.6
#: 预览截断阈值（HTML 弹窗信息密度），落库值不受影响。
PREVIEW_VALUE_CHARS = 80
PREVIEW_CONTENT_CHARS = 200
#: 收集到上限后只记一条汇总，防止 5000 行坏评分把 metadata 撑爆。
MAX_COLLECTED_WARNINGS = 50


@dataclass
class ParsedRow:
    """一行解析结果。`source_fields` 是原表头 → 原值的**保序** dict。"""

    row_index: int
    excel_row: int
    source_fields: dict[str, str]
    content: str
    rating_normalized: float | None = None
    warnings: list[str] = field(default_factory=list)
    #: 正文为空的行照样落库（worker 与重试都会跳过），用这个标志区分。
    parse_failed: bool = False


@dataclass
class ParsedWorkbook:
    """一次读取的产出。

    相对架构类图多带 `profile` / `column_map` 两个字段：建单时要把它们原样写进
    `job.metadata_json`，若让 service 再 match 一次，两处很容易漂移。
    """

    profile_id: str
    profile: dict[str, Any]
    sheet_name: str
    headers: list[str] = field(default_factory=list)
    column_map: dict[str, Any] = field(default_factory=dict)
    rows: list[ParsedRow] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _value_to_text(value: object) -> str:
    """Python 单元格值 → 文本；字符串逐字符保留（含首尾空白与内嵌换行）。"""

    if value is None:
        return ""
    if isinstance(value, datetime):
        # 与样本里的 "2026-11-30 20:32:06" 同形态，不做时区换算。
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, bool):
        return "True" if value else "False"
    return value if isinstance(value, str) else str(value)


def _cell_to_text(cell: Cell) -> str:
    """架构 §3.7 的单元格归一化入口；`read_workbook` 内部直接复用 `_value_to_text`。"""

    return _value_to_text(cell.value)


def _content_candidates(registry: Any, override: OtaReviewImportColumnMap | None) -> set[str]:
    """所有 profile 的正文主表头 + 别名（手工映射时只看指定列）。"""

    candidates: set[str] = set()
    if override is not None:
        candidates.add(normalize_header(override.content))
        return candidates
    for profile in registry.profiles:
        spec = profile["semantic_fields"]["content"]
        candidates.update(normalize_header(item) for item in (*spec["headers"], *spec["aliases"]))
    candidates.discard("")
    return candidates


def _find_header_row(
    ws: Worksheet,
    registry: Any,
    override: OtaReviewImportColumnMap | None = None,
) -> tuple[int, list[str]]:
    """找表头行，返回 ``(物理行号, 原表头列表)``。扫描窗按路径分界：

    * **自动识别**（`override is None`）：只扫前 ``MAX_HEADER_SCAN_ROWS`` 行。表头必然
      在开头几行，往下扫会把「多级标题 / 前置说明行」误认成表头——那些行往往也布满
      文字，`MIN_HEADER_FILL_RATIO` 挡不住它们。
    * **手工映射**（`override is not None`）：扫整表。列名已由用户明确指定，候选取集
      只有一个归一化表头，**不存在误判风险**：只要某个填充率合格的行里出现了这个列名，
      它就是表头。带前置说明行/多级表头的导出很常见，5 行窗会让这类文件「导不进来，
      而且手工映射也救不了」。

    `registry` 只需要提供 `.profiles`；第三个参数是 T14 为 P1 手工映射追加的
    可选入参，不传时行为与架构 §3.7 的两参数签名一致。

    成本：override 路径是**整表扫描**（命中即返回，命中前的行都要读）。它的上限由
    文件字节数兜底——`_validate_upload()` 在解析前就按 `ota_review_import_max_bytes`
    拒掉超大文件。行数上限 `ota_review_import_max_rows` **不构成它的前置约束**：
    `import_service._parse_or_raise()` 内部是「先 `read_workbook()` 解析、再比行数」，
    也就是说走到读行这一步时，行数上限还一次都没检查过。所以这里不需要额外的行数
    短路：一旦实测出现「大文件 + 手工映射」的耗时问题，应当先看字节上限，而不是怀疑
    本函数的窗。
    """

    candidates = _content_candidates(registry, override)
    if not candidates:
        raise OtaReviewError(
            400, ERR_IMPORT_EMPTY_SHEET, "无法定位表头：列映射注册表没有正文表头"
        )

    # 无 override 时逐字保持原语义（`min(常量, max_row or 常量)`），不得放宽；
    # 有 override 时按 `ws.max_row` 扫到表尾；`max_row` 为 None（read_only 且缺
    # dimension 信息）就交给迭代器自然结束，否则又会退回 5 行窗、让放宽失效。
    if override is not None:
        scan_limit = ws.max_row
    else:
        scan_limit = min(MAX_HEADER_SCAN_ROWS, ws.max_row or MAX_HEADER_SCAN_ROWS)

    for row_no, row in enumerate(ws.iter_rows(min_row=1, max_row=scan_limit), start=1):
        values = [_cell_to_text(cell) for cell in row]
        last = max((index for index, value in enumerate(values) if value.strip()), default=-1)
        if last < 0:
            continue
        filled = sum(1 for value in values[: last + 1] if value.strip())
        if filled / (last + 1) < MIN_HEADER_FILL_RATIO:
            continue
        headers = values[: last + 1]
        if any(normalize_header(value) in candidates for value in headers if value.strip()):
            return row_no, headers

    # 手工映射已经扫过整表，再说「未在前 N 行」就是假话，文案要如实。
    if override is not None:
        raise OtaReviewError(
            400,
            ERR_IMPORT_EMPTY_SHEET,
            f"整表未找到表头行：手工指定的正文列「{override.content}」在任何一行都没有出现",
        )
    raise OtaReviewError(
        400,
        ERR_IMPORT_EMPTY_SHEET,
        f"未在前 {MAX_HEADER_SCAN_ROWS} 行找到表头行（工作表为空或表头不完整）",
    )


def _append_warning(warnings: list[str], message: str) -> None:
    """限量收集 warning，超出后只追加一条汇总说明。"""

    if len(warnings) < MAX_COLLECTED_WARNINGS:
        warnings.append(message)
    elif len(warnings) == MAX_COLLECTED_WARNINGS:
        warnings.append(f"…其余 warning 已省略（上限 {MAX_COLLECTED_WARNINGS} 条）")


def _sheet_order(ws_list: list[Worksheet], registry: Any) -> list[Worksheet]:
    """`sheet_name_hint` 命中的排前面，其余保持 workbook 原顺序（稳定排序）。"""

    hints = {profile.get("sheet_name_hint", "") for profile in registry.profiles}
    hints.discard("")
    return sorted(ws_list, key=lambda ws: 0 if ws.title in hints else 1)


def read_workbook(
    data: bytes, *, override: OtaReviewImportColumnMap | None = None
) -> ParsedWorkbook:
    """读 xlsx 字节 → 表头识别 → 逐行解析。

    非 xlsx / 损坏文件抛 `IMPORT_FILE_INVALID`；前 5 行找不到表头抛
    `IMPORT_EMPTY_SHEET`；表头没命中 profile 抛 `IMPORT_PROFILE_NOT_MATCHED`
    （手工映射表头不存在则抛 `IMPORT_COLUMN_MAP_INVALID`）。全部是
    `OtaReviewError`，由路由统一翻成带 `X-Error-Code` 的 HTTP 错误。
    """

    if not isinstance(data, (bytes, bytearray)) or not data:
        raise OtaReviewError(400, ERR_IMPORT_FILE_INVALID, "Excel 文件内容为空或不是字节流")

    registry = get_registry()
    try:
        workbook = load_workbook(BytesIO(bytes(data)), read_only=True, data_only=True)
    except (InvalidFileException, BadZipFile, OSError, ValueError, KeyError, EOFError) as exc:
        raise OtaReviewError(400, ERR_IMPORT_FILE_INVALID, f"Excel 文件无法解析：{exc}") from exc

    try:
        sheets = _sheet_order(list(workbook.worksheets), registry)
        header_error: OtaReviewError | None = None
        selected: tuple[Worksheet, int, list[str]] | None = None
        for ws in sheets:
            try:
                header_row, headers = _find_header_row(ws, registry, override)
            except OtaReviewError as exc:
                if exc.code == ERR_IMPORT_EMPTY_SHEET:
                    header_error = exc
                    continue
                raise
            selected = (ws, header_row, headers)
            break

        if selected is None:
            raise header_error or OtaReviewError(
                400, ERR_IMPORT_EMPTY_SHEET, "工作簿中没有可解析的工作表"
            )

        ws, header_row, headers = selected
        match = match_profile(headers, override, registry=registry)
        profile = match.profile
        parser_id = str(profile["score_parser"])
        score_header = match.column_map.get("rating")
        content_header = match.column_map.get("content")
        if not content_header:
            # `match_profile` 已校验过 content，这里只是防御性兜底。
            raise OtaReviewError(400, ERR_IMPORT_FILE_INVALID, "未解析出正文列")

        header_index: dict[str, int] = {}
        for index, header in enumerate(headers):
            header_index.setdefault(header, index)

        warnings: list[str] = list(match.warnings)
        rows: list[ParsedRow] = []
        skipped: list[dict[str, Any]] = []
        rating_index = header_index.get(score_header) if isinstance(score_header, str) else None
        content_index = header_index[content_header]

        for excel_row, values in enumerate(
            ws.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1
        ):
            source_fields: dict[str, str] = {}
            for index, header in enumerate(headers):
                raw = values[index] if index < len(values) else None
                source_fields[header] = _value_to_text(raw)

            if not any(value.strip() for value in source_fields.values()):
                skipped.append({"excel_row": excel_row, "reason": "整行空白"})
                continue

            row_warnings: list[str] = []
            rating_normalized: float | None = None
            if rating_index is not None:
                raw_score = values[rating_index] if rating_index < len(values) else None
                rating_normalized, warning = parse_score(raw_score, parser_id)
                if warning:
                    message = f"第 {excel_row} 行：{warning}"
                    row_warnings.append(message)
                    _append_warning(warnings, message)

            content = source_fields.get(headers[content_index], "")
            parse_failed = not content.strip()
            if parse_failed:
                _append_warning(warnings, f"第 {excel_row} 行：正文为空，已跳过")

            rows.append(
                ParsedRow(
                    row_index=len(rows) + 1,
                    excel_row=excel_row,
                    source_fields=source_fields,
                    content=content,
                    rating_normalized=rating_normalized,
                    warnings=row_warnings,
                    parse_failed=parse_failed,
                )
            )

        return ParsedWorkbook(
            profile_id=str(profile["id"]),
            profile=profile,
            sheet_name=ws.title,
            headers=headers,
            column_map=match.column_map,
            rows=rows,
            skipped=skipped,
            warnings=warnings,
        )
    finally:
        workbook.close()


def _truncate(value: str, limit: int) -> str:
    """仅用于预览：超长时截断并加省略号，绝不作用于落库值。"""

    return value if len(value) <= limit else value[:limit] + "…"


def build_preview(parsed: ParsedWorkbook, n: int = 5) -> list[dict[str, Any]]:
    """前 n 行预览：正文与每个原表字段都截断，超长图片 URL 不会撑爆响应。"""

    preview: list[dict[str, Any]] = []
    for row in parsed.rows[:n]:
        preview.append(
            {
                "row_index": row.row_index,
                "excel_row": row.excel_row,
                "content": _truncate(row.content, PREVIEW_CONTENT_CHARS),
                "rating_normalized": row.rating_normalized,
                "source_fields": {
                    header: _truncate(value, PREVIEW_VALUE_CHARS)
                    for header, value in row.source_fields.items()
                },
            }
        )
    return preview
