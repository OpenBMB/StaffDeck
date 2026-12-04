"""T2：标签库运行时加载、校验与三个物理隔离的 prompt 入口。

守的验收点（对应 `docs/ota-review/ARCH.md` T2）：

1. 加载即校验，任何不合法都抛 `CatalogError`，**不静默降级**；
2. 产物文件变化（mtime/size）后 `TagCatalog.get()` 自动重载；
3. `prompt_catalog()` 恰 54 行 `维度|分类|明细|极性`；
4. `prompt_examples()` 两次调用完全一致、6~10 条、覆盖 ≥4 个维度、正负成对；
5. **成本红线**：`prompt_catalog()` / `prompt_examples()` 里不含任何
   「额外」keyword 字符串（唯一例外是本身构成标签名的那些，见用例注释）。
"""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.ota_review.catalog import (
    DEFAULT_CATALOG_PATH,
    EXAMPLE_MIN_DIMENSIONS,
    EXAMPLE_SAMPLE_SIZE,
    CatalogError,
    TagCatalog,
)

ARTIFACT = DEFAULT_CATALOG_PATH


@pytest.fixture(autouse=True)
def _reset_singleton() -> Iterator[None]:
    """每个用例前后都清掉单例：mtime 缓存是进程级的，会串到别的用例。"""
    TagCatalog.reset()
    yield
    TagCatalog.reset()


@pytest.fixture()
def workdir() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="ota_catalog_rt_"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="module")
def minimal_payload() -> dict[str, Any]:
    """两条明细的最小合法产物（正负各一，跨两个维度）。"""
    return {
        "meta": {
            "version": "test",
            "content_sha1": "a" * 40,
            "stats": {"dimensions": 2, "categories": 2, "details": 2},
        },
        "dimensions": [
            {
                "dimension_code": "D1",
                "dimension": "菜品与口味",
                "categories": [
                    {
                        "category_code": "D1-C1",
                        "category": "口味与口感",
                        "details": [
                            {
                                "detail_code": "T001",
                                "detail": "好吃美味",
                                "polarity": "正向",
                                "keywords": ["好吃", "味道很好"],
                                "examples": ["这道菜真的很好吃，下次还点"],
                            }
                        ],
                    }
                ],
            },
            {
                "dimension_code": "D2",
                "dimension": "服务与运营",
                "categories": [
                    {
                        "category_code": "D2-C1",
                        "category": "服务响应与效率",
                        "details": [
                            {
                                "detail_code": "T002",
                                "detail": "上菜慢",
                                "polarity": "负向",
                                "keywords": [],
                                "examples": [],
                            }
                        ],
                    }
                ],
            },
        ],
    }


# ---------------------------------------------------------------- 加载与校验


def test_load_committed_artifact() -> None:
    catalog = TagCatalog.get()
    assert catalog.version == "1203"
    assert catalog.detail_count == 54
    assert len(catalog.content_sha1) == 40
    assert catalog.path == ARTIFACT


def test_prompt_catalog_has_exactly_54_lines() -> None:
    catalog = TagCatalog.get()
    lines = catalog.prompt_catalog().split("\n")
    assert len(lines) == 54
    assert len(lines) == catalog.detail_count
    for line in lines:
        # 恰好四列，字段非空，极性严格两值
        parts = line.split("|")
        assert len(parts) == 4
        assert all(part.strip() for part in parts)
        assert parts[3] in {"正向", "负向"}
    # 无开头/结尾空行、无 \r
    assert "" not in lines
    assert "\r" not in catalog.prompt_catalog()


def test_prompt_examples_is_stable_and_well_formed() -> None:
    catalog = TagCatalog.get()
    first = catalog.prompt_examples()
    second = catalog.prompt_examples()
    assert first == second
    # 跨进程/重建快照也一致（结果只由文件内容决定）
    rebuilt = TagCatalog.load(ARTIFACT)
    assert rebuilt.prompt_examples() == first

    lines = first.split("\n")
    assert 6 <= len(lines) <= 10
    assert len(lines) == EXAMPLE_SAMPLE_SIZE

    dimensions = set()
    for line in lines:
        assert line.startswith("[") and "] " in line and " → " in line
        dimensions.add(line[1 : line.index("]")])
    assert len(dimensions) >= EXAMPLE_MIN_DIMENSIONS


