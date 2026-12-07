"""HEARTS 集成配置：独立 JSON、mtime 热重载、api_key 仅环境变量引用。

## 配置落点

`backend/config/integrations.json`（gitignore）是唯一真相，路径取
`settings.ota_review_integrations_path`，留空时回落到同目录默认文件。真实文件
**不入库**，入库的是 `integrations.example.json`；因此「文件不存在」是预期状态，
必须能稳定触发 `HEARTS_NOT_CONFIGURED`（503），而不是服务启动失败。

## 安全约定

* 全局共用一份配置，不进 settings / DB，不放 `model_profiles.json` 的 feature；
* `api_key` 只接受 `${ENV_NAME}` 引用，明文一律拒绝（整份配置视为未配置），
  解析出的明文**不写日志、不进异常、不进响应**；
* 请求级 `url` 覆盖默认关闭（`allow_url_override=false`），打开前是 SSRF 面。

本模块只做「读文件 + 解析 + 判定」，不碰数据库、不发 HTTP。
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.ota_review.import_schemas import (
    ERR_HEARTS_URL_OVERRIDE_DISABLED,
    HEARTS_NOT_CONFIGURED_MESSAGE,
)
from app.ota_review.model_profile import OtaReviewError

#: `backend/` 根目录：配置按它定位，不依赖进程工作目录。
BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_PATH = BACKEND_ROOT / "config" / "integrations.json"

#: 只允许 `${ENV_NAME}`，不允许 `${ENV:-default}` / 明文 / 空串以外的形式。
_ENV_REFERENCE_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

#: 文案只在这里定义一次（不在 schemas 的 4 条 HEARTS 文案之列）。
HEARTS_URL_OVERRIDE_DISABLED_MESSAGE = "当前配置不允许临时指定 HEARTS 系统地址，请联系管理员"

_DEFAULT_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class HeartsConfig:
    """一份已校验的 HEARTS 配置（不含任何可打印的敏感字段元数据）。"""

    enabled: bool = True
    base_url: str = ""
    endpoint: str = ""
    #: `repr=False` 是安全要求：配置对象进日志/异常时绝不带上明文 key。
    api_key: str = field(default="", repr=False)
    timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS
    allow_url_override: bool = False
    description: str = ""

    @classmethod
    def get(cls, config_path: str | Path | None = None) -> HeartsConfig | None:
        """按架构类图的 `get()` 入口：热重载后返回当前配置，未配置返回 None。"""

        return get_hearts_config(config_path)

    def resolve_url(self, override: str | None = None) -> str:
        """按架构类图的实例入口，等价于 `resolve_hearts_url(self, override)`。"""

        return resolve_hearts_url(self, override)


@dataclass(frozen=True)
class _CacheEntry:
    signature: tuple[int, int] | None
    config: HeartsConfig | None


_cache: dict[Path, _CacheEntry] = {}
_cache_lock = threading.RLock()


def _config_path(config_path: str | Path | None) -> Path:
    """显式参数 > settings > 默认路径；`Path.resolve()` 不做存在性校验。"""

    if config_path:
        return Path(config_path).expanduser().resolve()
    configured = str(get_settings().ota_review_integrations_path or "").strip()
    return (Path(configured).expanduser() if configured else DEFAULT_CONFIG_PATH).resolve()


def _signature(path: Path) -> tuple[int, int] | None:
    try:
        stat_result = path.stat()
    except OSError:
        return None
    return (stat_result.st_mtime_ns, stat_result.st_size)


def _not_configured_error() -> OtaReviewError:
    """统一 503：文案来自 `import_schemas`，逐字不改。"""

    return OtaReviewError(503, "HEARTS_NOT_CONFIGURED", HEARTS_NOT_CONFIGURED_MESSAGE)


def _parse_config(payload: dict[str, Any]) -> HeartsConfig | None:
    """把 JSON 解析成配置；未启用 / 缺 url / api_key 明文 → None（未配置）。"""

    hearts = payload.get("hearts")
    if not isinstance(hearts, dict):
        return None
    if not bool(hearts.get("enabled", True)):
        return None

    base_url = str(hearts.get("base_url") or "").strip()
    endpoint = str(hearts.get("endpoint") or "").strip()
    if not base_url or not endpoint:
        return None

    raw_key = str(hearts.get("api_key") or "").strip()
    match = _ENV_REFERENCE_RE.fullmatch(raw_key)
    if raw_key and match is None:
        # 明文 key 绝不参与同步链路；静默丢弃 key 也会让调用方误以为配置成功。
        return None
    api_key = str(os.environ.get(match.group(1)) or "").strip() if match else ""

    try:
        timeout_seconds = int(hearts.get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        timeout_seconds = _DEFAULT_TIMEOUT_SECONDS
    if timeout_seconds < 1:
        timeout_seconds = _DEFAULT_TIMEOUT_SECONDS

    return HeartsConfig(
        enabled=True,
        base_url=base_url,
        endpoint=endpoint,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        allow_url_override=bool(hearts.get("allow_url_override", False)),
        description=str(hearts.get("description") or ""),
    )


def get_hearts_config(config_path: str | Path | None = None) -> HeartsConfig | None:
    """读取并按 mtime+size 热重载配置；文件不存在或损坏时返回 None。

    文件是人手改的，写坏时只降级为「未配置」（上层统一 503 + 固定文案），
    不把原始文件内容写进日志或异常——那会把明文 key 带出来。
    """

    target = _config_path(config_path)
    signature = _signature(target)
    with _cache_lock:
        cached = _cache.get(target)
        if cached is not None and cached.signature == signature:
            return cached.config

    config: HeartsConfig | None = None
    if signature is not None:
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            config = _parse_config(payload)

    with _cache_lock:
        _cache[target] = _CacheEntry(signature=signature, config=config)
    return config


def resolve_hearts_url(config: HeartsConfig, override: str | None) -> str:
    """拼接目标地址；未显式开启 override 时拒绝请求级 url（防 SSRF）。"""

    requested = str(override or "").strip()
    if requested and not config.allow_url_override:
        raise OtaReviewError(
            400,
            ERR_HEARTS_URL_OVERRIDE_DISABLED,
            HEARTS_URL_OVERRIDE_DISABLED_MESSAGE,
        )
    if requested:
        return requested.rstrip("/")

    url = f"{config.base_url.rstrip('/')}/{config.endpoint.lstrip('/')}"
    if not url.strip("/"):
        raise _not_configured_error()
    return url


def reset_cache() -> None:
    """清空配置缓存（单测与「运维刚改完文件」场景用）。"""

    with _cache_lock:
        _cache.clear()
