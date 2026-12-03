"""WorkBuddy 账号授权代理（薄转发，不落库）。

用户登录不了 workbuddy2api-panel，所以由本服务代替用户去面板发起设备授权：

1. ``POST /oauth/start`` → 转发面板 ``/internal/v1/oauth/start``，拿到 ``state + url``；
2. 用户在自己浏览器里打开 ``url`` 完成 WorkBuddy 登录（后端永远拿不到 token）；
3. 前端每 5s ``GET /oauth/poll?state=`` → 转发面板 ``/internal/v1/oauth/poll``，
   面板去 CodeBuddy 换 token、写进它自己的 ``auths/`` 并热加载进账号池。

本服务**不保存任何状态**：没有表、没有账号列表。授权完成后账号属于面板，
AIStaff 这边除了「刚才那次授权成功了」之外不需要记住什么。
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.db.models import User
from app.security.auth import get_current_user
from app.workbuddy import client as wb_client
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


# ---- endpoints -----------------------------------------------------------


@router.post("/oauth/start", response_model=StartResponse)
def start_oauth(
    request: StartRequest,
    current_user: User = Depends(get_current_user),
) -> StartResponse:
    """发起设备授权：把面板返回的一次性授权地址交给前端展示。"""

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
    """轮询一次授权状态，原样转发面板的结果。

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

    logger.info("workbuddy 授权完成 user=%s uid=%s", current_user.id, uid)
    return PollResponse(
        done=True,
        uid=uid,
        nickname=str(body.get("nickname") or ""),
        credits=int(body.get("credits") if body.get("credits") is not None else -1),
        credits_total=int(body.get("credits_total") or 0),
    )
