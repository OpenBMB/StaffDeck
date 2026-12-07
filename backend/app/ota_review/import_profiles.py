"""列映射 profile 注册表：加载、校验、mtime 热重载、表头识别与评分解析。

## 为什么是 JSON 文件而不是表

profile 描述的是「第三方平台的导出格式」，租户无关、随代码版本发布、需要能写
golden 测试。新增第三种 Excel 格式 = 在 `backend/config/ota_import_profiles.json`
加一个对象 + 一份 fixture，主流程零改动。P1 手工列映射是**请求级覆盖**，不落库。

## 关键约定

* **按内容不按文件名**：`match_profile()` 只看表头字符串；文件名 / sheet 名一律
  不参与判定（`sheet_name_hint` 只供 ExcelReader 加速选 sheet）。
* **表头归一化**：NFKC → strip → 去掉所有空白。归一化只用于**匹配**，
  `source_fields_json` 的 key 必须保留原表头字符串。
* **加载即校验**：配置写错（id 重复、content 多列、required 没声明、解析器未知）
  在服务启动/首次读取时立刻报错，不做「先跑起来再说」的静默降级。
* **测试不碰数据库**：本模块没有任何 DB 依赖，纯文件 + 纯函数。
"""

from __future__ import annotations

import copy
import json
import math
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.ota_review.import_schemas import (
    ERR_IMPORT_COLUMN_MAP_INVALID,
    ERR_IMPORT_PROFILE_NOT_MATCHED,
    SCORE_PARSERS,
)
from app.ota_review.model_profile import OtaReviewError

if TYPE_CHECKING:
    from app.ota_review.import_schemas import OtaReviewImportColumnMap

#: `backend/` 根目录：配置按它定位，不依赖进程工作目录。
BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_PATH = BACKEND_ROOT / "config" / "ota_import_profiles.json"

#: 表头归一化策略标识，写进注册表 JSON 的 `normalization` 字段。
NORMALIZATION_ID = "nfkc_strip_ws"
#: 手工覆盖产生的合成 profile id（不是注册表里的配置项）。
MANUAL_PROFILE_ID = "manual"

SEMANTIC_FIELD_NAMES: tuple[str, str, str, str, str, str] = (
    "content",
    "rating",
    "store",
    "city",
    "review_time",
    "reply",
)
_OPTIONAL_SINGLE_FIELDS = ("rating", "store", "city", "review_time")

_WHITESPACE_RE = re.compile(r"\s+")
# "5.0" / "5" / "5星" / "5 stars" 都能抽出数值；尾部单位可选。
_SCORE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:星|stars?)?$", re.IGNORECASE)
_STAR_RE = re.compile(r"^[★☆]+$")
_CN_SCORE_RE = re.compile(r"^([零一二三四五])星?$")
_CN_DIGITS: dict[str, float] = {
    "零": 0.0,
    "一": 1.0,
    "二": 2.0,
    "三": 3.0,
    "四": 4.0,
    "五": 5.0,
}


@dataclass
class ProfileMatch:
    """一次表头识别的结果。

    `column_map` 的值是**原表头字符串**（multi 字段为 list），直接写进
    `job.metadata_json.column_map`，也是 T14 抽 `content` / 评分的依据。
    """

    profile: dict[str, Any]
    column_map: dict[str, Any]
    missing_headers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize_header(value: object) -> str:
    """NFKC → strip → 去掉全部空白。用于**匹配**，不用于改 `source_fields_json` 的 key。

    Excel 里常见 `５星`、`评价 （必填）`、`门店　名称` 这类写法：NFKC 先把全角
    字符折成半角，再去空白，才能与注册表里的标准表头精确相等。
    """

    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return _WHITESPACE_RE.sub("", unicodedata.normalize("NFKC", text)).strip()


def parse_score(raw: object, parser_id: str) -> tuple[float | None, str | None]:
    """把原始评分归一成 0–1 之外的 0–5 数值，返回 ``(值, warning)``。

    * `float_0_5`：数值 0–5（如 `5.0`、`4.5`），容忍 `5星` 写法；
    * `star_cn_1_5`：星标 1–5（如 `5星`、`五星`、`★★★★★`），容忍纯数字；
    * `none`：没有评分列，返回 ``(None, None)``，不算解析失败。

    非法值（空、非数字、越界、NaN）**非致命**：返回 ``(None, warning)``，
    由调用方把 warning 记进 `analysis_json.warnings`，分析照常进行。
    """

    if parser_id not in SCORE_PARSERS:
        raise ValueError(f"未知的评分解析器：{parser_id}")

    if parser_id == "none":
        return None, None

    display = "" if raw is None else str(raw)
    value: float | None = None

    if isinstance(raw, bool):
        value = None
    elif isinstance(raw, (int, float)):
        numeric = float(raw)
        value = numeric if math.isfinite(numeric) else None
    else:
        text = normalize_header(raw)
        match = _SCORE_RE.match(text)
        if match:
            value = float(match.group(1))
        elif _STAR_RE.match(text):
            value = float(text.count("★"))
        else:
            cn_match = _CN_SCORE_RE.match(text)
            if cn_match:
                value = _CN_DIGITS[cn_match.group(1)]

    lower, upper = (0.0, 5.0) if parser_id == "float_0_5" else (1.0, 5.0)
    if value is not None and lower <= value <= upper:
        return value, None
    return None, f"评分解析失败：{display[:60] or '空值'}（已归一为 null）"


