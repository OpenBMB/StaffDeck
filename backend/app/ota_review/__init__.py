"""OTA 渠道评价分析（`ota-review`）：标签库、功能模型、打标流水线。

本包是「OTA 渠道评价分析」Agent 的唯一后端实现。分四层，职责严格不跨：

* `catalog`  —— 标签库加载 / 校验 / mtime 热重载 / 三个物理隔离的 prompt 入口
* `model_profile` —— 功能级模型配置（`backend/config/model_profiles.json` 是唯一真相）
* `schemas`  —— Pydantic 请求响应模型（对外契约）
* `tagger`   —— 单条打标流水线 + 确定性后处理 + 批量并发

业务口径（极性三值、含负面即负向、中性标签必空、极性↔标签解耦、单条 ≤6 标签、
占位符不调模型）只允许写在 `tagger.py` 的常量与 `prompts/tagger.md` 里，
其他模块不得复述（见 `docs/ota-review/system-design.md` §B.3 第 3 条）。
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "FEATURE_KEY",
    "POLARITY_NEGATIVE",
    "POLARITY_NEUTRAL",
    "POLARITY_POSITIVE",
    "POLARITY_VALUES",
    "TAGGER_VERSION",
    # v2 增量（Excel 导入）：惰性导出，避免 `schemas` → 包根 → `import_profiles`
    # 的循环依赖（v1 的 `schemas.py` 会在包初始化未完成时 import POLARITY_VALUES）。
    "ImportProfileRegistry",
    "OtaReviewImportColumnMap",
    "OtaReviewImportCreateResponse",
    "OtaReviewImportJobDetailResponse",
    "OtaReviewImportJobListResponse",
    "OtaReviewImportJobView",
    "OtaReviewImportProfilesResponse",
    "OtaReviewImportRowView",
    "OtaReviewProfileView",
    "OtaReviewRetryRequest",
    "OtaReviewSyncRequest",
    "OtaReviewSyncResponse",
    "HeartsConfig",
    "ProfileMatch",
    "PushResult",
    "build_idempotency_key",
    "build_payload",
    "get_hearts_config",
    "get_registry",
    "match_profile",
    "normalize_header",
    "parse_score",
    "push_payload",
    "resolve_hearts_url",
    "sync_job",
]

_LAZY_EXPORTS: dict[str, str] = {
    "HeartsConfig": "app.ota_review.hearts_config.HeartsConfig",
    "get_hearts_config": "app.ota_review.hearts_config.get_hearts_config",
    "resolve_hearts_url": "app.ota_review.hearts_config.resolve_hearts_url",
    "PushResult": "app.ota_review.hearts.PushResult",
    "build_payload": "app.ota_review.hearts.build_payload",
    "build_idempotency_key": "app.ota_review.hearts.build_idempotency_key",
    "push_payload": "app.ota_review.hearts.push_payload",
    "sync_job": "app.ota_review.hearts.sync_job",
    "ImportProfileRegistry": "app.ota_review.import_profiles.ImportProfileRegistry",
    "ProfileMatch": "app.ota_review.import_profiles.ProfileMatch",
    "get_registry": "app.ota_review.import_profiles.get_registry",
    "match_profile": "app.ota_review.import_profiles.match_profile",
    "normalize_header": "app.ota_review.import_profiles.normalize_header",
    "parse_score": "app.ota_review.import_profiles.parse_score",
    "OtaReviewImportColumnMap": "app.ota_review.import_schemas.OtaReviewImportColumnMap",
    "OtaReviewImportCreateResponse": "app.ota_review.import_schemas.OtaReviewImportCreateResponse",
    "OtaReviewImportJobDetailResponse": "app.ota_review.import_schemas.OtaReviewImportJobDetailResponse",
    "OtaReviewImportJobListResponse": "app.ota_review.import_schemas.OtaReviewImportJobListResponse",
    "OtaReviewImportJobView": "app.ota_review.import_schemas.OtaReviewImportJobView",
    "OtaReviewImportProfilesResponse": "app.ota_review.import_schemas.OtaReviewImportProfilesResponse",
    "OtaReviewImportRowView": "app.ota_review.import_schemas.OtaReviewImportRowView",
    "OtaReviewProfileView": "app.ota_review.import_schemas.OtaReviewProfileView",
    "OtaReviewRetryRequest": "app.ota_review.import_schemas.OtaReviewRetryRequest",
    "OtaReviewSyncRequest": "app.ota_review.import_schemas.OtaReviewSyncRequest",
    "OtaReviewSyncResponse": "app.ota_review.import_schemas.OtaReviewSyncResponse",
}


def __getattr__(name: str) -> Any:
    """按需加载增量符号，保持 v1 的 `from app.ota_review import POLARITY_*` 零成本。"""

    dotted_path = _LAZY_EXPORTS.get(name)
    if dotted_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, _, attribute = dotted_path.rpartition(".")
    value = getattr(importlib.import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

#: 功能键是一等公民：贯穿配置 `features` key、用量表、API 响应与日志。
FEATURE_KEY = "ota-review"

#: 极性只有三个字面量，模型返回的 `positive/负面` 等在归一化那一步就收敛掉。
POLARITY_POSITIVE = "正向"
POLARITY_NEGATIVE = "负向"
POLARITY_NEUTRAL = "中性"
POLARITY_VALUES: tuple[str, str, str] = (
    POLARITY_POSITIVE,
    POLARITY_NEGATIVE,
    POLARITY_NEUTRAL,
)

#: 改 prompt 或改后处理任何一步都必须升这个版本号，否则缓存会把旧结果喂回来。
TAGGER_VERSION = "llm-v4-polarity-decoupled"