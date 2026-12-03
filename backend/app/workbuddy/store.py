"""AIStaff 用户 ↔ WorkBuddy 账号的绑定关系（Redis，不过期）。

只存「谁绑了哪个号」以及授权当次拿到的展示快照，凭证不在我们这边——token 由
workbuddy2api-panel 换取并落在它的 ``auths/`` 里。解绑时调用面板删除该账号，
所以这里删记录就等于「这个人不再拥有这个号」。

为什么不过期：绑定是用户的一次显式授权，不是缓存。若给 TTL，用户会在一段时间后
莫名其妙地「变成未绑定」，然后重复授权往面板里塞同一个号。解绑是唯一出口。

Redis 未配置/连不上时**直接报错**而不是静默放行：这个功能的核心就是「不能重复
绑定」，静默降级会让同一个人反复往账号池里加号，问题只会在后面才暴露。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from app.redis_client import get_redis

logger = logging.getLogger(__name__)

KEY_PREFIX = "aistaff:workbuddy:binding"


class WorkbuddyStoreUnavailable(RuntimeError):
    """Redis 不可用，无法读写绑定关系。"""


def _key(tenant_id: str, user_id: str) -> str:
    # tenant 前缀避免多租户下 user_id 撞车（用户 id 目前全局唯一，但不依赖这一点）
    return f"{KEY_PREFIX}:{tenant_id}:{user_id}"


def _client() -> Any:
    client = get_redis()
    if client is None:
        raise WorkbuddyStoreUnavailable("Redis 未配置或不可用，无法记录 WorkBuddy 绑定关系")
    return client


def get_binding(tenant_id: str, user_id: str) -> dict[str, Any] | None:
    """读取绑定记录；未绑定返回 None。

    值损坏（手工改过 / 版本不兼容）时删掉并当未绑定处理，避免一条脏数据把
    这个用户永久卡在「已绑定但解不开」。
    """

    raw = _client().get(_key(tenant_id, user_id))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("workbuddy 绑定记录无法解析，已丢弃 tenant=%s user=%s", tenant_id, user_id)
        delete_binding(tenant_id, user_id)
        return None
    return data if isinstance(data, dict) else None


def save_binding(
    tenant_id: str,
    user_id: str,
    *,
    uid: str,
    nickname: str = "",
    realm: str = "cn",
    credits: int = -1,
    credits_total: int = 0,
) -> dict[str, Any]:
    """写入/覆盖绑定记录（无 TTL）。返回落库的那份数据。"""

    record = {
        "uid": uid,
        "nickname": nickname,
        "realm": realm,
        "credits": credits,
        "credits_total": credits_total,
        "bound_at": datetime.now(UTC).isoformat(),
    }
    _client().set(_key(tenant_id, user_id), json.dumps(record, ensure_ascii=False))
    return record


def delete_binding(tenant_id: str, user_id: str) -> None:
    _client().delete(_key(tenant_id, user_id))