def _validate_registry(payload: Any, path: Path) -> tuple[str, list[dict[str, Any]]]:
    """加载即校验；不合法直接抛 ValueError（附带配置路径，便于运维定位）。"""

    location = str(path)

    def invalid(reason: str) -> ValueError:
        return ValueError(f"{location}：{reason}")

    if not isinstance(payload, dict):
        raise invalid("注册表根节点必须是对象")

    version = payload.get("version")
    if not isinstance(version, str) or not version.strip():
        raise invalid("version 必须是非空字符串")

    if payload.get("normalization") != NORMALIZATION_ID:
        raise invalid(f"normalization 必须是 {NORMALIZATION_ID!r}")

    profiles = payload.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise invalid("profiles 必须是非空数组")

    seen_ids: set[str] = set()
    for index, profile in enumerate(profiles):
        prefix = f"profiles[{index}]"
        if not isinstance(profile, dict):
            raise invalid(f"{prefix} 必须是对象")

        profile_id = profile.get("id")
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise invalid(f"{prefix}.id 必须是非空字符串")
        if profile_id in seen_ids:
            raise invalid(f"profile id 重复：{profile_id}")
        seen_ids.add(profile_id)

        for key in ("name", "channel", "sheet_name_hint"):
            if not isinstance(profile.get(key), str):
                raise invalid(f"{prefix}.{key} 必须是字符串")

        parser_id = profile.get("score_parser")
        if parser_id not in SCORE_PARSERS:
            raise invalid(
                f"{prefix}.score_parser 必须是 {SCORE_PARSERS!r} 之一，实际为 {parser_id!r}"
            )

        semantic_fields = profile.get("semantic_fields")
        if not isinstance(semantic_fields, dict):
            raise invalid(f"{prefix}.semantic_fields 必须是对象")

        declared: set[str] = set()
        for field_name in SEMANTIC_FIELD_NAMES:
            spec = semantic_fields.get(field_name)
            if not isinstance(spec, dict):
                raise invalid(f"{prefix}.semantic_fields.{field_name} 缺失或不是对象")
            headers = spec.get("headers")
            aliases = spec.get("aliases")
            multi = spec.get("multi")
            if not isinstance(headers, list) or not all(
                isinstance(item, str) and item.strip() for item in headers
            ):
                raise invalid(f"{prefix}.semantic_fields.{field_name}.headers 必须是非空表头数组")
            if not isinstance(aliases, list) or not all(isinstance(item, str) for item in aliases):
                raise invalid(f"{prefix}.semantic_fields.{field_name}.aliases 必须是字符串数组")
            if not isinstance(multi, bool):
                raise invalid(f"{prefix}.semantic_fields.{field_name}.multi 必须是布尔值")
            declared.update(normalize_header(item) for item in headers)

        content_spec = semantic_fields["content"]
        if len(content_spec["headers"]) != 1 or content_spec["multi"]:
            raise invalid(f"{prefix} 的 content 必须有且仅有一个主表头且 multi=false")

        for key in ("required_headers", "optional_headers"):
            values = profile.get(key)
            if not isinstance(values, list) or not all(
                isinstance(item, str) and item.strip() for item in values
            ):
                raise invalid(f"{prefix}.{key} 必须是非空表头数组")

        undeclared = {normalize_header(item) for item in profile["required_headers"]} - declared
        if undeclared:
            raise invalid(
                f"{prefix}.required_headers 未在 semantic_fields.*.headers 中声明："
                f"{'、'.join(sorted(undeclared))}"
            )

    return version, profiles


