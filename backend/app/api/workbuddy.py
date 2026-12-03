"""WorkBuddy 账号授权代理（转发 + 归属记录）。

用户登录不了 workbuddy2api-panel，所以由本服务代替用户去面板发起设备授权：

1. ``POST /oauth/start`` → 转发面板 ``/internal/v1/oauth/start``，拿到 ``state + url``；
2. 用户在自己浏览器里打开 ``url`` 完成 WorkBuddy 登录（后端永远拿不到 token）；
3. 前端每 5s ``GET /oauth/poll?state=`` → 转发面板 ``/internal/v1/oauth/poll``，
   面板去 CodeBuddy 换 token、写进它自己的 ``auths/`` 并热加载进账号池。

与最早的纯转发版相比，这里多记了一件事：**谁绑了哪个号**（Redis，不过期）。
原因是一条人只有一个号：已绑定的用户不该再走一遍授权（否则面板池里会多出
同一个人的第二个号），页面也要能把已绑定的号显示出来并允许解绑。

凭证仍然不进本服务：token 由面板换取并落盘，解绑时我们只是调面板的
``DELETE /internal/v1/accounts/{uid}`` 把那个号从池里删掉。
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.db.models import User
from app.security.auth import get_current_user
from app.workbuddy import client as wb_client
from app.workbuddy import store
from app.workbuddy.client import WorkbuddyPanelError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/enterprise/workbuddy", tags=["enterprise:workbuddy"])


# ---- schemas -------------------------------------------------------------


class StartRequest(BaseModel):
    # 国际版登录走 global（面板按 realm 切端点并落 auth.realm）。
    realm: Literal["cn", "global"] = "cn"


class StartResponse(BaseModel):
    state: str
    url: str
    realm: str = "cn"
    expires_in: int = 0


class PollResponse(BaseModel):
    done: bool
    # 未完成时的状态说明（"waiting for login" / "processing"）
    message: str = ""
    uid: str = ""
    nickname: str = ""
    credits: int = -1
    credits_total: int = 0


class BoundAccount(BaseModel):
    uid: str
    nickname: str = ""
    realm: str = "cn"
    credits: int = -1
    credits_total: int = 0
    bound_at: str = ""


class BindingResponse(BaseModel):
    bound: bool
    account: BoundAccount | None = None


class UnbindResponse(BaseModel):
    ok: bool
    # 面板这次是否真的删掉了账号（false = 号本来就不在池里）
    removed: bool = False


# ---- helpers -------------------------------------------------------------


def _panel_http_error(exc: WorkbuddyPanelError) -> HTTPException:
    """把面板客户端的异常翻成前端能理解的状态码。

    state 过期必须是 404：前端据此提示「重新发起授权」，而不是当成服务故障
    让用户干等——面板的授权会话 TTL 只有 15 分钟。
    """

    if exc.kind == "expired":
        return HTTPException(status_code=404, detail=str(exc))
    if exc.kind == "timeout":
        return HTTPException(status_code=504, detail=str(exc))
    return HTTPException(status_code=502, detail=str(exc))


def _tenant(user: User) -> str:
    return str(getattr(user, "tenant_id", "") or "default")


def _store_error(exc: store.WorkbuddyStoreUnavailable) -> HTTPException:
    logger.error("workbuddy 绑定存储不可用: %s", exc)
    return HTTPException(
        status_code=503,
        detail="绑定服务暂不可用（Redis 未配置或连接失败），请联系管理员",
    )


def _binding(user: User) -> dict[str, Any] | None:
    """读绑定记录，顺带跟面板对账。

    面板那边账号被人工删掉时，这里的记录就是脏的：不清掉的话用户永远看到
    「已绑定」却拿不到任何服务，也没法重新授权。所以每次读都问一次面板。

    面板不可达时**不**清记录——网络抖动不该让用户白丢绑定，宁可暂时显示旧值。
    """

    record = store.get_binding(_tenant(user), user.id)
    if not record:
        return None

    uid = str(record.get("uid") or "")
    if not uid:
        store.delete_binding(_tenant(user), user.id)
        return None

    try:
        exists = wb_client.account_exists(uid)
    except WorkbuddyPanelError as exc:
        logger.warning("workbuddy 对账失败（保留绑定）user=%s uid=%s: %s", user.id, uid, exc)
        return record

    if not exists:
        logger.info("workbuddy 绑定的账号已不在面板池中，清理记录 user=%s uid=%s", user.id, uid)
        store.delete_binding(_tenant(user), user.id)
        return None
    return record


def _as_account(record: dict[str, Any]) -> BoundAccount:
    return BoundAccount(
        uid=str(record.get("uid") or ""),
        nickname=str(record.get("nickname") or ""),
        realm=str(record.get("realm") or "cn"),
        credits=int(record.get("credits") if record.get("credits") is not None else -1),
        credits_total=int(record.get("credits_total") or 0),
        bound_at=str(record.get("bound_at") or ""),
    )


# ---- endpoints -----------------------------------------------------------


@router.get("/binding", response_model=BindingResponse)
def get_binding(current_user: User = Depends(get_current_user)) -> BindingResponse:
    """当前用户是否已绑定 WorkBuddy 账号。"""

    try:
        record = _binding(current_user)
    except store.WorkbuddyStoreUnavailable as exc:
        raise _store_error(exc) from exc

    if not record:
        return BindingResponse(bound=False)
    return BindingResponse(bound=True, account=_as_account(record))


@router.post("/oauth/start", response_model=StartResponse)
def start_oauth(
    request: StartRequest,
    current_user: User = Depends(get_current_user),
) -> StartResponse:
    """发起设备授权：把面板返回的一次性授权地址交给前端展示。

    已绑定的用户直接 409：一个 AIStaff 用户只对应一个 WorkBuddy 号，重复授权
    只会在面板池里多出同一个人的号，且新号会覆盖旧绑定、把旧号变成孤儿。
    """

    try:
        existing = _binding(current_user)
    except store.WorkbuddyStoreUnavailable as exc:
        raise _store_error(exc) from exc
    if existing:
        name = str(existing.get("nickname") or existing.get("uid") or "")
        raise HTTPException(
            status_code=409,
            detail=f"你已绑定 WorkBuddy 账号{f'（{name}）' if name else ''}，如需更换请先解绑",
        )

    try:
        body = wb_client.start_login(user_id=current_user.id, realm=request.realm)
    except WorkbuddyPanelError as exc:
        logger.warning("workbuddy start 失败 user=%s: %s", current_user.id, exc)
        raise _panel_http_error(exc) from exc

    return StartResponse(
        state=str(body.get("state") or ""),
        url=str(body.get("url") or ""),
        realm=str(body.get("realm") or request.realm),
        expires_in=int(body.get("expires_in") or 0),
    )


@router.get("/oauth/poll", response_model=PollResponse)
def poll_oauth(
    state: str = Query(...),
    current_user: User = Depends(get_current_user),
) -> PollResponse:
    """轮询一次授权状态；完成时落绑定记录。

    未完成不报错——前端 5s 一次，中间态是常态。
    """

    try:
        body = wb_client.poll_login(state)
    except WorkbuddyPanelError as exc:
        logger.info("workbuddy poll state=%s：%s", state[:8], exc)
        raise _panel_http_error(exc) from exc

    if not body.get("done"):
        return PollResponse(done=False, message=str(body.get("message") or "waiting for login"))

    # 面板会把 start 时带的 user_id 原样回显：它是「这个 state 由谁发起」的唯一凭据。
    # 不校验的话，拿到别人 state 的人能读到别人账号的 uid/昵称。
    echoed_user = str(body.get("user_id") or "")
    if echoed_user and echoed_user != current_user.id:
        raise HTTPException(status_code=403, detail="该授权由其他用户发起，请自己重新发起")

    uid = str(body.get("uid") or "")
    if not uid:
        # done 但没 uid：面板侧 token 已发、账号信息没取到，属于上游异常。
        # 不能静默当成功，否则用户以为授权上了，实际账号池里没有。
        raise HTTPException(status_code=502, detail="授权已完成但未取到 WorkBuddy 账号信息，请重试")

    try:
        existing = store.get_binding(_tenant(current_user), current_user.id)
        if existing and str(existing.get("uid") or "") not in ("", uid):
            # 并发场景：start 时还没绑定，poll 期间另一次授权先完成了。
            # 这次刚加进面板池的号要撤掉，否则它就成了没人认领的孤儿号。
            try:
                wb_client.remove_account(uid)
            except WorkbuddyPanelError as exc:
                logger.warning("workbuddy 清理多余账号失败 uid=%s: %s", uid, exc)
            raise HTTPException(status_code=409, detail="你已绑定其他 WorkBuddy 账号，请先解绑")

        store.save_binding(
            _tenant(current_user),
            current_user.id,
            uid=uid,
            nickname=str(body.get("nickname") or ""),
            realm=str(body.get("realm") or "cn"),
            credits=int(body.get("credits") if body.get("credits") is not None else -1),
            credits_total=int(body.get("credits_total") or 0),
        )
    except store.WorkbuddyStoreUnavailable as exc:
        # 账号已经在面板池里了，但我们记不住归属：如实报错，让用户重试而不是
        # 以为绑定成功（下次 start 会再往池里加一个号，所以必须挡住）。
        raise _store_error(exc) from exc

    logger.info("workbuddy 授权完成 user=%s uid=%s", current_user.id, uid)
    return PollResponse(
        done=True,
        uid=uid,
        nickname=str(body.get("nickname") or ""),
        credits=int(body.get("credits") if body.get("credits") is not None else -1),
        credits_total=int(body.get("credits_total") or 0),
    )


@router.post("/binding/unbind", response_model=UnbindResponse)
def unbind(current_user: User = Depends(get_current_user)) -> UnbindResponse:
    """解绑：先让面板删号，成功后再删本地记录。

    顺序不能反：如果先删记录再删号，删号失败就变成「用户已解绑、平台还在替他
    跑签到」，而且再也没人知道那个号该归谁。删号失败直接 502 让用户重试。
    """

    try:
        record = store.get_binding(_tenant(current_user), current_user.id)
    except store.WorkbuddyStoreUnavailable as exc:
        raise _store_error(exc) from exc

    uid = str((record or {}).get("uid") or "")
    if not uid:
        # 幂等：本来就没绑，直接当成功，前端不用区分「点快了两次」
        try:
            store.delete_binding(_tenant(current_user), current_user.id)
        except store.WorkbuddyStoreUnavailable as exc:
            raise _store_error(exc) from exc
        return UnbindResponse(ok=True, removed=False)

    try:
        removed = wb_client.remove_account(uid)
    except WorkbuddyPanelError as exc:
        logger.warning("workbuddy 解绑失败 user=%s uid=%s: %s", current_user.id, uid, exc)
        raise HTTPException(
            status_code=502, detail="无法从 WorkBuddy 服务删除该账号，请稍后重试"
        ) from exc

    try:
        store.delete_binding(_tenant(current_user), current_user.id)
    except store.WorkbuddyStoreUnavailable as exc:
        raise _store_error(exc) from exc

    logger.info(
        "workbuddy 解绑完成 user=%s uid=%s removed=%s", current_user.id, uid, removed
    )
    return UnbindResponse(ok=True, removed=removed)
