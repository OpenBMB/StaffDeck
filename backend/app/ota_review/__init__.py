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

__all__ = [
    "FEATURE_KEY",
    "POLARITY_NEGATIVE",
    "POLARITY_NEUTRAL",
    "POLARITY_POSITIVE",
    "POLARITY_VALUES",
    "TAGGER_VERSION",
]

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