class ImportProfileRegistry:
    """注册表内存态：mtime 变化即重读，读后即校验。

    实例按配置路径缓存在模块级 `_REGISTRIES`；所有读路径先调
    `reload_if_changed()`，因此改完 JSON 不需要重启服务。
    """

    def __init__(self, config_path: str | Path | None = None) -> None:
        self.config_path = (
            Path(config_path).expanduser().resolve() if config_path else DEFAULT_CONFIG_PATH
        )
        self.loaded_mtime: float = -1.0
        self._signature: tuple[int, int] | None = None
        self._version: str = "1"
        self._profiles: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self.reload_if_changed(force=True)

    def reload_if_changed(self, force: bool = False) -> None:
        """文件 mtime_ns 或大小变化时才重新解析；解析失败保留上一份可用配置。"""

        with self._lock:
            try:
                stat_result = self.config_path.stat()
            except OSError as exc:
                raise OtaReviewError(
                    500,
                    "IMPORT_PROFILE_CONFIG_MISSING",
                    f"列映射配置不存在：{self.config_path}",
                ) from exc

            signature = (stat_result.st_mtime_ns, stat_result.st_size)
            if not force and signature == self._signature:
                return

            try:
                payload = json.loads(self.config_path.read_text(encoding="utf-8"))
                version, profiles = _validate_registry(payload, self.config_path)
            except (OSError, ValueError) as exc:
                raise OtaReviewError(
                    500,
                    "IMPORT_PROFILE_CONFIG_INVALID",
                    f"列映射配置无效：{self.config_path}：{exc}",
                ) from exc

            self._version = version
            self._profiles = profiles
            self._signature = signature
            self.loaded_mtime = stat_result.st_mtime

    def get(self) -> ImportProfileRegistry:
        """按架构类图的 `get()` 入口：先热重载，再返回自身。"""

        self.reload_if_changed()
        return self

    @property
    def version(self) -> str:
        self.reload_if_changed()
        return self._version

    @property
    def profiles(self) -> list[dict[str, Any]]:
        """返回深拷贝，调用方改不动注册表内部状态。"""

        self.reload_if_changed()
        with self._lock:
            return copy.deepcopy(self._profiles)

    def get_profile(self, profile_id: str) -> dict[str, Any]:
        """按 id 取单份 profile；不存在时抛 KeyError（内部调用，非用户错误）。"""

        self.reload_if_changed()
        with self._lock:
            for profile in self._profiles:
                if profile["id"] == profile_id:
                    return copy.deepcopy(profile)
        raise KeyError(f"未知的 profile：{profile_id}")

    def match(
        self, headers: list[str], override: OtaReviewImportColumnMap | None = None
    ) -> ProfileMatch:
        return match_profile(headers, override, registry=self)

    def parse_score(self, raw: object, parser_id: str) -> tuple[float | None, str | None]:
        return parse_score(raw, parser_id)


_registry_lock = threading.Lock()
_registries: dict[Path, ImportProfileRegistry] = {}


def get_registry(config_path: str | None = None) -> ImportProfileRegistry:
    """取（必要时新建）注册表，每次调用都做一次 mtime 热重载检查。"""

    path = Path(config_path).expanduser().resolve() if config_path else DEFAULT_CONFIG_PATH
    with _registry_lock:
        registry = _registries.get(path)
        if registry is None:
            registry = ImportProfileRegistry(path)
            _registries[path] = registry
    registry.reload_if_changed()
    return registry


def _index_headers(headers: list[str]) -> tuple[dict[str, str], list[str]]:
    """归一化表头 → 原表头；重复归一化名只取第一列，并给出 warning。"""

    index: dict[str, str] = {}
    warnings: list[str] = []
    for raw in headers:
        normalized = normalize_header(raw)
        if not normalized:
            continue
        original = raw if isinstance(raw, str) else str(raw)
        if normalized in index:
            warnings.append(
                f"表头「{original}」归一化后与「{index[normalized]}」重复，按第一列处理"
            )
            continue
        index[normalized] = original
    return index, warnings


def _column_map_for_profile(
    profile: dict[str, Any], index: dict[str, str], warnings: list[str]
) -> dict[str, Any]:
    """把 profile 的语义字段解析成「当前文件里的原表头」。"""

    column_map: dict[str, Any] = {}
    for field_name, spec in profile["semantic_fields"].items():
        resolved: list[str] = []
        for candidate in [*spec["headers"], *spec["aliases"]]:
            normalized = normalize_header(candidate)
            original = index.get(normalized)
            if original is not None and original not in resolved:
                resolved.append(original)
                if original != candidate:
                    # 别名或原表头带空白/全角时才提示，正常精确命中不制造噪音。
                    warnings.append(
                        f"字段 {field_name} 命中表头「{original}」（配置名为「{candidate}」）"
                    )
        if spec["multi"]:
            column_map[field_name] = resolved
        else:
            column_map[field_name] = resolved[0] if resolved else None
    return column_map