def test_prompt_examples_are_polarity_paired() -> None:
    """正负成对：抽样里必须同时出现正向与负向明细。"""
    catalog = TagCatalog.get()
    lines = catalog.prompt_examples().split("\n")
    index = catalog.index()
    polarities = set()
    for line in lines:
        body = line[line.index("] ") + 2 :]
        detail_name = body.split(" → ", 1)[0]
        detail = index.get(detail_name)
        assert detail is not None, f"例句引用了不存在的明细：{detail_name}"
        polarities.add(detail.polarity)
    assert polarities == {"正向", "负向"}


def test_prompt_entries_never_leak_keywords() -> None:
    """成本红线：`prompt_catalog()` / `prompt_examples()` 不得含额外 keyword。

    例外说明：清洗后仍有 45 条关键词本身是标签名的一部分（`上菜慢` 之于
    `上菜慢`、`正宗` 之于 `菜系正宗`），这些字符出现在目录里是**不可避免**的
    （它们就是标签名），且不构成额外信息量。真正要守的是「额外的 900 条召回词表
    不进 prompt」——所以断言只在「非标签名组成部分」的关键词上成立。
    """
    catalog = TagCatalog.get()
    label_text = "".join(
        f"{detail.dimension}{detail.category}{detail.detail}" for detail in catalog.details()
    )
    extra_keywords = [
        keyword for keyword in catalog.index().keywords() if keyword not in label_text
    ]
    assert len(extra_keywords) > 800, "关键词表规模异常，先检查产物是否被清洗掉了"

    catalog_prompt = catalog.prompt_catalog()
    examples_prompt = catalog.prompt_examples()
    # 例句行里的「→ 之后」是原句，之前是标签名，两段都要检查
    leaked = [
        keyword
        for keyword in extra_keywords
        if keyword in catalog_prompt or keyword in examples_prompt
    ]
    assert leaked == [], f"这些 keyword 泄漏进了 prompt：{leaked[:10]}"


def test_prompt_catalog_is_far_cheaper_than_keyword_blob() -> None:
    """体积红线：目录 prompt 必须远小于「目录 + 全部关键词」的体量。"""
    catalog = TagCatalog.get()
    catalog_chars = len(catalog.prompt_catalog())
    keyword_chars = sum(
        len(keyword) for keyword in catalog.index().keywords()
    )
    assert catalog_chars < 1500, catalog_chars
    # 把关键词拼进 prompt 会让体积翻好几倍（实测 6.0×），这里只要求目录明显更小
    assert catalog_chars * 2 < catalog_chars + keyword_chars


def test_index_round_trip() -> None:
    catalog = TagCatalog.get()
    index = catalog.index()
    assert index.get("上菜慢") is not None
    assert index.get("上菜慢").polarity == "负向"
    assert index.get("不存在的标签") is None
    assert "好吃美味" in index
    assert "不存在的标签" not in index
    # 关键词检索：原文命中关键词 → 候选标签（按 detail 唯一）
    hits = index.search_keyword("上菜慢，等很久")
    assert any(detail.detail == "上菜慢" for detail in hits)
    # 子串匹配是字面量匹配，「上菜太慢」不含关键词「上菜慢」——这不是缺陷，
    # 而是 keywords 只做召回校验（真正判定靠 LLM 语义），单测据此固定当前行为。
    assert index.search_keyword("上菜太慢了") == []
    assert index.search_keyword("") == []


def test_catalog_payload_shape() -> None:
    payload = TagCatalog.get().catalog_payload()
    assert payload["catalog_version"] == "1203"
    assert payload["content_sha1"]
    assert payload["stats"]["dimensions"] == 7
    assert payload["stats"]["categories"] == 24
    assert payload["stats"]["details"] == 54
    assert len(payload["dimensions"]) == 7
    first_detail = payload["dimensions"][0]["categories"][0]["details"][0]
    assert set(first_detail) == {
        "detail_code",
        "detail",
        "polarity",
        "keywords",
        "examples",
    }
    # JSON 可序列化（路由层直接下发）
    json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------- mtime 热重载


def test_mtime_change_triggers_reload(workdir: Path, minimal_payload) -> None:
    target = workdir / "catalog.json"
    target.write_text(json.dumps(minimal_payload, ensure_ascii=False), encoding="utf-8")

    first = TagCatalog.get(target)
    assert first.detail_count == 2
    assert TagCatalog.get(target) is first, "mtime 未变时必须复用快照"

    # 改内容 + 推进 mtime（同秒内写入在粗粒度文件系统上可能 mtime 不变）
    updated = json.loads(json.dumps(minimal_payload, ensure_ascii=False))
    updated["dimensions"][0]["categories"][0]["details"][0]["detail"] = "好吃到爆"
    updated["meta"]["content_sha1"] = "b" * 40
    target.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
    stat = target.stat()
    import os

    os.utime(target, (stat.st_atime, stat.st_mtime + 1))

    second = TagCatalog.get(target)
    assert second is not first
    assert second.index().get("好吃到爆") is not None
    assert second.content_sha1 == "b" * 40


