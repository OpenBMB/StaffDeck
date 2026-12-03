"""WorkBuddy 授权代理 + 归属绑定的口径测试。

重点断言三件事：怎么跟面板对话、面板异常怎么翻成 HTTP、绑定记录怎么挡重复授权。
照例子项目里 test_plaza_hot 的做法——直接调 handler，用 monkeypatch 顶掉面板
客户端与 Redis，不起内网服务、不碰数据库。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api import workbuddy as api
from app.workbuddy import store
from app.workbuddy.client import WorkbuddyPanelError

USER = "user_alice"
TENANT = "tenant_demo"


class _User:
    id = USER
    tenant_id = TENANT


class FakeRedis:
    """store 需要的最小实现：get / set / delete；顺带记录 set 是否带过期。"""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.set_calls: list[dict] = []

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value: str, **kwargs):
        self.set_calls.append({"key": key, "value": value, **kwargs})
        self.data[key] = value

    def delete(self, key: str):
        self.data.pop(key, None)


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(store, "get_redis", lambda: fake)
    return fake


@pytest.fixture
def no_redis(monkeypatch):
    monkeypatch.setattr(store, "get_redis", lambda: None)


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


def test_start_rejects_when_already_bound(monkeypatch):
    """已绑定就不该再走授权：否则面板池里会多出同一个人的第二个号。"""

    store.save_binding(TENANT, USER, uid="uid-1", nickname="Alice 的号")
    monkeypatch.setattr(
        api.wb_client,
        "account_exists",
        lambda uid: True,
    )
    called = False

    def fake_start(**_):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(api.wb_client, "start_login", fake_start)

    with pytest.raises(HTTPException) as exc:
        api.start_oauth(api.StartRequest(), current_user=_User())
    assert exc.value.status_code == 409
    assert "已绑定" in exc.value.detail
    assert called is False


def test_start_maps_timeout_to_504(monkeypatch):
    def fake_start(**_):
        raise WorkbuddyPanelError("超时", kind="timeout")

    monkeypatch.setattr(api.wb_client, "start_login", fake_start)

    with pytest.raises(HTTPException) as exc:
        api.start_oauth(api.StartRequest(), current_user=_User())
    assert exc.value.status_code == 504


def test_start_503_when_redis_unavailable(no_redis):
    with pytest.raises(HTTPException) as exc:
        api.start_oauth(api.StartRequest(), current_user=_User())
    assert exc.value.status_code == 503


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


def test_poll_done_returns_account_info_and_saves_binding(monkeypatch):
    monkeypatch.setattr(
        api.wb_client,
        "poll_login",
        lambda _: {
            "done": True,
            "uid": "uid-abc",
            "nickname": "Alice 的号",
            "realm": "cn",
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

    saved = store.get_binding(TENANT, USER)
    assert saved is not None
    assert saved["uid"] == "uid-abc"
    assert saved["nickname"] == "Alice 的号"
    assert saved["credits"] == 12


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


def test_poll_rejects_second_account_and_cleans_it_up(monkeypatch):
    """已经绑了 A，又完成了 B 的授权：B 要从面板撤掉，绑定保持 A。"""

    store.save_binding(TENANT, USER, uid="uid-a", nickname="A")
    monkeypatch.setattr(
        api.wb_client,
        "poll_login",
        lambda _: {"done": True, "uid": "uid-b", "nickname": "B", "user_id": USER},
    )
    removed: list[str] = []
    monkeypatch.setattr(api.wb_client, "remove_account", lambda uid: removed.append(uid) or True)

    with pytest.raises(HTTPException) as exc:
        api.poll_oauth(state="st-b", current_user=_User())

    assert exc.value.status_code == 409
    assert removed == ["uid-b"]
    assert store.get_binding(TENANT, USER)["uid"] == "uid-a"


# ---- binding -------------------------------------------------------------


def test_binding_false_when_never_bound(monkeypatch):
    monkeypatch.setattr(api.wb_client, "account_exists", lambda uid: True)

    result = api.get_binding(current_user=_User())

    assert result.bound is False
    assert result.account is None


def test_binding_returns_account_when_still_in_pool(monkeypatch):
    store.save_binding(TENANT, USER, uid="uid-1", nickname="Alice", credits=5, credits_total=9)
    monkeypatch.setattr(api.wb_client, "account_exists", lambda uid: True)

    result = api.get_binding(current_user=_User())

    assert result.bound is True
    assert result.account is not None
    assert result.account.uid == "uid-1"
    assert result.account.nickname == "Alice"
    assert result.account.credits == 5


def test_binding_self_heals_when_account_deleted_in_panel(monkeypatch):
    """面板里号被删了，本地记录就是脏的：清掉，让用户可以重新授权。"""

    store.save_binding(TENANT, USER, uid="uid-gone")
    monkeypatch.setattr(api.wb_client, "account_exists", lambda uid: False)

    result = api.get_binding(current_user=_User())

    assert result.bound is False
    assert store.get_binding(TENANT, USER) is None


def test_binding_kept_when_panel_unreachable(monkeypatch):
    """面板连不上时不否定绑定：否则一次网络抖动就让用户白丢绑定。"""

    store.save_binding(TENANT, USER, uid="uid-1", nickname="Alice")

    def fake_exists(_):
        raise WorkbuddyPanelError("网络错误", kind="network")

    monkeypatch.setattr(api.wb_client, "account_exists", fake_exists)

    result = api.get_binding(current_user=_User())

    assert result.bound is True
    assert store.get_binding(TENANT, USER) is not None


# ---- unbind --------------------------------------------------------------


def test_unbind_removes_panel_account_then_record(monkeypatch):
    store.save_binding(TENANT, USER, uid="uid-1")
    removed: list[str] = []
    monkeypatch.setattr(api.wb_client, "remove_account", lambda uid: removed.append(uid) or True)

    result = api.unbind(current_user=_User())

    assert result.ok is True
    assert result.removed is True
    assert removed == ["uid-1"]
    assert store.get_binding(TENANT, USER) is None


def test_unbind_is_idempotent_when_not_bound(monkeypatch):
    called = False

    def fake_remove(uid):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(api.wb_client, "remove_account", fake_remove)

    result = api.unbind(current_user=_User())

    assert result.ok is True
    assert result.removed is False
    assert called is False


def test_unbind_keeps_record_when_panel_delete_fails(monkeypatch):
    """删号失败必须先保住记录：否则「已解绑但平台还在跑签到」，且找不回归属。"""

    store.save_binding(TENANT, USER, uid="uid-1")

    def fake_remove(_):
        raise WorkbuddyPanelError("workbuddy 授权服务返回 502", kind="http", status=502)

    monkeypatch.setattr(api.wb_client, "remove_account", fake_remove)

    with pytest.raises(HTTPException) as exc:
        api.unbind(current_user=_User())
    assert exc.value.status_code == 502
    assert store.get_binding(TENANT, USER) is not None


# ---- store ---------------------------------------------------------------


def test_binding_key_is_per_tenant_and_user(redis):
    store.save_binding("t1", "u1", uid="uid-1")
    store.save_binding("t2", "u1", uid="uid-2")

    assert store.get_binding("t1", "u1")["uid"] == "uid-1"
    assert store.get_binding("t2", "u1")["uid"] == "uid-2"


def test_binding_never_expires(redis):
    """绑定不是缓存：写的时候不能带 EX/PX，否则用户会莫名变成未绑定。"""

    store.save_binding(TENANT, USER, uid="uid-1")

    assert redis.set_calls, "未调用 set"
    assert not any(k in redis.set_calls[0] for k in ("ex", "px", "exat", "pxat"))


def test_corrupt_binding_is_dropped(redis):
    redis.data[f"{store.KEY_PREFIX}:{TENANT}:{USER}"] = "not-json"

    assert store.get_binding(TENANT, USER) is None
    assert f"{store.KEY_PREFIX}:{TENANT}:{USER}" not in redis.data
