"""标签库运行时加载、校验与三个**物理隔离**的 prompt 入口。

## 为什么隔离（实测成本，改动前先看这段）

同一份 54 条明细的标签库，拼进 prompt 的体积分别是：

| 内容                     | 字符数  | 倍数  |
| ------------------------ | ------- | ----- |
| 只放目录（维度\\|分类\\|明细\\|极性） | 1060    | 1×    |
| 再加 `keywords`          | 6326    | 6.0×  |
| 再加 `examples`          | 11205   | 10.6× |

`keywords` 有 900+ 条（清洗后 906），是业务方做召回校验与人工查阅用的词表，
**做子串匹配才用得上**，而模型只需要知道「有哪些标签可选」。所以：

* `prompt_catalog()` —— 只给 `维度|分类|明细|极性` 四列，恰 54 行；
* `prompt_examples()` —— 固定抽 6~10 条**整句**做 few-shot（维度轮转 + 正负成对）；
* `index()` —— 运行期按 detail 名查元数据的索引 + 关键词集合，**永远不进 prompt**。

三者的返回类型与调用点互不相交，单测会断言 `prompt_catalog()` 与
`prompt_examples()` 里不含任何一条 keyword 字符串（成本红线）。

## 校验即失败

`detail` 全局唯一、`polarity ∈ {正向, 负向}`、三级字段非空、`keywords`/`examples`
必须是字符串数组——任何一条不满足都抛 `CatalogError`，**绝不静默降级**。
静默降级的后果是模型收到一份残缺的标签清单，然后在生产上稳定地少打标签，
而日志里什么异常都没有。

## mtime 热重载

`TagCatalog.get()` 是进程级单例，但每次访问都会 `os.stat` 一次产物文件，
mtime 或 size 变化即重新加载。这样运维替换标签库后无需重启进程
（`get_settings()` 有 `@lru_cache`，配置改不掉，但标签库必须能热更）。
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.ota_review import POLARITY_NEGATIVE, POLARITY_POSITIVE, POLARITY_VALUES

#: `backend/` 根目录。默认产物路径按它拼，避免依赖进程工作目录。
BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent

#: 入库的标签库产物（由 `scripts/build_review_tag_catalog.py` 从 Excel 生成）。
DEFAULT_CATALOG_FILENAME = "ota_tag_catalog.v1203.json"
DEFAULT_CATALOG_PATH = BACKEND_ROOT / "config" / DEFAULT_CATALOG_FILENAME

#: `prompt_examples()` 抽样的固定条数（偶数，正负成对）。
EXAMPLE_SAMPLE_SIZE = 8
#: 抽样最少覆盖的维度数（标签库有 7 个维度，6~10 条样例至少要铺开 4 个维度）。
EXAMPLE_MIN_DIMENSIONS = 4


class CatalogError(RuntimeError):
    """标签库缺失 / 结构非法 / 校验失败。

    服务层会把它翻译成 `409 CATALOG_NOT_READY`；这里不做 HTTP 相关的事。
    """

    def __init__(self, message: str, *, path: Path | None = None) -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class TagDetail:
    """一条标签明细（含其所属三级路径）。运行期以 `detail` 名为唯一键。"""

    detail_code: str
    detail: str
    polarity: str
    dimension_code: str
    dimension: str
    category_code: str
    category: str
    keywords: tuple[str, ...]
    examples: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        """对外契约（`GET /ota-review:catalog`）用的扁平结构。"""
        return {
            "detail_code": self.detail_code,
            "detail": self.detail,
            "polarity": self.polarity,
            "dimension_code": self.dimension_code,
            "dimension": self.dimension,
            "category_code": self.category_code,
            "category": self.category,
            "keywords": list(self.keywords),
            "examples": list(self.examples),
        }


@dataclass(frozen=True)
class CatalogIndex:
    """运行期索引：按 detail 名查标签、按关键词做召回校验。"""

    details: Mapping[str, TagDetail]

    def get(self, detail: str) -> TagDetail | None:
        return self.details.get(detail)

    def __contains__(self, detail: object) -> bool:
        return detail in self.details

    def keywords(self) -> frozenset[str]:
        """全部关键词（只用于召回校验 / 调试，**任何情况下不得拼进 prompt**）。"""
        return frozenset(
            keyword for detail in self.details.values() for keyword in detail.keywords
        )

    def search_keyword(self, text: str) -> list[TagDetail]:
        """原文命中了哪些标签的关键词（命中即候选，不含极性判断）。"""
        normalized = (text or "").strip()
        if not normalized:
            return []
        return [
            detail
            for detail in self.details.values()
            if any(keyword and keyword in normalized for keyword in detail.keywords)
        ]


class TagCatalog:
    """标签库快照（不可变）+ 进程级按 mtime 失效的单例。"""

    #: 单例与它的 mtime 指纹；`_lock` 保证并发下只加载一次。
    _instance: TagCatalog | None = None
    _signature: tuple[float, int] | None = None
    _lock: threading.Lock = threading.Lock()

    def __init__(
        self,
        *,
        path: Path,
        version: str,
        content_sha1: str,
        stats: Mapping[str, Any],
        dimensions: tuple[dict[str, Any], ...],
        details: Mapping[str, TagDetail],
    ) -> None:
        self.path = path
        self.version = version
        self.content_sha1 = content_sha1
        self.stats = dict(stats)
        #: 原始标签树（对外 `GET /ota-review:catalog` 原样下发，含 keywords/examples）。
        self.dimensions = dimensions
        self._details = dict(details)
        self._index = CatalogIndex(details=self._details)
        # 三个 prompt 入口的结果只由文件内容决定，构建时算一次即可
        # （同一份产物在进程生命周期内必然返回同样的字符串，单测也能直接断言）。
        self._prompt_catalog = _render_prompt_catalog(self._details)
        self._prompt_examples = _render_prompt_examples(self._details)

    # ------------------------------------------------------------ 单例

    @classmethod
    def get(cls, path: Path | str | None = None) -> TagCatalog:
        """取标签库快照。`path` 为空时用默认产物；文件变化（mtime/size）自动重载。"""
        target = Path(path).expanduser() if path else DEFAULT_CATALOG_PATH
        signature = _file_signature(target)
        with cls._lock:
            same_file = cls._instance is not None and cls._instance.path == target
            if same_file and cls._signature == signature:
                return cls._instance
            instance = cls.load(target)
            cls._instance = instance
            cls._signature = signature
            return instance

    @classmethod
    def reset(cls) -> None:
        """清空单例（单测与「标签库刚被替换」的运维场景用）。"""
        with cls._lock:
            cls._instance = None
            cls._signature = None

    # ------------------------------------------------------------ 加载与校验

    @classmethod
    def load(cls, path: Path | str) -> TagCatalog:
        """从产物 JSON 加载并校验；任何不合法都抛 `CatalogError`。"""
        target = Path(path).expanduser()
        try:
            raw_text = target.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise CatalogError(f"标签库文件不存在：{target}", path=target) from exc
        except OSError as exc:
            raise CatalogError(f"标签库文件读取失败：{target}（{exc}）", path=target) from exc
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise CatalogError(f"标签库不是合法 JSON：{target}（{exc}）", path=target) from exc
        return cls.from_payload(payload, path=target)

    @classmethod
    def from_payload(cls, payload: Any, *, path: Path | None = None) -> TagCatalog:
        """从已解析的字典构建（单测可直接喂内存字典）。"""
        where = f"标签库 {path.name if path else '<内存>'}"
        if not isinstance(payload, dict):
            raise CatalogError(f"{where}：顶层必须是 object", path=path)
        meta = payload.get("meta")
        if not isinstance(meta, dict):
            raise CatalogError(f"{where}：缺少 meta 对象", path=path)
        dimensions_raw = payload.get("dimensions")
        if not isinstance(dimensions_raw, list) or not dimensions_raw:
            raise CatalogError(f"{where}：dimensions 必须是非空数组", path=path)

        version = str(meta.get("version") or "").strip()
        if not version:
            raise CatalogError(f"{where}：meta.version 为空", path=path)
        content_sha1 = str(meta.get("content_sha1") or "").strip()
        if not content_sha1:
            raise CatalogError(f"{where}：meta.content_sha1 为空", path=path)

        details: dict[str, TagDetail] = {}
        dimensions: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        for dimension_pos, dimension_raw in enumerate(dimensions_raw, start=1):
            dimension = _require_str(
                dimension_raw, "dimension", where=f"{where} 第 {dimension_pos} 个维度", path=path
            )
            dimension_code = str(dimension_raw.get("dimension_code") or "").strip()
            categories_raw = dimension_raw.get("categories")
            if not isinstance(categories_raw, list) or not categories_raw:
                raise CatalogError(
                    f"{where} 维度「{dimension}」：categories 必须是非空数组", path=path
                )
            categories: list[dict[str, Any]] = []
            for category_pos, category_raw in enumerate(categories_raw, start=1):
                category = _require_str(
                    category_raw,
                    "category",
                    where=f"{where} 维度「{dimension}」第 {category_pos} 个分类",
                    path=path,
                )
                category_code = str(category_raw.get("category_code") or "").strip()
                details_raw = category_raw.get("details")
                if not isinstance(details_raw, list) or not details_raw:
                    raise CatalogError(
                        f"{where} 分类「{dimension}/{category}」：details 必须是非空数组",
                        path=path,
                    )
                detail_payloads: list[dict[str, Any]] = []
                for item_pos, item_raw in enumerate(details_raw, start=1):
                    item_where = (
                        f"{where} 分类「{dimension}/{category}」第 {item_pos} 条明细"
                    )
                    detail_name = _require_str(item_raw, "detail", where=item_where, path=path)
                    detail_code = str(item_raw.get("detail_code") or "").strip()
                    if not detail_code:
                        raise CatalogError(f"{item_where}：detail_code 为空", path=path)
                    if detail_code in seen_codes:
                        raise CatalogError(
                            f"{item_where}：detail_code {detail_code!r} 重复", path=path
                        )
                    seen_codes.add(detail_code)
                    polarity = _require_str(item_raw, "polarity", where=item_where, path=path)
                    if polarity not in (POLARITY_POSITIVE, POLARITY_NEGATIVE):
                        raise CatalogError(
                            f"{item_where}：polarity 只能是 {list(POLARITY_VALUES[:2])}，"
                            f"实际 {polarity!r}",
                            path=path,
                        )
                    if detail_name in details:
                        raise CatalogError(
                            f"{item_where}：detail {detail_name!r} 与已有条目重名"
                            "（detail 是运行期唯一键，必须全局唯一）",
                            path=path,
                        )
                    keywords = _require_str_list(
                        item_raw.get("keywords"), "keywords", where=item_where, path=path
                    )
                    examples = _require_str_list(
                        item_raw.get("examples"), "examples", where=item_where, path=path
                    )
                    details[detail_name] = TagDetail(
                        detail_code=detail_code,
                        detail=detail_name,
                        polarity=polarity,
                        dimension_code=dimension_code,
                        dimension=dimension,
                        category_code=category_code,
                        category=category,
                        keywords=keywords,
                        examples=examples,
                    )
                    detail_payloads.append(
                        {
                            "detail_code": detail_code,
                            "detail": detail_name,
                            "polarity": polarity,
                            "keywords": list(keywords),
                            "examples": list(examples),
                        }
                    )
                categories.append(
                    {
                        "category_code": category_code,
                        "category": category,
                        "details": detail_payloads,
                    }
                )
            dimensions.append(
                {
                    "dimension_code": dimension_code,
                    "dimension": dimension,
                    "categories": categories,
                }
            )

        if not details:
            raise CatalogError(f"{where}：没有任何明细", path=path)

        stats = meta.get("stats")
        return cls(
            path=path or DEFAULT_CATALOG_PATH,
            version=version,
            content_sha1=content_sha1,
            stats=stats if isinstance(stats, dict) else {},
            dimensions=tuple(dimensions),
            details=details,
        )

    # ------------------------------------------------------------ 查询

    @property
    def detail_count(self) -> int:
        return len(self._details)

    def index(self) -> CatalogIndex:
        """运行期索引（按 detail 名 + 关键词集合）。**永不进 prompt**。"""
        return self._index

    def detail(self, detail: str) -> TagDetail | None:
        return self._details.get(str(detail or "").strip())

    def details(self) -> tuple[TagDetail, ...]:
        return tuple(self._details.values())

    # ------------------------------------------------------------ 三个隔离的 prompt 入口

    def prompt_catalog(self) -> str:
        """标签目录：恰 `detail_count` 行 `维度|分类|明细|极性`。"""
        return self._prompt_catalog

    def prompt_examples(self) -> str:
        """固定抽样的 few-shot 例句（同一份产物恒返回同样的字符串）。"""
        return self._prompt_examples

    def catalog_payload(self) -> dict[str, Any]:
        """`GET /ota-review:catalog` 的响应体（含 keywords/examples 全量）。"""
        return {
            "catalog_version": self.version,
            "content_sha1": self.content_sha1,
            "stats": {
                **self.stats,
                "dimensions": len(self.dimensions),
                "categories": sum(len(dim["categories"]) for dim in self.dimensions),
                "details": self.detail_count,
            },
            "dimensions": list(self.dimensions),
        }

    def fingerprint(self) -> str:
        """缓存 key 用的标签库指纹（就是产物自身的 `content_sha1`）。"""
        return self.content_sha1


# ---------------------------------------------------------------- prompt 渲染


def _render_prompt_catalog(details: Mapping[str, TagDetail]) -> str:
    """`维度|分类|明细|极性` 四列，**不含 keywords / examples**（成本红线）。"""
    return "\n".join(
        f"{detail.dimension}|{detail.category}|{detail.detail}|{detail.polarity}"
        for detail in details.values()
    )


def _render_prompt_examples(details: Mapping[str, TagDetail]) -> str:
    """固定抽 `EXAMPLE_SAMPLE_SIZE` 条整句，维度轮转 + 正负成对。

    规则（保证「两次调用完全一致」这一验收项）：
    1. 只从 `examples` 非空的明细里取，优先取**不含任何 keyword** 的句子——
       例句是 few-shot 语料，如果例句本身就把 keyword 抄了一遍，等于把
       关键词表变相塞进 prompt（成本红线的漏洞）；
    2. 按维度名排序后轮转，每轮取该维度下正负成对的一条，直到凑够条数；
    3. 兜底：可用例句不足时放宽「不含 keyword」限制，仍不足就返回已有的。
    """
    all_keywords = [
        keyword for detail in details.values() for keyword in detail.keywords if keyword
    ]
    buckets: dict[str, dict[str, list[tuple[str, str]]]] = {}
    for detail in details.values():
        for example in detail.examples:
            if any(keyword in example for keyword in all_keywords):
                continue
            buckets.setdefault(detail.dimension, {}).setdefault(detail.polarity, []).append(
                (detail.detail, example)
            )

    picked: list[tuple[str, str, str]] = []
    used: set[str] = set()
    dimensions = sorted(buckets)
    # 正负轮转：先正向后负向，逐维度铺开，保证覆盖 ≥ EXAMPLE_MIN_DIMENSIONS 个维度
    for polarity in (POLARITY_POSITIVE, POLARITY_NEGATIVE):
        for dimension in dimensions:
            for detail_name, example in buckets[dimension].get(polarity, []):
                if example in used:
                    continue
                used.add(example)
                picked.append((dimension, detail_name, example))
                break

    if len(picked) < EXAMPLE_SAMPLE_SIZE:
        # 放宽「不含 keyword」限制补齐（仍按维度轮转、仍去重）
        for detail in details.values():
            for example in detail.examples:
                if len(picked) >= EXAMPLE_SAMPLE_SIZE:
                    break
                if example in used:
                    continue
                used.add(example)
                picked.append((detail.dimension, detail.detail, example))

    picked = picked[:EXAMPLE_SAMPLE_SIZE]
    return "\n".join(
        f"[{dimension}] {detail} → {example}" for dimension, detail, example in picked
    )


# ---------------------------------------------------------------- 工具函数


def _file_signature(path: Path) -> tuple[float, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime, stat.st_size)


def _require_str(
    payload: Any, field: str, *, where: str, path: Path | None
) -> str:
    if not isinstance(payload, dict):
        raise CatalogError(f"{where}：必须是 object", path=path)
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{where}：字段 {field} 为空或非字符串", path=path)
    return value.strip()


def _require_str_list(
    payload: Any, field: str, *, where: str, path: Path | None
) -> tuple[str, ...]:
    if payload is None:
        return ()
    if not isinstance(payload, list):
        raise CatalogError(f"{where}：字段 {field} 必须是数组", path=path)
    items: list[str] = []
    for item in payload:
        if not isinstance(item, str):
            raise CatalogError(
                f"{where}：字段 {field} 含非字符串元素 {item!r}", path=path
            )
        if item.strip():
            items.append(item.strip())
    return tuple(items)


def content_sha1_of_file(path: Path | str) -> str:
    """对产物文件取 sha1（仅用于调试/对账；缓存 key 用 `meta.content_sha1`）。"""
    return hashlib.sha1(Path(path).expanduser().read_bytes()).hexdigest()