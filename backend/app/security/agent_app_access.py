"""Agent 广场「定制 Agent」的使用权限（配置唯一来源：前端 `agent-catalog.json`）。

## 权限模型

清单条目可选 `access` 字段：

- **不写 `access`** → 不限制（既有 Agent 行为零变化）；
- **写了 `access` 但 `allowed_users` 为空** → 仅管理员可用；
- `allowed_users` 列出用户名（`username`）或用户 id → 管理员 + 这些人可用。

管理员（`role == "admin"`）始终放行，不需要写进清单。匹配大小写不敏感。

## 为什么后端要读前端清单

这个功能的需求是「权限配置写在 agent 那个 json 文件里」——单一配置源，不能在前端
再放一份副本让两边漂移。所以后端直接读 `agent-catalog.json`，按 mtime 热重载：

1. `settings.agent_catalog_path`（显式指定，部署时可覆盖）；
2. 仓库内前端源文件 `frontend-enterprise/src/data/agent-catalog.json`（开发 / 源码部署，
   与前端构建读的是同一份，避免副本漂移）；
3. `backend/config/agent-catalog.json`（运维手工放置的副本 / 打包产物）；
4. PyInstaller 打包目录 `_MEIPASS/config/agent-catalog.json`（`packaging/ultrarag.spec`
   已把源清单收进 `config`）。

**失败口径**：找不到清单 / 文件读坏时只记 WARNING 并放行（与「不写 access」同义）。
这不会把已配置的限制读反——限制是清单里显式配出来的，清单丢了最多回到「未启用
权限」；反过来（缺文件就全禁）会让部署环境升级后成员集体用不了。清单存在但条目
写了 `access` 时，校验是严格的（含结构异常按「仅管理员」处理）。前端仍按打包进
bundle 的同一份清单做入口提示，两边同源。

## 前端对应实现

`frontend-enterprise/src/lib/agentCatalog.ts` 的 `canUseAgentCatalogEntry()`：广场点
「使用」时提示「无权限，请联系管理员」，深链进 `AgentAppPage` 渲染无权限页。
**接口层才是最终闸门**：本模块给 OTA 企业端路由挂依赖，绕过前端直接调接口同样 403。
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException

from app.config import get_settings
from app.db.models import User
from app.security.auth import get_current_user
from app.security.permissions import is_admin_user

logger = logging.getLogger(__name__)

#: 前端与后端共用的一句提示文案（测试与产品文案都按它对齐）。
ACCESS_DENIED_DETAIL = "无权限，请联系管理员"

_cache: tuple[float, dict[str, list[str]]] | None = None
_cache_lock = threading.Lock()
_missing_logged = False


def _catalog_candidates() -> list[Path]:
    """按优先级返回清单候选路径（只读，不缓存解析结果本身）。"""

    candidates: list[Path] = []
    configured = str(getattr(get_settings(), "agent_catalog_path", "") or "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())

    # backend/app/security/agent_app_access.py → parents[2] = backend/
    backend_root = Path(__file__).resolve().parents[2]
    # 仓库内开发/源码部署：直接读前端源文件，避免再放一份副本导致两边漂移。
    candidates.append(
        backend_root.parent / "frontend-enterprise" / "src" / "data" / "agent-catalog.json"
    )
    # 部署时手工放置的副本（打包产物也走这条）。
    candidates.append(backend_root / "config" / "agent-catalog.json")

    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root) / "config" / "agent-catalog.json")
    return candidates


def _catalog_file() -> Path | None:
    for path in _catalog_candidates():
        if path.is_file():
            return path
    return None


def _parse_access_rules(payload: Any) -> dict[str, list[str]]:
    """从清单 JSON 里抽出「有 access 限制」的条目：`{entry: [允许的用户名/id]}`。

    `allowed_users` 支持字符串或数组；空数组保留为空列表（= 仅管理员）。
    没有 `access` 的条目直接跳过（不限制）。结构异常（如 `"access": true`）按
    「仅管理员」处理——宁可收紧，不能因为写错格式把限制静默放开。
    """

    rows = payload.get("agents") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return {}

    rules: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = str(row.get("entry") or row.get("id") or "").strip()
        if not key or "access" not in row:
            continue
        access = row.get("access")
        if access is None or access is False:
            continue
        allowed: list[str] = []
        if isinstance(access, dict):
            raw = access.get("allowed_users")
            items = raw if isinstance(raw, list) else ([] if raw is None else [raw])
            allowed = [str(item).strip() for item in items if str(item).strip()]
        rules[key] = allowed
    return rules


def _load_agent_access_rules() -> dict[str, list[str]]:
    """读清单并解析权限规则；按文件 mtime 缓存。缺文件/坏文件放行（记 WARNING）。"""

    global _cache, _missing_logged

    path = _catalog_file()
    if path is None:
        # 部署缺文件时每个请求都会走到这里，只告警一次，避免 5s 轮询刷日志。
        if not _missing_logged:
            _missing_logged = True
            logger.warning(
                "agent-catalog.json not found; agent app access checks are not enforced "
                "(set agent_catalog_path to enable)"
            )
        return {}

    try:
        mtime = path.stat().st_mtime
        with _cache_lock:
            if _cache is not None and _cache[0] == mtime:
                return _cache[1]
        rules = _parse_access_rules(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        # 读坏不改变「已经配好的限制」这一事实，但也不能拿旧规则吓用户：放行 + 告警。
        logger.warning(
            "agent-catalog.json read failed; agent app access checks are not enforced",
            exc_info=True,
        )
        return {}

    with _cache_lock:
        _cache = (mtime, rules)
    return rules


def load_agent_access_rules() -> dict[str, list[str]]:
    """权限规则读取入口（测试也在这里打桩，避免读开发机上的真实清单）。"""

    return _load_agent_access_rules()


def reset_agent_access_cache() -> None:
    """清空解析缓存（测试用；清单更新靠 mtime 自动失效，不需要手工调用）。"""

    global _cache, _missing_logged
    with _cache_lock:
        _cache = None
        _missing_logged = False


def _user_keys(current_user: User) -> set[str]:
    return {
        str(value).strip().casefold()
        for value in (getattr(current_user, "username", ""), getattr(current_user, "id", ""))
        if str(value or "").strip()
    }


def ensure_agent_app_access(current_user: User, entry_id: str) -> None:
    """检查当前用户能否使用 `entry_id` 对应的 Agent；不允许则抛 403。"""

    rules = load_agent_access_rules()
    if entry_id not in rules:
        return
    if is_admin_user(current_user):
        return
    allowed = {value.casefold() for value in rules[entry_id]}
    if allowed & _user_keys(current_user):
        return
    raise HTTPException(status_code=403, detail=ACCESS_DENIED_DETAIL)


def require_agent_app_access(entry_id: str) -> Callable[..., User]:
    """FastAPI 依赖工厂：把「某条目可用」挂到路由上。

    用法：`@router.post(..., dependencies=[Depends(require_agent_app_access("ota-review"))])`。
    """

    def dependency(
        current_user: User = Depends(get_current_user),  # noqa: B008 —— FastAPI 标准写法
    ) -> User:
        ensure_agent_app_access(current_user, entry_id)
        return current_user

    return dependency