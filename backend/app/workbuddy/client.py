"""workbuddy2api-panel 授权接口客户端（无 FastAPI 依赖）。

面板这几条接口是**免鉴权**的内网入口，契约见 workbuddy2api-panel
``internal/panel/login.go`` 与 ``internal_accounts.go``：

- ``POST /internal/v1/oauth/start``  body ``{"user_id": "...", "realm": "cn"}``
  → ``{ok, state, url, realm, expires_in}``
- ``GET  /internal/v1/oauth/poll?state=...``
  → ``{done: false, message}`` / ``{done: true, uid, nickname, realm, ...}``
- ``GET  /internal/v1/accounts/{uid}`` → ``{ok, exists, nickname, realm, credits...}``
- ``DELETE /internal/v1/accounts/{uid}`` → ``{ok, removed}``（幂等）

凭证不进 AIStaff：panel 拿 token 后自己落盘到 ``auths/`` 并热加载进账号池。
``user_id`` 带过去是为了让 panel 在完成回调里原样回显，用于确认「这个 state
是不是当前用户发起的」；归属关系由本服务的 ``store`` 记录。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from app.config import get_settings


class WorkbuddyPanelError(RuntimeError):
    """调用 workbuddy2api-panel 的统一异常。

    ``kind`` ∈ ``timeout`` / ``network`` / ``http`` / ``decode`` / ``expired``，
    调用方据此决定 HTTP 语义：``expired`` 要让用户重新发起授权，
    其余按上游不可用处理。
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "network",
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


def _base_url() -> str:
    return get_settings().workbuddy_panel_base_url.rstrip("/")


def _timeout() -> float:
    return get_settings().workbuddy_panel_timeout_seconds


def _error_detail(response: httpx.Response) -> str:
    """把面板 ``{"ok":false,"error":"..."}`` 压成一句可读错误。"""

    try:
        body = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(body, dict):
        return str(body.get("error") or body.get("message") or "")
    return ""


def _request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    url = f"{_base_url()}{path}"
    try:
        with httpx.Client(timeout=_timeout()) as client:
            response = client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise WorkbuddyPanelError(
            f"WorkBuddy 授权服务响应超时（{_base_url()}）", kind="timeout"
        ) from exc
    except httpx.HTTPError as exc:
        raise WorkbuddyPanelError(
            f"无法连接 WorkBuddy 授权服务（{_base_url()}）：{exc}", kind="network"
        ) from exc

    if response.status_code == 404:
        raise WorkbuddyPanelError(
            _error_detail(response) or "授权已过期，请重新发起", kind="expired", status=404
        )
    if response.status_code >= 400:
        detail = _error_detail(response)
        suffix = f"：{detail}" if detail else ""
        raise WorkbuddyPanelError(
            f"WorkBuddy 授权服务返回 {response.status_code}{suffix}",
            kind="http",
            status=response.status_code,
        )

    try:
        body = response.json()
    except ValueError as exc:
        raise WorkbuddyPanelError("WorkBuddy 授权服务返回了非 JSON 响应", kind="decode") from exc
    if not isinstance(body, dict):
        raise WorkbuddyPanelError("WorkBuddy 授权服务返回格式异常", kind="decode")
    return body


def start_login(*, user_id: str, realm: str = "cn") -> dict[str, Any]:
    """发起设备授权，返回面板原始回包（至少含 ``state`` / ``url``）。"""

    body = _request(
        "POST",
        "/internal/v1/oauth/start",
        json={"user_id": user_id, "realm": realm},
    )
    if not body.get("state") or not body.get("url"):
        raise WorkbuddyPanelError("授权服务未返回 state 或授权地址", kind="decode")
    return body


def poll_login(state: str) -> dict[str, Any]:
    """轮询一次授权状态。

    ``done=false`` 是正常中间态（用户还没在浏览器里点完），不抛异常；
    state 过期由面板 404，这里翻成 ``kind="expired"``。
    """

    return _request(
        "GET",
        "/internal/v1/oauth/poll",
        params={"state": state},
    )


def account_exists(uid: str) -> bool:
    """面板的账号池里是否还有这个号。

    面板对「查不到」返回 200 + ``exists=false``（不是 404），所以这里不会把
    「号没了」误判成 state 过期。
    """

    body = _request("GET", f"/internal/v1/accounts/{quote(uid, safe='')}")
    return bool(body.get("exists"))


def remove_account(uid: str) -> bool:
    """让面板删掉这个号（出池 + 删 auth 文件）。

    幂等：号本来就不在池里时面板返回 ``removed=false``，不抛异常。
    返回值只表示「这次确实删掉了」，调用方不该据此决定绑定记录是否删除——
    解绑的语义是「用户不想再绑」，账号在不在池里都要把绑定解掉。
    """

    body = _request("DELETE", f"/internal/v1/accounts/{quote(uid, safe='')}")
    return bool(body.get("removed"))
