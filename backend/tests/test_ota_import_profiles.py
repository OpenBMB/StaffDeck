"""T13 验收测试：profile 加载/识别/评分解析/表模型/配置安全。

全部用例只碰内存 SQLite 与临时 JSON 文件；**不连接生产 PG**，
也不依赖 `app.db.engine`（见 `test_profile_loading_never_touches_database`）。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import func, inspect, select
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app.config import Settings
from app.db.models import FeatureLLMUsage, OtaReviewImportJob, OtaReviewImportRow
from app.ota_review import import_profiles as profiles_module
from app.ota_review.import_profiles import (
    DEFAULT_CONFIG_PATH,
    MANUAL_PROFILE_ID,
    get_registry,
    match_profile,
    normalize_header,
    parse_score,
)
from app.ota_review.import_schemas import (
    ERR_IMPORT_COLUMN_MAP_INVALID,
    ERR_IMPORT_PROFILE_NOT_MATCHED,
    SCORE_PARSERS,
    OtaReviewImportColumnMap,
)
from app.ota_review.model_profile import OtaReviewError

REPO_ROOT = Path(__file__).resolve().parents[2]
INTEGRATIONS_EXAMPLE = REPO_ROOT / "backend" / "config" / "integrations.example.json"

# 两份样本 Excel 的真实表头（PRD v2 §5.1），顺序即原表列序。
MEITUAN_HEADERS: list[str] = [
    "评价ID",
    "省份",
    "城市",
    "评价来源",
    "用户昵称",
    "写评用户身份",
    "评分",
    "评价",
    "门店",
    "评价时间",
    "评价展示平台",
    "商家回应",
    "回应&盖楼内容",
]
DOUYIN_HEADERS: list[str] = [
    "门店名称",
    "门店ID",
    "门店备注名",
    "门店所在省份",
    "门店所在城市",
    "门店所在区域",
    "用户昵称",
    "用户等级",
    "评价时间",
    "推荐等级",
    "文本内容",
    "图片内容",
    "视频内容",
    "是否为消费后评价",
    "评价来源",
    "商品ID",
    "消费商品",
    "商家是否回复",
    "商家回复内容",
    "商家回复时间",
]


# ---------------------------------------------------------------- ① 内容识别

def test_two_sample_headers_match_their_own_profiles() -> None:
    meituan = match_profile(MEITUAN_HEADERS)
    douyin = match_profile(DOUYIN_HEADERS)

    assert meituan.profile["id"] == "meituan-dianping-v1"
    assert meituan.profile["name"] == "美团-大众点评"
    assert douyin.profile["id"] == "douyin-v1"
    assert douyin.profile["name"] == "抖音点评"
    assert meituan.missing_headers == [] and douyin.missing_headers == []


def test_swapped_filenames_still_match_content() -> None:
    """文件名故意互换：识别只由表头决定，不读文件名 / sheet 名。"""

    spoofed = {
        "抖音点评导出.xlsx": MEITUAN_HEADERS,
        "美团-大众点评导出.xlsx": DOUYIN_HEADERS,
    }
    expected = {
        "抖音点评导出.xlsx": "meituan-dianping-v1",
        "美团-大众点评导出.xlsx": "douyin-v1",
    }
    for filename, headers in spoofed.items():
        assert match_profile(headers).profile["id"] == expected[filename]


def test_swapped_sheet_name_hints_still_match_content(tmp_path: Path) -> None:
    """连配置里的 sheet_name_hint 都对调，仍然只靠表头命中。"""

    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    for profile in payload["profiles"]:
        profile["sheet_name_hint"] = "同一个sheet"
    path = tmp_path / "swapped.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    registry = get_registry(str(path))
    assert registry.match(MEITUAN_HEADERS).profile["id"] == "meituan-dianping-v1"
    assert registry.match(DOUYIN_HEADERS).profile["id"] == "douyin-v1"


def test_header_normalization_nfkc_and_whitespace() -> None:
    assert normalize_header("　评价 （必填）") == "评价(必填)"
    assert normalize_header("５星") == "5星"
    assert normalize_header(None) == ""

    # 全角 + 内部空白的表头也能命中原 profile，且 column_map 保留原字符串。
    headers = [h.replace("评价", "　评 价　") if h == "评价" else h for h in MEITUAN_HEADERS]
    matched = match_profile(headers)
    assert matched.profile["id"] == "meituan-dianping-v1"
    assert "评 价" in matched.column_map["content"]


def test_column_map_resolves_original_headers_and_multi_reply() -> None:
    meituan = match_profile(MEITUAN_HEADERS)
    assert meituan.column_map["content"] == "评价"
    assert meituan.column_map["rating"] == "评分"
    assert meituan.column_map["store"] == "门店"
    assert meituan.column_map["reply"] == ["商家回应", "回应&盖楼内容"]

    douyin = match_profile(DOUYIN_HEADERS)
    assert douyin.column_map["content"] == "文本内容"
    assert douyin.column_map["rating"] == "推荐等级"
    assert douyin.column_map["reply"] == ["商家是否回复", "商家回复内容", "商家回复时间"]


def test_optional_header_count_breaks_tie(tmp_path: Path) -> None:
    """required 全中时，命中 optional 更多者胜出（平局按注册表顺序）。"""

    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    twin = copy.deepcopy(payload["profiles"][0])
    twin["id"] = "meituan-tie-v1"
    twin["name"] = "美团-测试平局"
    payload["profiles"].append(twin)
    path = tmp_path / "tie.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    # 原 profile 与平局副本命中同样多的 optional → 注册表顺序在前。
    assert get_registry(str(path)).match(MEITUAN_HEADERS).profile["id"] == "meituan-dianping-v1"


# ---------------------------------------------------------------- ② 三档评分

@pytest.mark.parametrize(
    ("raw", "parser", "expected"),
    [
        ("5.0", "float_0_5", 5.0),
        (5, "float_0_5", 5.0),
        ("4.5", "float_0_5", 4.5),
        ("5星", "star_cn_1_5", 5.0),
        ("５星", "star_cn_1_5", 5.0),
        ("五星", "star_cn_1_5", 5.0),
        ("★★★★★", "star_cn_1_5", 5.0),
        ("5", "star_cn_1_5", 5.0),
    ],
)
def test_score_positive_cases(raw: object, parser: str, expected: float) -> None:
    value, warning = parse_score(raw, parser)
    assert value == expected
    assert warning is None


@pytest.mark.parametrize(
    ("raw", "parser"),
    [
        ("不知道", "float_0_5"),
        ("", "float_0_5"),
        (None, "star_cn_1_5"),
        ("6星", "star_cn_1_5"),
        ("0星", "star_cn_1_5"),
        ("5.0", "none"),
    ],
)
def test_score_invalid_is_non_fatal(raw: object, parser: str) -> None:
    value, warning = parse_score(raw, parser)
    if parser == "none":
        assert value is None and warning is None
    else:
        assert value is None
        assert warning is not None and "已归一为 null" in warning


def test_unknown_parser_rejected() -> None:
    with pytest.raises(ValueError, match="未知的评分解析器"):
        parse_score("5", "unknown-parser")


def test_parser_ids_match_registry() -> None:
    assert SCORE_PARSERS == ("float_0_5", "star_cn_1_5", "none")
    for profile in get_registry().profiles:
        assert profile["score_parser"] in SCORE_PARSERS


# ---------------------------------------------------------------- ③ 缺表头

def test_missing_content_header_raises_with_missing_name() -> None:
    headers = [item for item in DOUYIN_HEADERS if item != "文本内容"]
    with pytest.raises(OtaReviewError) as caught:
        match_profile(headers)

    assert caught.value.status_code == 400
    assert caught.value.code == ERR_IMPORT_PROFILE_NOT_MATCHED
    assert "文本内容" in caught.value.message
    assert "未匹配到必需表头" in caught.value.message


def test_manual_column_map_override() -> None:
    override = OtaReviewImportColumnMap(
        content="测评正文", rating="星级", score_parser="float_0_5"
    )
    matched = match_profile(["测评正文", "星级"], override)
    assert matched.profile["id"] == MANUAL_PROFILE_ID
    assert matched.profile["score_parser"] == "float_0_5"
    assert matched.column_map["content"] == "测评正文"
    assert matched.column_map["rating"] == "星级"

    bad = OtaReviewImportColumnMap(content="不存在的列")
    with pytest.raises(OtaReviewError) as caught:
        match_profile(["测评正文"], bad)
    assert caught.value.code == ERR_IMPORT_COLUMN_MAP_INVALID
    assert "不存在的列" in caught.value.message


# ---------------------------------------------------------------- 加载 / 校验 / 热重载

def test_registry_defines_two_complete_profiles() -> None:
    registry = get_registry()
    assert registry.version == "1"
    profiles = registry.profiles
    assert [p["id"] for p in profiles] == ["meituan-dianping-v1", "douyin-v1"]
    assert len(profiles[0]["optional_headers"]) == 10
    assert len(profiles[1]["optional_headers"]) == 17
    assert registry.get_profile("douyin-v1")["channel"] == "抖音"


def test_registry_mtime_hot_reload(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    registry = get_registry(str(path))
    assert len(registry.profiles) == 2

    payload["profiles"].append({**copy.deepcopy(payload["profiles"][0]), "id": "third-v1"})
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    stat_result = path.stat()
    os.utime(path, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000))

    assert len(get_registry(str(path)).profiles) == 3


def test_invalid_registry_rejected_on_load(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["profiles"][1]["id"] = payload["profiles"][0]["id"]  # 重复 id
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(OtaReviewError) as caught:
        get_registry(str(path))
    assert caught.value.code == "IMPORT_PROFILE_CONFIG_INVALID"


# ---------------------------------------------------------------- ④ 新表可建

def test_new_tables_created_by_create_all_without_altering_existing() -> None:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    inspector = inspect(engine)
    table_names = set(inspector.get_table_names())

    assert {"ota_review_import_jobs", "ota_review_import_rows"} <= table_names
    job_columns = {column["name"] for column in inspector.get_columns("ota_review_import_jobs")}
    assert {
        "id",
        "tenant_id",
        "user_id",
        "filename",
        "source_sha256",
        "status",
        "stage",
        "progress",
        "total_rows",
        "succeeded_rows",
        "failed_rows",
        "synced_rows",
        "sync_status",
        "error",
        "metadata_json",
        "created_at",
        "started_at",
        "finished_at",
        "updated_at",
    } == job_columns
    job_indexes = {item["name"] for item in inspector.get_indexes("ota_review_import_jobs")}
    assert {
        "ix_ota_review_import_jobs_tenant_created",
        "ix_ota_review_import_jobs_tenant_status_created",
    } <= job_indexes

    row_columns = inspector.get_columns("ota_review_import_rows")
    assert {column["name"] for column in row_columns if column["primary_key"]} == {
        "job_id",
        "row_index",
    }
    row_indexes = {item["name"] for item in inspector.get_indexes("ota_review_import_rows")}
    assert {
        "ix_ota_review_import_rows_tenant_job_analysis",
        "ix_ota_review_import_rows_job_sync",
    } <= row_indexes

    with Session(engine) as db:
        job = OtaReviewImportJob(tenant_id="tenant-a", filename="sample.xlsx")
        db.add(job)
        db.commit()
        db.refresh(job)
        assert job.id.startswith("ojob_")
        assert job.status == "queued" and job.progress == 0.0

        row = OtaReviewImportRow(
            job_id=job.id,
            row_index=1,
            tenant_id="tenant-a",
            excel_row=2,
            source_fields_json={"评价": "味道很好", "评分": "5.0"},
            content="味道很好",
            rating_normalized=5.0,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        assert row.analysis_status == "pending" and row.sync_status == "none"
        assert db.get(OtaReviewImportRow, (job.id, 1)) is not None


def test_config_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.ota_review_import_queue == "ota_review_import"
    assert settings.ota_review_import_job_timeout_seconds == 1800
    assert settings.ota_review_import_max_bytes == 20 * 1024 * 1024
    assert settings.ota_review_import_max_rows == 5000
    assert settings.ota_review_import_max_running_per_tenant == 3
    assert settings.ota_review_integrations_path == ""


# ---------------------------------------------------------------- ⑤⑥ 配置安全

def _check_ignore(relative_path: str) -> int:
    result = subprocess.run(
        ["git", "check-ignore", "-q", relative_path],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    return result.returncode


def test_integrations_template_gitignore_and_no_plaintext_key() -> None:
    assert _check_ignore("backend/config/integrations.json") == 0
    assert _check_ignore("backend/config/integrations.example.json") != 0

    raw = INTEGRATIONS_EXAMPLE.read_text(encoding="utf-8")
    assert "sk-" not in raw
    assert "sd_live_" not in raw
    config = json.loads(raw)
    assert config["hearts"]["api_key"] == "${HEARTS_API_KEY}"


# ---------------------------------------------------------------- ⑦ 测试护栏

def test_profile_loading_never_touches_database() -> None:
    """profile 代码无 DB 依赖；用内存库断言没有任何旁路写入。"""

    source = Path(profiles_module.__file__).read_text(encoding="utf-8")
    assert "app.db.engine" not in source
    assert "from app.db.database import" not in source

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        before = db.exec(select(func.count()).select_from(FeatureLLMUsage)).one()[0]
        assert before == 0

    get_registry()
    match_profile(MEITUAN_HEADERS)
    parse_score("5.0", "float_0_5")

    with Session(engine) as db:
        after = db.exec(select(func.count()).select_from(FeatureLLMUsage)).one()[0]
        assert after == 0
