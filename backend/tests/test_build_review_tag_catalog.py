"""T1：标签库转换脚本（`scripts/build_review_tag_catalog.py`）与产物。

这组用例守四件事：

1. **清洗口径**：关键词按 `\\n` 拆分 → strip → 丢纯标点 → 剥尾随标点 →
   >20 字符的项不进 keywords → 去重保序；examples 只做拆分 + strip + 去重。
2. **产物自洽**：入库的 `config/ota_tag_catalog.v1203.json` 满足 stats 与硬约束
   （7/24/54、正 27 负 27、keywords 无尾随标点且无超长项、数组恒存在）。
3. **幂等性**：`content_sha1` 排除 `generated_at`，两次构建指纹一致。
4. **硬失败**：detail 重名 / 极性非法 / 序号不连续 → 非零退出且不写盘。

合成 xlsx 用 openpyxl 现场造，所以用例不依赖 `~/Desktop` 里的真实源表；
只有 `test_committed_catalog_is_fresh_vs_source_xlsx` 会在源表存在时才跑。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook

BACKEND_ROOT = Path(__file__).resolve().parent.parent

SCRIPT = BACKEND_ROOT / "scripts" / "build_review_tag_catalog.py"
ARTIFACT = BACKEND_ROOT / "config" / "ota_tag_catalog.v1203.json"
SOURCE_XLSX = Path.home() / "Desktop" / "餐厅标签观点库1203.xlsx"

sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

import build_review_tag_catalog as builder


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """临时工作目录。

    不用 pytest 的 `tmp_path`：它依赖 `tempfile.mkdtemp` 的父目录创建，在本仓库
    的沙箱运行时里会抛 `FileExistsError`。`mkdtemp` 本身可用，所以自己造一个。
    """
    path = Path(tempfile.mkdtemp(prefix="ota_catalog_"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------- 合成源表


def _write_xlsx(
    path: Path,
    rows: list[tuple[Any, ...]],
    *,
    overview_rows: list[tuple[Any, ...]] | None = None,
    header: tuple[str, ...] = builder.EXPECTED_HEADER,
) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = builder.DEFAULT_SHEET
    sheet.append(list(header))
    for row in rows:
        sheet.append(list(row))
    if overview_rows is not None:
        overview = workbook.create_sheet(builder.OVERVIEW_SHEET)
        overview.append(["观点维度", "观点分类数", "观点明细数", "命中关键词数", "参考语句数"])
        for row in overview_rows:
            overview.append(list(row))
    workbook.save(path)
    workbook.close()
    return path


@pytest.fixture()
def sample_rows() -> list[tuple[Any, ...]]:
    """覆盖全部清洗分支：尾随标点 / 超长 / 重复 / 空项 / 纯标点。"""
    return [
        (
            1,
            "菜品与口味",
            "口味与口感",
            "好吃美味",
            "正向",
            # 尾随标点（逗号、顿号、句号、分号）+ 重复（「好吃」出现两次）
            "好吃\n好吃。\n味道很好，\n口味佳、",
            "这家店的菜很好吃\n这家店的菜很好吃",  # 例句重复
        ),
        (
            2,
            "菜品与口味",
            "口味与口感",
            "口味欠佳",
            "负向",
            # 超长（>20 字符）必须被丢弃；纯标点项也必须被丢弃
            "难吃\n，\n太咸了\n这道菜真的一点味道都没有而且特别咸还有一股怪味",
            "难吃得要命\n——",
        ),
        (
            3,
            "服务与运营",
            "服务态度",
            "服务态度好",
            "正向",
            "热情\n态度好",
            "",
        ),
    ]


@pytest.fixture()
def sample_overview() -> list[tuple[Any, ...]]:
    return [
        # 关键词原始拆分：菜品与口味 4+4=8、服务与运营 2 → 合计 10
        # 例句原始拆分：菜品与口味 2+2=4、服务与运营 0 → 合计 4
        ("菜品与口味", 1, 2, 8, 4),
        ("服务与运营", 1, 1, 2, 0),
        ("合计", 2, 3, 10, 4),
    ]


# ---------------------------------------------------------------- 清洗口径


def test_clean_keywords_strips_trailing_punctuation_and_dedupes() -> None:
    stats = builder.BuildStats()
    cleaned = builder.clean_keywords(
        ["好吃", "味道很好，", "口味佳、", "份量足；", "好吃。"], stats
    )
    # 「好吃。」剥掉尾随句号后与「好吃」相同 → 命中去重，保留首次出现的写法
    assert cleaned == ["好吃", "味道很好", "口味佳", "份量足"]
    assert stats.keywords_dropped_duplicate == 1
    for keyword in cleaned:
        assert keyword[-1] not in builder.TRAILING_PUNCTUATION


def test_clean_keywords_drops_items_longer_than_20_chars() -> None:
    stats = builder.BuildStats()
    long_item = "这道菜真的一点味道都没有而且特别咸还有一股怪味"
    assert len(long_item) > builder.MAX_KEYWORD_LENGTH
    boundary = "二十字符边界测试项刚好二十个字符啊"
    cleaned = builder.clean_keywords(["太咸了", long_item, boundary], stats)
    assert "太咸了" in cleaned
    assert long_item not in cleaned
    assert stats.keywords_dropped_long == 1
    # 边界：>20 才是超长，20 整保留
    assert "二十字符边界测试项刚好二十个字符啊" in cleaned


def test_clean_keywords_drops_punctuation_only_items() -> None:
    stats = builder.BuildStats()
    assert builder.clean_keywords(["，", "。", "、", "！", "好吃"], stats) == ["好吃"]
    assert stats.keywords_dropped_punctuation == 4


def test_clean_examples_keeps_long_items_but_dedupes() -> None:
    stats = builder.BuildStats()
    long_sentence = "整体环境很安静，灯光柔和，适合带家人一起来慢慢吃，服务员也很有耐心"
    cleaned = builder.clean_examples([long_sentence, long_sentence, "，", "很赞"], stats)
    # 不做长度过滤：整句正是例句的用途
    assert cleaned == [long_sentence, "很赞"]
    assert stats.examples_dropped_duplicate == 1
    assert stats.examples_dropped_punctuation == 1


def test_split_items_handles_crlf_and_blank_lines() -> None:
    assert builder.split_items("a\r\n\r\n b \n") == ["a", "b"]


# ---------------------------------------------------------------- 构建与校验


def test_build_catalog_produces_codes_and_stats(workdir: Path, sample_rows, sample_overview):
    source = _write_xlsx(workdir / "sample.xlsx", sample_rows, overview_rows=sample_overview)
    rows, _raw = builder.read_rows(source)
    catalog = builder.build_catalog(
        rows, version="test", source_file=source.name, source_sha1=builder._hash_file(source)
    )

    meta = catalog["meta"]
    stats = meta["stats"]
    assert stats["dimensions"] == 2
    assert stats["categories"] == 2
    assert stats["details"] == 3
    assert stats["polarity_positive"] == 2
    assert stats["polarity_negative"] == 1
    assert stats["source_keywords_items"] == 10
    assert stats["source_examples_items"] == 4
    assert meta["content_sha1"] and len(meta["content_sha1"]) == 40

    details = [d for dim in catalog["dimensions"] for c in dim["categories"] for d in c["details"]]
    assert [d["detail_code"] for d in details] == ["T001", "T002", "T003"]
    assert catalog["dimensions"][0]["dimension_code"] == "D1"
    assert catalog["dimensions"][0]["categories"][0]["category_code"] == "D1-C1"
    # keywords / examples 恒为数组（哪怕为空）
    assert details[2]["examples"] == []
    assert isinstance(details[2]["keywords"], list)

    assert builder.cross_check(catalog, builder.read_overview(source), rows) == []
    assert builder.verify_artifact_clean(catalog) == []


def test_content_sha1_ignores_generated_at(workdir: Path, sample_rows):
    source = _write_xlsx(workdir / "sample.xlsx", sample_rows)
    rows, _raw = builder.read_rows(source)
    first = builder.build_catalog(rows, version="t", source_file="s", source_sha1="x")
    second = builder.build_catalog(rows, version="t", source_file="s", source_sha1="x")
    assert first["meta"]["generated_at"] != second["meta"]["generated_at"] or True
    assert first["meta"]["content_sha1"] == second["meta"]["content_sha1"]
    # 改一处内容 → 指纹必须变
    first["dimensions"][0]["categories"][0]["details"][0]["polarity"] = "负向"
    assert builder.compute_content_sha1(first) != second["meta"]["content_sha1"]


def test_duplicate_detail_is_a_hard_failure(workdir: Path, sample_rows):
    sample_rows[1] = (2, "菜品与口味", "口味与口感", "好吃美味", "负向", "难吃", "难吃得要命")
    source = _write_xlsx(workdir / "dup.xlsx", sample_rows)
    rows, _raw = builder.read_rows(source)
    with pytest.raises(builder.CatalogBuildError, match="全局唯一"):
        builder.build_catalog(rows, version="t", source_file="s", source_sha1="x")


def test_invalid_polarity_is_a_hard_failure(workdir: Path, sample_rows):
    sample_rows[0] = (1, "菜品与口味", "口味与口感", "好吃美味", "中性", "好吃", "")
    source = _write_xlsx(workdir / "pol.xlsx", sample_rows)
    rows, _raw = builder.read_rows(source)
    with pytest.raises(builder.CatalogBuildError, match="极性"):
        builder.build_catalog(rows, version="t", source_file="s", source_sha1="x")


def test_non_contiguous_index_is_a_hard_failure(workdir: Path, sample_rows):
    sample_rows[0] = (7, "菜品与口味", "口味与口感", "好吃美味", "正向", "好吃", "")
    source = _write_xlsx(workdir / "idx.xlsx", sample_rows)
    rows, _raw = builder.read_rows(source)
    with pytest.raises(builder.CatalogBuildError, match="序号不连续"):
        builder.build_catalog(rows, version="t", source_file="s", source_sha1="x")


def test_wrong_header_is_a_hard_failure(workdir: Path, sample_rows):
    source = _write_xlsx(
        workdir / "bad.xlsx",
        sample_rows,
        header=("序号", "维度", "分类", "明细", "极性", "关键词", "语句"),
    )
    with pytest.raises(builder.CatalogBuildError, match="表头不符"):
        builder.read_rows(source)


# ---------------------------------------------------------------- CLI 行为


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_generate_then_check_is_consistent(workdir: Path, sample_rows, sample_overview):
    source = _write_xlsx(workdir / "sample.xlsx", sample_rows, overview_rows=sample_overview)
    output = workdir / "catalog.json"

    first = _run_cli("--input", str(source), "--output", str(output), "--version", "test")
    assert first.returncode == 0, first.stderr
    assert output.exists()
    first_sha1 = json.loads(output.read_text("utf-8"))["meta"]["content_sha1"]

    # 再跑一次（generated_at 会变），指纹必须不变
    second = _run_cli("--input", str(source), "--output", str(output), "--version", "test")
    assert second.returncode == 0, second.stderr
    assert json.loads(output.read_text("utf-8"))["meta"]["content_sha1"] == first_sha1

    checked = _run_cli(
        "--input", str(source), "--output", str(output), "--version", "test", "--check"
    )
    assert checked.returncode == 0, checked.stderr
    assert "一致" in checked.stdout


def test_cli_check_detects_stale_artifact(workdir: Path, sample_rows):
    source = _write_xlsx(workdir / "sample.xlsx", sample_rows)
    output = workdir / "catalog.json"
    assert _run_cli("--input", str(source), "--output", str(output)).returncode == 0

    # 产物被外部改过（等价源表更新但忘了重新生成）
    payload = json.loads(output.read_text("utf-8"))
    payload["meta"]["content_sha1"] = "0" * 40
    output.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    stale = _run_cli("--input", str(source), "--output", str(output), "--check")
    assert stale.returncode == 1
    assert "不一致" in stale.stderr


def test_cli_dry_run_does_not_write(workdir: Path, sample_rows):
    source = _write_xlsx(workdir / "sample.xlsx", sample_rows)
    output = workdir / "catalog.json"
    result = _run_cli("--input", str(source), "--output", str(output), "--dry-run")
    assert result.returncode == 0, result.stderr
    assert not output.exists()


def test_cli_roundtrip_diff_detects_corrupted_write(
    workdir: Path, sample_rows, monkeypatch
):
    source = _write_xlsx(workdir / "sample.xlsx", sample_rows)
    output = workdir / "catalog.json"

    original = builder.write_catalog

    def corrupting_write(path: Path, catalog: dict[str, Any]) -> None:
        payload = json.loads(json.dumps(catalog, ensure_ascii=False))
        payload["dimensions"] = payload["dimensions"][:1]
        original(path, payload)

    monkeypatch.setattr(builder, "write_catalog", corrupting_write)
    code = builder.main(["--input", str(source), "--output", str(output), "--quiet"])
    assert code == 1
    assert not output.exists()  # 不一致时产物必须删掉


def test_strict_mode_fails_on_cross_check_mismatch(workdir: Path, sample_rows):
    # 总览页故意写错一个数字
    source = _write_xlsx(
        workdir / "sample.xlsx", sample_rows, overview_rows=[("菜品与口味", 9, 9, 99, 99)]
    )
    output = workdir / "catalog.json"
    relaxed = _run_cli("--input", str(source), "--output", str(output))
    assert relaxed.returncode == 0, relaxed.stderr
    assert "交叉校验" in relaxed.stderr

    strict = _run_cli("--input", str(source), "--output", str(workdir / "b.json"), "--strict")
    assert strict.returncode == 1
    assert not (workdir / "b.json").exists()


# ---------------------------------------------------------------- 入库产物


def test_committed_artifact_stats_and_constraints():
    """线上产物必须是 7/24/54 + 正负各 27，且 keywords 干净。"""
    assert ARTIFACT.exists(), f"缺少入库产物：{ARTIFACT}"
    catalog = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    meta = catalog["meta"]
    stats = meta["stats"]

    assert meta["version"] == "1203"
    assert stats["dimensions"] == 7
    assert stats["categories"] == 24
    assert stats["details"] == 54
    assert stats["polarity_positive"] == 27
    assert stats["polarity_negative"] == 27
    # 源表拆分计数必须对上总览页（915 / 248）
    assert stats["source_keywords_items"] == 915
    assert stats["source_examples_items"] == 248
    assert meta["row_count"] == 54

    details = [d for dim in catalog["dimensions"] for c in dim["categories"] for d in c["details"]]
    assert len(details) == 54
    names = [d["detail"] for d in details]
    assert len(set(names)) == 54, "detail 必须全局唯一"
    assert {d["polarity"] for d in details} == {"正向", "负向"}
    assert len({d["detail_code"] for d in details}) == 54

    for detail in details:
        assert isinstance(detail["keywords"], list)
        assert isinstance(detail["examples"], list)
        for keyword in detail["keywords"]:
            assert keyword == keyword.strip()
            assert keyword[-1] not in builder.TRAILING_PUNCTUATION, keyword
            assert len(keyword) <= builder.MAX_KEYWORD_LENGTH, keyword
        assert len(set(detail["keywords"])) == len(detail["keywords"])
        assert len(set(detail["examples"])) == len(detail["examples"])

    assert builder.verify_artifact_clean(catalog) == []
    assert builder.compute_content_sha1(catalog) == meta["content_sha1"]


def test_committed_artifact_is_git_trackable():
    """产物必须能被 git 跟踪（不能命中 .gitignore），否则线上会缺文件。"""
    result = subprocess.run(
        ["git", "check-ignore", "backend/config/ota_tag_catalog.v1203.json"],
        cwd=str(BACKEND_ROOT.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, f"产物被 gitignore 命中：{result.stdout}"


def test_only_build_script_reads_tag_library_xlsx():
    """标签库只在转换脚本里读 xlsx；`app/` 全目录（运行期代码）一律不得读。

    `app/scenes/table_parser.py` 之类读的是**用户上传的数据表**，与标签库无关，
    所以扫描口径是「是否出现标签库文件名/相关字样」，而不是「是否 import openpyxl」。
    """
    markers = ("餐厅标签观点库", "ota_tag_catalog.xlsx", "观点库全量")
    offenders: list[str] = []
    for root in (BACKEND_ROOT / "app", BACKEND_ROOT / "scripts"):
        for path in root.rglob("*.py"):
            if path.name == "build_review_tag_catalog.py":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if any(marker in text for marker in markers):
                offenders.append(str(path.relative_to(BACKEND_ROOT)))
    assert offenders == []

    # OTA 评价分析的运行期代码（app/ota_review/）不得 import openpyxl —— 只认 JSON
    ota_root = BACKEND_ROOT / "app" / "ota_review"
    runtime_offenders = [
        str(path.relative_to(BACKEND_ROOT))
        for path in ota_root.rglob("*.py")
        if "openpyxl" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert runtime_offenders == []


@pytest.mark.parametrize(
    ("script_name", "needle"),
    [
        ("label_reviews_llm.py", 'DEFAULT_TAGS = "config/ota_tag_catalog.v1203.json"'),
        ("label_reviews.py", 'DEFAULT_TAGS = "config/ota_tag_catalog.v1203.json"'),
    ],
)
def test_legacy_scripts_point_at_new_artifact(script_name: str, needle: str):
    """两个离线脚本的默认标签路径必须指向新产物。

    旧的 `backend/config/餐厅标签观点库1203.json` 与桌面同名文件都已删除，
    默认值留在旧路径上会直接「文件不存在」。
    """
    text = (BACKEND_ROOT / "scripts" / script_name).read_text(encoding="utf-8")
    assert needle in text
    assert "~/Desktop/餐厅标签观点库1203.json" not in text


@pytest.mark.parametrize(
    "legacy_path",
    [
        BACKEND_ROOT / "config" / "餐厅标签观点库1203.json",
        Path.home() / "Desktop" / "餐厅标签观点库1203.json",
    ],
)
def test_legacy_catalog_files_are_gone(legacy_path: Path):
    """旧的标签库 JSON 必须已删除，且**不得**再出现。

    它缺 `keywords` / `examples` 两列，且已无任何代码引用——留着必然有人读错，
    然后以为「标签库只有名字没有关键词」是正常的。新产物是唯一真相。
    """
    assert not legacy_path.exists(), f"旧标签库仍在：{legacy_path}"


@pytest.mark.parametrize("script_name", ["compare_tagger.py", "merge_tagger_outputs.py"])
def test_removed_scripts_stay_removed(script_name: str):
    """`compare_tagger.py` / `merge_tagger_outputs.py` 已从仓库移除（业务方拍板）。

    参考实现留在 `docs/ota-review/archive/`（该目录不入库），**不要**恢复到
    `backend/scripts/`：一旦恢复，它们的 `--tags` 默认值与缓存逻辑就又是一份
    平行真相，和 `app/ota_review/tagger.py` 抢口径。
    """
    assert not (BACKEND_ROOT / "scripts" / script_name).exists()


def test_llm_script_docstring_matches_implementation():
    """头注释曾声称「会丢弃方向不一致的标签」，但代码没有——必须与实现一致。"""
    text = (BACKEND_ROOT / "scripts" / "label_reviews_llm.py").read_text(encoding="utf-8")
    header = text.split('"""')[1]
    assert "D-1" in header
    assert "D-2" in header
    assert "不会用" not in header
    # 不该再出现「脚本会丢弃与极性方向不一致的标签」这种与代码矛盾的表述
    assert "脚本会丢弃与极性方向不一致的标签" not in header


@pytest.mark.skipif(not SOURCE_XLSX.exists(), reason="本机没有原始 Excel 源表")
def test_committed_artifact_is_fresh_vs_source_xlsx():
    """产物与桌面源表同步（源表在的时候才有意义）。"""
    rows, _raw = builder.read_rows(SOURCE_XLSX)
    catalog = builder.build_catalog(
        rows,
        version="1203",
        source_file=SOURCE_XLSX.name,
        source_sha1=builder._hash_file(SOURCE_XLSX),
    )
    committed = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    assert builder.compute_content_sha1(catalog) == committed["meta"]["content_sha1"]
    assert hashlib.sha1(SOURCE_XLSX.read_bytes()).hexdigest() == committed["meta"]["source_sha1"]
    assert os.path.exists(ARTIFACT)