def _match_manual(
    override: OtaReviewImportColumnMap,
    index: dict[str, str],
    warnings: list[str],
) -> ProfileMatch:
    """P1 手工映射：跳过 profile 识别，逐个校验指定表头确实存在。"""

    raw_map: dict[str, Any] = {
        "content": override.content,
        "rating": override.rating,
        "store": override.store,
        "city": override.city,
        "review_time": override.review_time,
        "reply": list(override.reply or []),
    }

    missing: list[str] = []
    column_map: dict[str, Any] = {}
    for field_name, value in raw_map.items():
        names = value if isinstance(value, list) else ([value] if value else [])
        resolved: list[str] = []
        for name in names:
            original = index.get(normalize_header(name))
            if original is None:
                missing.append(str(name))
            else:
                resolved.append(original)
        column_map[field_name] = resolved if isinstance(value, list) else (resolved[0] if resolved else None)

    if not column_map.get("content"):
        missing.append("content")
    if missing:
        unique_missing = list(dict.fromkeys(missing))
        raise OtaReviewError(
            400,
            ERR_IMPORT_COLUMN_MAP_INVALID,
            f"手工列映射的表头不存在：{'、'.join(unique_missing)}",
        )

    parser_id = override.score_parser
    if parser_id not in SCORE_PARSERS:
        raise OtaReviewError(
            400,
            ERR_IMPORT_COLUMN_MAP_INVALID,
            f"手工列映射的评分解析器无效：{parser_id}",
        )

    content_header = column_map["content"]
    optional_headers = [
        value
        for value in column_map.values()
        if isinstance(value, str) and value and value != content_header
    ]
    optional_headers.extend(value for value in column_map["reply"] if value != content_header)
    synthetic_profile: dict[str, Any] = {
        "id": MANUAL_PROFILE_ID,
        "name": "手工映射",
        "channel": "手工映射",
        "sheet_name_hint": "",
        "score_parser": parser_id,
        "required_headers": [content_header],
        "optional_headers": list(dict.fromkeys(optional_headers)),
        "semantic_fields": {
            field_name: {
                "headers": value if isinstance(value, list) else ([value] if value else []),
                "aliases": [],
                "multi": isinstance(value, list),
            }
            for field_name, value in column_map.items()
        },
    }
    return ProfileMatch(
        profile=synthetic_profile,
        column_map=column_map,
        missing_headers=[],
        warnings=warnings,
    )


def match_profile(
    headers: list[str],
    override: OtaReviewImportColumnMap | None = None,
    *,
    registry: ImportProfileRegistry | None = None,
) -> ProfileMatch:
    """按表头名识别 profile；**不看文件名 / sheet 名 / 列序号**。

    命中规则：required_headers 全中即候选；候选中按命中的 optional_headers
    数量降序取第一；平局按注册表顺序（配置即优先级）。无候选时抛
    `IMPORT_PROFILE_NOT_MATCHED`，message 带最佳候选缺的必需表头清单。
    """

    active_registry = registry if registry is not None else get_registry()
    index, warnings = _index_headers(headers)

    if override is not None:
        return _match_manual(override, index, warnings)

    normalized_headers = set(index)
    scored: list[dict[str, Any]] = []
    for order, profile in enumerate(active_registry.profiles):
        required = {normalize_header(item) for item in profile["required_headers"]}
        optional = {normalize_header(item) for item in profile["optional_headers"]}
        missing = sorted(required - normalized_headers)
        scored.append(
            {
                "profile": profile,
                "order": order,
                "required_total": len(required),
                "required_hits": len(required) - len(missing),
                "optional_hits": len(optional & normalized_headers),
                "missing": missing,
            }
        )

    candidates = [
        item
        for item in scored
        if item["required_total"] > 0 and item["required_hits"] == item["required_total"]
    ]
    if candidates:
        best = max(candidates, key=lambda item: (item["optional_hits"], -item["order"]))
        profile = best["profile"]
        return ProfileMatch(
            profile=profile,
            column_map=_column_map_for_profile(profile, index, warnings),
            missing_headers=[],
            warnings=warnings,
        )

    best_partial = max(
        scored,
        key=lambda item: (item["required_hits"], item["optional_hits"], -item["order"]),
        default=None,
    )
    if best_partial is None:
        raise OtaReviewError(
            400,
            ERR_IMPORT_PROFILE_NOT_MATCHED,
            "未匹配到必需表头：注册表为空",
        )
    missing_text = "、".join(best_partial["missing"]) or "（无）"
    raise OtaReviewError(
        400,
        ERR_IMPORT_PROFILE_NOT_MATCHED,
        f"未匹配到必需表头：{missing_text}"
        f"（最接近的 profile：{best_partial['profile']['name']}）",
    )
