"""WorkBuddy 授权代理的口径测试。

本模块只做转发、不落库，所以断言的重点是：怎么跟面板对话、面板的异常怎么翻成
HTTP 状态码。照例子项目里 test_plaza_hot 的做法——直接调 handler，用 monkepatch
顶掉面板客户端，不起内网服务、不碰数据库。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api import workbuddy as api
from app.workbuddy.client import WorkbuddyPanelError

USER = "user_alice"


class _User:
    id = USER
    tenant_id = "tenant_demo"


# ---- start ---------------------------------------------------------------


def test_start_forwards_user_and_realm(monkeypatch):
    captured: dict[str, str] = {}

    def fake_start(*, user_id: str, realm: str = "cn"):
        captured["user_id"] = user_id
        captured["realm"] = realm
        return {
            "ok": True,
            "state": "st-123",
            "url": "https://auth.example.com/x",
            "realm": realm,
            "expires_in": 900,
        }

    monkeypatch.setattr(api.wb_client, "start_login", fake_start)

    result = api.start_oauth(api.StartRequest(realm="global"), current_user=_User())

    assert captured == {"user_id": USER, "realm": "global"}
    assert result.state == "st-123"
    assert result.url == "https://auth.example.com/x"
    assert result.expires_in == 900


def test_start_maps_timeout_to_504(monkeypatch):
    def fake_start(**_):
        raise WorkbuddyPanelError("超时", kind="timeout")

    monkeypatch.setattr(api.wb_client, "start_login", fake_start)

    with pytest.raises(HTTPException) as exc:
        api.start_oauth(api.StartRequest(), current_user=_User())
    assert exc.value.status_code == 504


# ---- poll ----------------------------------------------------------------


def test_poll_pending_is_not_an_error(monkeypatch):
    monkeypatch.setattr(
        api.wb_client,
        "poll_login",
        lambda state: {"done": False, "message": "waiting for login"},
    )

    result = api.poll_oauth(state="st-1", current_user=_User())

    assert result.done is False
    assert result.uid == ""


def test_poll_done_returns_account_info(monkeypatch):
    monkeypatch.setattr(
        api.wb_client,
        "poll_login",
        lambda _: {
            "done": True,
            "uid": "uid-abc",
            "nickname": "Alice 的号",
            "credits": 12,
            "credits_total": 100,
            "user_id": USER,
        },
    )

    result = api.poll_oauth(state="st-1", current_user=_User())

    assert result.done is True
    assert result.uid == "uid-abc"
    assert result.nickname == "Alice 的号"
    assert result.credits == 12


def test_poll_expired_maps_to_404(monkeypatch):
    def fake_poll(_: str):
        raise WorkbuddyPanelError("unknown or expired state", kind="expired", status=404)

    monkeypatch.setattr(api.wb_client, "poll_login", fake_poll)

    with pytest.raises(HTTPException) as exc:
        api.poll_oauth(state="st-gone", current_user=_User())
    assert exc.value.status_code == 404


def test_poll_done_without_uid_is_bad_gateway(monkeypatch):
    monkeypatch.setattr(api.wb_client, "poll_login", lambda _: {"done": True})

    with pytest.raises(HTTPException) as exc:
        api.poll_oauth(state="st-1", current_user=_User())
    assert exc.value.status_code == 502


def test_poll_rejects_other_users_state(monkeypatch):
    """面板回显的发起人不是本人时拒绝：防止拿别人的 state 读到别人的账号信息。"""

    monkeypatch.setattr(
        api.wb_client,
        "poll_login",
        lambda _: {"done": True, "uid": "uid-x", "user_id": "user_bob"},
    )

    with pytest.raises(HTTPException) as exc:
        api.poll_oauth(state="st-bob", current_user=_User())
    assert exc.value.status_code == 403