def test_missing_file_raises_catalog_error(workdir: Path) -> None:
    with pytest.raises(CatalogError, match="不存在"):
        TagCatalog.load(workdir / "nope.json")


def test_invalid_json_raises_catalog_error(workdir: Path) -> None:
    target = workdir / "broken.json"
    target.write_text("{not json", encoding="utf-8")
    with pytest.raises(CatalogError, match="不是合法 JSON"):
        TagCatalog.load(target)


# ---------------------------------------------------------------- 校验失败即报错


def _mutate(payload: dict[str, Any], mutator) -> dict[str, Any]:
    clone = json.loads(json.dumps(payload, ensure_ascii=False))
    mutator(clone)
    return clone


def _first_detail(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["dimensions"][0]["categories"][0]["details"][0]


@pytest.mark.parametrize(
    ("mutator", "expected"),
    [
        (lambda p: p.pop("meta"), "缺少 meta"),
        (lambda p: p.__setitem__("dimensions", []), "dimensions 必须是非空数组"),
        (lambda p: p["meta"].__setitem__("version", ""), "version 为空"),
        (lambda p: p["meta"].__setitem__("content_sha1", ""), "content_sha1 为空"),
        (lambda p: _first_detail(p).__setitem__("polarity", "中性"), "polarity 只能是"),
        (lambda p: _first_detail(p).__setitem__("detail", ""), "detail 为空或非字符串"),
        (lambda p: _first_detail(p).__setitem__("detail_code", ""), "detail_code 为空"),
        (lambda p: _first_detail(p).__setitem__("keywords", "好吃"), "keywords 必须是数组"),
        (lambda p: _first_detail(p).__setitem__("examples", ["a", 1]), "含非字符串元素"),
        (lambda p: p["dimensions"][0].__setitem__("dimension", ""), "dimension 为空"),
        (lambda p: p["dimensions"][0].__setitem__("categories", []), "categories 必须是非空数组"),
        (
            lambda p: p["dimensions"][0]["categories"][0].__setitem__("details", []),
            "details 必须是非空数组",
        ),
    ],
)
def test_invalid_payload_raises_catalog_error(minimal_payload, mutator, expected: str) -> None:
    payload = _mutate(minimal_payload, mutator)
    with pytest.raises(CatalogError, match=expected):
        TagCatalog.from_payload(payload)


def test_duplicate_detail_name_is_rejected(minimal_payload) -> None:
    payload = _mutate(
        minimal_payload,
        lambda p: p["dimensions"][1]["categories"][0]["details"][0].__setitem__(
            "detail", "好吃美味"
        ),
    )
    with pytest.raises(CatalogError, match="必须全局唯一"):
        TagCatalog.from_payload(payload)


def test_duplicate_detail_code_is_rejected(minimal_payload) -> None:
    payload = _mutate(
        minimal_payload,
        lambda p: p["dimensions"][1]["categories"][0]["details"][0].__setitem__(
            "detail_code", "T001"
        ),
    )
    with pytest.raises(CatalogError, match="detail_code 'T001' 重复"):
        TagCatalog.from_payload(payload)


def test_non_object_payload_is_rejected() -> None:
    with pytest.raises(CatalogError, match="顶层必须是 object"):
        TagCatalog.from_payload([])


def test_empty_arrays_are_allowed(minimal_payload) -> None:
    """`keywords`/`examples` 为空是合法的（部分明细确实没有例句）。"""
    catalog = TagCatalog.from_payload(minimal_payload)
    assert catalog.detail("上菜慢").keywords == ()
    assert catalog.detail("上菜慢").examples == ()


def test_keywords_are_only_used_for_recall_not_prompt(minimal_payload) -> None:
    """关键词只出现在 index 里，prompt_catalog 只给四列。"""
    catalog = TagCatalog.from_payload(minimal_payload)
    assert "好吃" in catalog.index().keywords()
    assert "好吃\n" not in catalog.prompt_catalog()
    assert "味道很好" not in catalog.prompt_catalog()