#!/usr/bin/env python
"""把「餐厅标签观点库」Excel 转成运行时标签库 JSON（OTA 渠道评价分析的标签地基）。

## 为什么要有这个脚本

运行时**只读 JSON**，不读 Excel：`openpyxl` 是离线依赖，且 xlsx 无法做
`content_sha1` 指纹（缓存 key 要用）与 mtime 热重载。Excel 是业务方的维护界面，
JSON 是运行期唯一真相，两者由本脚本一次性对齐。

## 清洗口径（实测敲定，改动会让 keywords 爆炸或永远命中不了）

1. 按 `\\n` 拆分单元格 → 逐项 `strip` → 丢弃空项；
2. 丢弃**纯标点项**（`，`、`、`、`。`、`！` 之类，做子串匹配毫无意义）；
3. 剥离**尾随标点**（`，,、。；;`）：`「菜品也比较多，」` → `「菜品也比较多」`，
   否则整句里的逗号会跟着进 keywords；
4. **长度 > 20 字符的项不进 `keywords`**：这些是整句（如
   `「晚餐也很好，有蒜蓉生蚝、刺身、大虾」`），做子串匹配永远命中不了，
   留在 keywords 里只会在前端标签树里制造噪音。实测 54 条明细里只有 8 项属于此类，
   直接丢弃（不降级进 `examples`——`examples` 是 few-shot 语料，混进半句话会教坏模型）；
5. 去重**保序**（首次出现的顺序即业务方书写顺序，前端展示依赖它）。

`examples` 同样拆分 + `strip` + 去重，但**不做长度过滤**：整句正是它的用途。

## 成本红线（实测）

只放标签目录 = 1060 字符；加上 keywords = 6326 字符（6.0 倍）；再加 examples =
11205 字符（10.6 倍）。所以 keywords 只做召回校验与人工查阅，**永不进 prompt**；
examples 只由 `app/ota_review/catalog.py:prompt_examples()` 固定抽几条做 few-shot。

## 交叉校验

`01-观点库总览` 是业务方自己的统计页（9 行 × 5 列），逐维度记录分类数 / 明细数 /
命中关键词数 / 参考语句数。注意「命中关键词数」统计的是**拆分后的条目数**
（未被清洗前的 915 条），所以本脚本的交叉校验一律用**原始拆分计数**比对，
清洗后的条目数另记在 `stats.keywords_items` 里。不一致时默认只告警，
`--strict` 下升级为失败（可进 CI）。

## 用法

    cd backend
    .venv/bin/python scripts/build_review_tag_catalog.py --check    # 看现有产物是否过期
    .venv/bin/python scripts/build_review_tag_catalog.py --dry-run  # 只打印统计
    .venv/bin/python scripts/build_review_tag_catalog.py            # 正式生成

退出码：0 = 一致 / 生成成功；1 = 不一致 / 校验失败（此时不写盘）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

#: 业务方维护的源表。Excel 更新后换 --input，版本号跟着换（产物文件名含版本号）。
DEFAULT_INPUT = "~/Desktop/餐厅标签观点库1203.xlsx"
DEFAULT_SHEET = "02-观点库全量"
OVERVIEW_SHEET = "01-观点库总览"
DEFAULT_VERSION = "1203"

#: 产物目录：`backend/config/`（该目录已被 git 跟踪，运行时产物放这里才能入库）。
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

#: 源表列顺序（7 列）。列名不符直接失败——静默容错会让标签库悄悄错位。
EXPECTED_HEADER: tuple[str, ...] = (
    "序号",
    "观点维度",
    "观点分类",
    "观点明细",
    "极性",
    "命中关键词",
    "参考语句",
)

POLARITY_POSITIVE = "正向"
POLARITY_NEGATIVE = "负向"
POLARITIES: tuple[str, ...] = (POLARITY_POSITIVE, POLARITY_NEGATIVE)

#: > 该长度的关键词项一律不进 `keywords`（它们是整句，子串匹配永远命中不了）。
MAX_KEYWORD_LENGTH = 20

#: 关键词尾随标点，清洗时必须剥离。
TRAILING_PUNCTUATION = "，,、。；;"

#: 零宽 / 方向控制字符：Excel 里复制粘贴常见，会让去重与匹配静默失效。
_INVISIBLE_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)

#: 「有意义」= 至少含一个字母/数字/汉字。纯标点项（`，`、`。`、`！？`）没有匹配价值。
_MEANINGFUL_RE = re.compile(r"[0-9A-Za-z_\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


class CatalogBuildError(RuntimeError):
    """源表结构或数据不合法——必须修 Excel，不允许静默降级。"""


@dataclass
class BuildStats:
    """构建过程的计数，最终落到 `meta.stats`。"""

    dimensions: int = 0
    categories: int = 0
    details: int = 0
    polarity_positive: int = 0
    polarity_negative: int = 0
    keywords_items: int = 0
    keywords_chars: int = 0
    examples_items: int = 0
    examples_chars: int = 0
    source_keywords_items: int = 0
    source_examples_items: int = 0
    keywords_dropped_punctuation: int = 0
    keywords_dropped_long: int = 0
    keywords_dropped_duplicate: int = 0
    examples_dropped_punctuation: int = 0
    examples_dropped_duplicate: int = 0

    def as_dict(self) -> dict[str, int]:
        # OrderedDict 保序：产物 diff 里字段顺序稳定，review 时不用逐行比对。
        return OrderedDict(
            (name, int(getattr(self, name)))
            for name in (
                "dimensions",
                "categories",
                "details",
                "polarity_positive",
                "polarity_negative",
                "keywords_items",
                "keywords_chars",
                "examples_items",
                "examples_chars",
                "source_keywords_items",
                "source_examples_items",
                "keywords_dropped_punctuation",
                "keywords_dropped_long",
                "keywords_dropped_duplicate",
                "examples_dropped_punctuation",
                "examples_dropped_duplicate",
            )
        )


@dataclass
class RawRow:
    """`02-观点库全量` 的一行（已归一化，未清洗）。"""

    line_number: int
    index: int
    dimension: str
    category: str
    detail: str
    polarity: str
    raw_keywords: list[str] = field(default_factory=list)
    raw_examples: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 归一化与清洗


def normalize_cell(value: Any) -> str:
    """单元格值归一化：去零宽字符、统一换行、去首尾空白。"""
    if value is None:
        return ""
    text = str(value).translate(_INVISIBLE_CHARS)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def split_items(text: str) -> list[str]:
    """按换行拆分并逐项 strip，丢弃空项。保留原始顺序与重复项（去重交给调用方）。"""
    return [item.strip() for item in text.split("\n") if item.strip()]


def is_meaningful(text: str) -> bool:
    """是否含字母/数字/汉字——纯标点与纯 emoji 都不算。"""
    return bool(_MEANINGFUL_RE.search(text))


def strip_trailing_punctuation(text: str) -> str:
    """反复剥离尾随标点，保证 `「菜品也比较多，。」` 这类也清干净。"""
    return text.rstrip(TRAILING_PUNCTUATION).strip()


def clean_keywords(raw_items: Sequence[str], stats: BuildStats) -> list[str]:
    """关键词清洗（口径见模块说明第 1~5 条）。"""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not is_meaningful(item):
            stats.keywords_dropped_punctuation += 1
            continue
        keyword = strip_trailing_punctuation(item)
        if not keyword or not is_meaningful(keyword):
            stats.keywords_dropped_punctuation += 1
            continue
        if len(keyword) > MAX_KEYWORD_LENGTH:
            # 整句：做子串匹配永远命中不了，留着只污染标签树。
            stats.keywords_dropped_long += 1
            continue
        if keyword in seen:
            stats.keywords_dropped_duplicate += 1
            continue
        seen.add(keyword)
        cleaned.append(keyword)
    return cleaned


def clean_examples(raw_items: Sequence[str], stats: BuildStats) -> list[str]:
    """例句清洗：拆分 + strip + 丢弃纯标点 + 去重保序，**不做长度过滤**。"""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not is_meaningful(item):
            stats.examples_dropped_punctuation += 1
            continue
        if item in seen:
            stats.examples_dropped_duplicate += 1
            continue
        seen.add(item)
        cleaned.append(item)
    return cleaned


# ---------------------------------------------------------------- 读源表


def _require_file(path: Path) -> None:
    if not path.exists():
        raise CatalogBuildError(f"源表不存在：{path}")


def read_rows(
    path: Path, sheet: str = DEFAULT_SHEET
) -> tuple[list[RawRow], list[list[str]]]:
    """读 `02-观点库全量`，返回 (数据行, 原始关键词/例句拆分)。

    第二个返回值是**未清洗**的拆分结果，只用于和 `01-观点库总览` 交叉校验
    （总览页统计的就是拆分后的条目数）。
    """
    _require_file(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet not in workbook.sheetnames:
            raise CatalogBuildError(
                f"源表里没有 sheet「{sheet}」，现有：{workbook.sheetnames}"
            )
        worksheet = workbook[sheet]
        rows_iter = worksheet.iter_rows(min_row=1, values_only=True)
        header: tuple[str, ...] = tuple(
            str(cell).strip() if cell is not None else "" for cell in next(rows_iter, ())
        )
        if header[: len(EXPECTED_HEADER)] != EXPECTED_HEADER:
            raise CatalogBuildError(
                f"表头不符：期望 {list(EXPECTED_HEADER)}，实际 {list(header)}"
            )

        rows: list[RawRow] = []
        raw_split: list[list[str]] = []
        for line_number, values in enumerate(rows_iter, start=2):
            cells = list(values) + [None] * (len(EXPECTED_HEADER) - len(values))
            if all(cell is None or str(cell).strip() == "" for cell in cells):
                continue  # Excel 尾部空行
            index_raw, dimension, category, detail, polarity, keywords, examples = cells[:7]
            try:
                index = int(str(index_raw).strip())
            except (TypeError, ValueError) as exc:
                raise CatalogBuildError(
                    f"第 {line_number} 行「序号」不是整数：{index_raw!r}"
                ) from exc
            row = RawRow(
                line_number=line_number,
                index=index,
                dimension=normalize_cell(dimension),
                category=normalize_cell(category),
                detail=normalize_cell(detail),
                polarity=normalize_cell(polarity),
                raw_keywords=split_items(normalize_cell(keywords)),
                raw_examples=split_items(normalize_cell(examples)),
            )
            rows.append(row)
            raw_split.append([str(index), row.dimension, *row.raw_keywords, *row.raw_examples])
        return rows, raw_split
    finally:
        workbook.close()


def read_overview(path: Path) -> dict[str, dict[str, int]]:
    """读 `01-观点库总览`，返回 {维度: {分类数, 明细数, 关键词数, 例句数}}。

    缺这个 sheet 时返回空 dict（由调用方决定是告警还是失败）。
    """
    _require_file(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if OVERVIEW_SHEET not in workbook.sheetnames:
            return {}
        worksheet = workbook[OVERVIEW_SHEET]
        overview: dict[str, dict[str, int]] = {}
        for line_number, values in enumerate(
            worksheet.iter_rows(min_row=2, values_only=True), start=2
        ):
            cells = list(values) + [None] * 5
            name = normalize_cell(cells[0])
            if not name:
                continue
            try:
                overview[name] = {
                    "categories": int(cells[1] or 0),
                    "details": int(cells[2] or 0),
                    "keywords_items": int(cells[3] or 0),
                    "examples_items": int(cells[4] or 0),
                }
            except (TypeError, ValueError) as exc:
                raise CatalogBuildError(
                    f"总览页第 {line_number} 行计数不是整数：{cells[:5]}"
                ) from exc
        return overview
    finally:
        workbook.close()


# ---------------------------------------------------------------- 构建


def _validate_rows(rows: Sequence[RawRow]) -> None:
    """数据完整性硬校验——任何一条不合法都直接失败，不写盘。"""
    if not rows:
        raise CatalogBuildError("源表没有数据行")
    expected_index = 1
    details_seen: dict[str, int] = {}
    for row in rows:
        where = f"第 {row.line_number} 行（序号 {row.index}）"
        if row.index != expected_index:
            raise CatalogBuildError(
                f"{where}：序号不连续，期望 {expected_index}（业务方删行后必须重排序号）"
            )
        expected_index += 1
        for field_name, value in (
            ("观点维度", row.dimension),
            ("观点分类", row.category),
            ("观点明细", row.detail),
        ):
            if not value:
                raise CatalogBuildError(f"{where}：「{field_name}」为空")
        if row.polarity not in POLARITIES:
            raise CatalogBuildError(
                f"{where}：「极性」只能是 {list(POLARITIES)}，实际 {row.polarity!r}"
            )
        if row.detail in details_seen:
            raise CatalogBuildError(
                f"{where}：「观点明细」{row.detail!r} 与第 {details_seen[row.detail]} 行重名"
                "（detail 是运行期唯一键，必须全局唯一）"
            )
        details_seen[row.detail] = row.line_number


def build_catalog(
    rows: Sequence[RawRow],
    *,
    version: str,
    source_file: str,
    source_sha1: str,
    sheet: str = DEFAULT_SHEET,
) -> dict[str, Any]:
    """把归一化行构建成产物字典（含 meta / dimensions）。"""
    _validate_rows(rows)
    stats = BuildStats()
    dimensions: list[dict[str, Any]] = []
    dimension_by_name: dict[str, dict[str, Any]] = {}
    category_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for detail_code_index, row in enumerate(rows, start=1):
        dimension = dimension_by_name.get(row.dimension)
        if dimension is None:
            dimension = {
                "dimension_code": f"D{len(dimension_by_name) + 1}",
                "dimension": row.dimension,
                "categories": [],
            }
            dimension_by_name[row.dimension] = dimension
            dimensions.append(dimension)
        stats.dimensions = len(dimensions)

        key = (row.dimension, row.category)
        category = category_by_key.get(key)
        if category is None:
            category = {
                "category_code": f"{dimension['dimension_code']}-C{len(dimension['categories']) + 1}",
                "category": row.category,
                "details": [],
            }
            category_by_key[key] = category
            dimension["categories"].append(category)
        stats.categories = len(category_by_key)

        keywords = clean_keywords(row.raw_keywords, stats)
        examples = clean_examples(row.raw_examples, stats)
        stats.source_keywords_items += len(row.raw_keywords)
        stats.source_examples_items += len(row.raw_examples)
        stats.keywords_items += len(keywords)
        stats.keywords_chars += sum(len(item) for item in keywords)
        stats.examples_items += len(examples)
        stats.examples_chars += sum(len(item) for item in examples)
        stats.details = detail_code_index
        if row.polarity == POLARITY_POSITIVE:
            stats.polarity_positive += 1
        else:
            stats.polarity_negative += 1

        category["details"].append(
            {
                "detail_code": f"T{detail_code_index:03d}",
                "detail": row.detail,
                "polarity": row.polarity,
                "keywords": keywords,
                "examples": examples,
            }
        )

    meta: dict[str, Any] = OrderedDict(
        (
            ("version", version),
            ("generated_at", datetime.now().astimezone().isoformat(timespec="seconds")),
            ("source_file", source_file),
            ("source_sha1", source_sha1),
            ("sheet", sheet),
            ("row_count", len(rows)),
            ("levels", ["观点维度", "观点分类", "观点明细"]),
            ("stats", stats.as_dict()),
            (
                "note",
                (
                    "detail_code 为对外稳定标识；detail 名全局唯一，运行期按 detail 名索引。"
                    "keywords 仅用于召回校验与人工查阅，不得整体拼入 prompt（体积 6 倍）；"
                    "examples 仅由 catalog.prompt_examples() 固定抽几条做 few-shot。"
                ),
            ),
            (
                "_howto",
                (
                    "Excel 更新后手工执行：cd backend && "
                    ".venv/bin/python scripts/build_review_tag_catalog.py --check 先看差异，"
                    "再去掉 --check 正式生成；产物随代码提交。"
                ),
            ),
        )
    )
    catalog: dict[str, Any] = OrderedDict(
        (("meta", meta), ("dimensions", dimensions))
    )
    meta["content_sha1"] = compute_content_sha1(catalog)
    return catalog


def _content_payload(catalog: dict[str, Any]) -> dict[str, Any]:
    """`content_sha1` 的输入：**排除 generated_at 与 content_sha1 自身**。

    这样连续两次构建（时间不同、内容相同）指纹一致，`--check` 才能进 CI。
    """
    meta = catalog.get("meta") or {}
    return OrderedDict(
        (
            ("version", meta.get("version", "")),
            ("source_file", meta.get("source_file", "")),
            ("source_sha1", meta.get("source_sha1", "")),
            ("sheet", meta.get("sheet", "")),
            ("row_count", meta.get("row_count", 0)),
            ("stats", meta.get("stats", {})),
            ("dimensions", catalog.get("dimensions", [])),
        )
    )


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_content_sha1(catalog: dict[str, Any]) -> str:
    return hashlib.sha1(_canonical_json(_content_payload(catalog)).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 交叉校验


def cross_check(
    catalog: dict[str, Any],
    overview: dict[str, dict[str, int]],
    rows: Sequence[RawRow],
) -> list[str]:
    """与 `01-观点库总览` 对账，返回差异描述（空 = 完全一致）。

    对账口径用**原始拆分计数**（总览页统计的是清洗前的条目数，实测 915 / 248），
    因此关键词/例句的条目数直接从 `RawRow` 的真实拆分结果取，而不是读产物
    （产物里的 `keywords` 已经被清洗过，数字必然更小）。
    """
    stats: dict[str, int] = dict((catalog.get("meta") or {}).get("stats") or {})
    problems: list[str] = []
    if not overview:
        return ["源表缺少「01-观点库总览」sheet，跳过交叉校验"]

    computed: dict[str, dict[str, int]] = {}
    for dimension in catalog.get("dimensions", []):
        name = str(dimension.get("dimension") or "")
        dimension_rows = [row for row in rows if row.dimension == name]
        computed[name] = {
            "categories": len(dimension["categories"]),
            "details": sum(len(category["details"]) for category in dimension["categories"]),
            "keywords_items": sum(len(row.raw_keywords) for row in dimension_rows),
            "examples_items": sum(len(row.raw_examples) for row in dimension_rows),
        }

    for name, expected in overview.items():
        if name == "合计":
            continue
        actual = computed.get(name)
        if actual is None:
            problems.append(f"总览页有维度「{name}」，但全量页没有该维度的明细")
            continue
        for field_name, expected_value in expected.items():
            actual_value = actual[field_name]
            if actual_value != expected_value:
                problems.append(
                    f"维度「{name}」的 {field_name} 不一致：总览 {expected_value} / 全量 {actual_value}"
                )
    for name in computed:
        if name not in overview:
            problems.append(f"全量页有维度「{name}」，但总览页没有统计该维度")

    totals = overview.get("合计")
    if totals:
        summary = {
            "categories": stats.get("categories", 0),
            "details": stats.get("details", 0),
            "keywords_items": stats.get("source_keywords_items", 0),
            "examples_items": stats.get("source_examples_items", 0),
        }
        for field_name, expected_value in totals.items():
            actual_value = summary[field_name]
            if actual_value != expected_value:
                problems.append(
                    f"合计 {field_name} 不一致：总览 {expected_value} / 全量 {actual_value}"
                )
    else:
        problems.append("总览页缺少「合计」行，合计口径未校验")
    return problems


# ---------------------------------------------------------------- 写盘与往返校验


def write_catalog(path: Path, catalog: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_catalog(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CatalogBuildError(f"产物不存在：{path}") from exc
    except json.JSONDecodeError as exc:
        raise CatalogBuildError(f"产物不是合法 JSON：{path}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise CatalogBuildError(f"产物顶层必须是 object：{path}")
    return payload


def roundtrip_diff(path: Path, catalog: dict[str, Any]) -> list[str]:
    """写盘后立即读回，与内存中的构建结果逐字段比对。

    `catalog` 本身即「Excel 归一化行集合」的投影，所以这一步等价于
    「写盘产物 vs Excel 归一化行」的逐行 diff。
    """
    try:
        readback = load_catalog(path)
    except CatalogBuildError as exc:
        return [str(exc)]
    problems: list[str] = []
    expected_sha1 = str((catalog.get("meta") or {}).get("content_sha1", ""))
    actual_sha1 = str((readback.get("meta") or {}).get("content_sha1", ""))
    if actual_sha1 != expected_sha1:
        problems.append(f"读回的 content_sha1 与内存不一致：{actual_sha1} != {expected_sha1}")
    if compute_content_sha1(readback) != actual_sha1:
        problems.append("读回的 content_sha1 与自身内容不自洽（产物被手改过？）")
    if _canonical_json(_content_payload(readback)) != _canonical_json(
        _content_payload(catalog)
    ):
        problems.append("读回内容与构建结果不等（序列化丢字段？）")
    return problems


def verify_artifact_clean(catalog: dict[str, Any]) -> list[str]:
    """产物自身的硬约束：keywords 无尾随标点、无超长项、无重复、恒为数组。"""
    problems: list[str] = []
    for dimension in catalog.get("dimensions", []):
        for category in dimension.get("categories", []):
            for detail in category.get("details", []):
                name = detail.get("detail", "")
                keywords = detail.get("keywords")
                examples = detail.get("examples")
                if not isinstance(keywords, list) or not isinstance(examples, list):
                    problems.append(f"「{name}」的 keywords/examples 不是数组")
                    continue
                if not all(isinstance(item, str) for item in keywords + examples):
                    problems.append(f"「{name}」的 keywords/examples 含非字符串项")
                    continue
                for keyword in keywords:
                    if keyword and keyword[-1] in TRAILING_PUNCTUATION:
                        problems.append(f"「{name}」的关键词带尾随标点：{keyword!r}")
                    if len(keyword) > MAX_KEYWORD_LENGTH:
                        problems.append(f"「{name}」的关键词超长（{len(keyword)}）：{keyword!r}")
                if len(set(keywords)) != len(keywords):
                    problems.append(f"「{name}」的关键词有重复项")
                if len(set(examples)) != len(examples):
                    problems.append(f"「{name}」的例句有重复项")
    return problems


# ---------------------------------------------------------------- CLI


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="把「餐厅标签观点库」Excel 转成运行时标签库 JSON。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--input", default=DEFAULT_INPUT, help="源表路径")
    parser.add_argument("--sheet", default=DEFAULT_SHEET, help="明细 sheet 名")
    parser.add_argument("--output", default="", help="默认 config/ota_tag_catalog.v<version>.json")
    parser.add_argument("--version", default=DEFAULT_VERSION, help="标签库版本号（进文件名与 meta）")
    parser.add_argument("--check", action="store_true", help="只比对现有产物，不写盘")
    parser.add_argument("--strict", action="store_true", help="交叉校验不一致即失败")
    parser.add_argument("--dry-run", action="store_true", help="打印统计，不写盘")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def _resolve_output(args: argparse.Namespace) -> Path:
    if args.output:
        return Path(args.output).expanduser()
    return CONFIG_DIR / f"ota_tag_catalog.v{args.version}.json"


def _hash_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _print_stats(stats: dict[str, int]) -> None:
    print(
        "统计："
        f"{stats['dimensions']} 维度 / {stats['categories']} 分类 / {stats['details']} 明细"
        f"（正 {stats['polarity_positive']} / 负 {stats['polarity_negative']}）"
    )
    print(
        "  关键词：源表拆分 "
        f"{stats['source_keywords_items']} 条 → 清洗后 {stats['keywords_items']} 条"
        f"（{stats['keywords_chars']} 字符；丢弃纯标点 "
        f"{stats['keywords_dropped_punctuation']} / 超长 {stats['keywords_dropped_long']}"
        f" / 重复 {stats['keywords_dropped_duplicate']}）"
    )
    print(
        "  例句：源表拆分 "
        f"{stats['source_examples_items']} 条 → 清洗后 {stats['examples_items']} 条"
        f"（{stats['examples_chars']} 字符；丢弃纯标点 "
        f"{stats['examples_dropped_punctuation']} / 重复 {stats['examples_dropped_duplicate']}）"
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    source = Path(args.input).expanduser()
    output = _resolve_output(args)

    try:
        rows, _source_split = read_rows(source, args.sheet)
        overview = read_overview(source)
        catalog = build_catalog(
            rows,
            version=args.version,
            source_file=source.name,
            source_sha1=_hash_file(source),
            sheet=args.sheet,
        )
    except CatalogBuildError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return 1

    meta = catalog["meta"]
    stats = meta["stats"]
    if not args.quiet:
        print(f"源表 {source.name} / sheet「{args.sheet}」：{meta['row_count']} 行")
        _print_stats(stats)

    problems = cross_check(catalog, overview, rows)
    hard_problems = verify_artifact_clean(catalog)
    for message in problems:
        print(f"[交叉校验] {message}", file=sys.stderr)
    for message in hard_problems:
        print(f"[产物校验] {message}", file=sys.stderr)
    if hard_problems:
        print("[失败] 产物自身违反硬约束，未写盘", file=sys.stderr)
        return 1
    if problems and args.strict:
        print("[失败] --strict：交叉校验不一致，未写盘", file=sys.stderr)
        return 1

    if args.check:
        try:
            existing = load_catalog(output)
        except CatalogBuildError as exc:
            print(f"[失败] {exc}", file=sys.stderr)
            return 1
        existing_sha1 = str((existing.get("meta") or {}).get("content_sha1", ""))
        print(f"现有产物 {output.name}：content_sha1={existing_sha1 or '(缺失)'}")
        print(f"本次构建          ：content_sha1={meta['content_sha1']}")
        if existing_sha1 == meta["content_sha1"]:
            print("一致：产物与源表同步")
            return 0
        print("[不一致] 产物已过期，请去掉 --check 重新生成", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"[dry-run] 未写盘；目标 {output}")
        return 0

    write_catalog(output, catalog)
    diffs = roundtrip_diff(output, catalog)
    if diffs:
        for message in diffs:
            print(f"[往返校验] {message}", file=sys.stderr)
        output.unlink(missing_ok=True)
        print(f"[失败] 往返校验不通过，已删除产物 {output}", file=sys.stderr)
        return 1
    print(f"已写入 {output}（content_sha1={meta['content_sha1']}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())