from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.dingtalk_cli import documents, personal
from app.dingtalk_cli.documents import discover_recent_dingtalk_documents, read_dingtalk_document
from app.dingtalk_cli.personal import DingTalkCliError, DingTalkIdentity, DwsProfile


def test_discovers_recent_self_edited_documents_and_reads_the_selected_node(monkeypatch, tmp_path):
    node = "HandoffDoc123"
    next_node = "DeliveryNote234"
    recent = int(datetime.now(UTC).timestamp() * 1000)
    old = (datetime.now(UTC) - timedelta(days=45)).isoformat()
    profile = DwsProfile(Path("dws"), tmp_path)
    identity = DingTalkIdentity("key", "corp:user", "Owner")
    calls = []

    def run(active, args, *, identity):
        assert active == profile and identity.profile == "corp:user"
        calls.append(args)
        if args[:2] == ["drive", "+recent"]:
            assert args[2:6] == ["--operate-type", "1", "--creator-type", "1"]
            if "--cursor" in args:
                return {"data": {"items": [
                    {"nodeId": next_node, "accessTime": str(recent), "contentType": "ALIDOC"},
                ], "hasMore": False}}
            return {"data": {"items": [
                {"nodeId": node, "accessTime": recent, "contentType": "ALIDOC"},
                {"nodeId": "OldDocument123", "accessTime": old, "contentType": "ALIDOC"},
                {"nodeId": "LocalFile123", "accessTime": recent, "contentType": "FILE"},
                {"nodeId": "-bad-input", "accessTime": recent, "contentType": "ALIDOC"},
            ], "hasMore": True, "nextCursor": "next"}}
        if args == ["doc", "info", "--node", node]:
            return {"result": {
                "name": "Handoff", "contentType": "ALIDOC", "extension": "adoc",
                "modifiedTime": recent,
            }}
        assert args == ["doc", "read", "--node", node]
        return {"data": {"markdown": "List risks before the next steps."}}

    monkeypatch.setattr(documents, "run_dws", run)
    urls = discover_recent_dingtalk_documents(profile, identity)
    assert urls == [f"https://alidocs.dingtalk.com/i/nodes/{item}" for item in (node, next_node)]
    document = read_dingtalk_document(profile, identity, urls[0])
    assert document.title == "Handoff"
    assert document.markdown == "List risks before the next steps."
    assert documents.read_dingtalk_revision(profile, identity, urls[0]) == document.revision
    assert calls.count(["doc", "read", "--node", node]) == 1
    with pytest.raises(ValueError):
        read_dingtalk_document(profile, identity, "https://other.invalid/i/nodes/HandoffDoc123")


def test_dws_only_exposes_dingtalk_permission_links(monkeypatch, tmp_path):
    profile = DwsProfile(Path("/tmp/dws"), tmp_path)
    identity = DingTalkIdentity("account", "corp:user", None)
    url = "https://login.dingtalk.com/fe/old#personalAuthorization"
    monkeypatch.setenv("DWS_ACCESS_TOKEN", "server-environment-token")

    def block(*args, **kwargs):
        assert kwargs["env"]["DWS_CONFIG_DIR"] == str(tmp_path / "config")
        assert "DWS_ACCESS_TOKEN" not in kwargs["env"]
        assert args[0][:3] == ["/tmp/dws", "--profile", "corp:user"]
        return subprocess.CompletedProcess(args, 4, "", json.dumps({
            "code": "PAT_AUTH_CHECK", "data": {"uri": url},
        }))

    monkeypatch.setattr(personal.subprocess, "run", block)
    with pytest.raises(DingTalkCliError) as allowed:
        personal.run_dws(profile, ["drive", "+recent"], identity=identity)
    assert allowed.value.detail()["verification_url"] == url
    url = "https://login.dingtalk.com.other.invalid/fe/old#personalAuthorization"
    with pytest.raises(DingTalkCliError) as denied:
        personal.run_dws(profile, ["drive", "+recent"], identity=identity)
    assert "verification_url" not in denied.value.detail()


def test_device_login_only_accepts_complete_provider_url_and_profiles_do_not_collide(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path))
    assert personal.profile_home("tenant-a", "member") != personal.profile_home("tenant-b", "member")
    assert personal.profile_home("tenant/a", "member") != personal.profile_home("tenant_a", "member")
    complete = "https://login.dingtalk.com/oauth2/device/verify.htm?user_code=TEST"
    assert personal._device_url(complete) == complete
    assert personal._device_url(complete.replace("user_code", "code")) is None
    assert personal._device_url(complete.replace(".com/", ".com.invalid/")) is None


def test_dingtalk_device_login_retains_the_provider_rejection(tmp_path, monkeypatch):
    from io import StringIO
    from time import time

    class Process:
        stdout = StringIO(
            "  授权码将在 900 秒后过期。\n"
            "https://login.dingtalk.com/oauth2/device/verify.htm?user_code=TEST\n"
            "● 授权成功!\n"
            "● Step 4: 检查组织 CLI 授权状态...\n"
            "⚠️  您暂无 CLI 数据访问权限\n"
        )

        def kill(self):
            pass

        def wait(self):
            return 2

    profile = DwsProfile(Path("dws"), tmp_path)
    monkeypatch.setattr(personal, "personal_dws", lambda *_: profile)
    login = personal._DeviceLogin(Process())
    monkeypatch.setitem(personal._logins, profile.home, login)
    before = time()
    personal._monitor_login(login)
    after = time()

    assert before + 600 <= login.expires_at <= after + 600
    assert login.done.is_set()
    result = personal.connection_status("tenant", "owner", confirm=True)
    assert result["authorization_state"] == "failed"
    assert result["code"] == "DINGTALK_ORG_ACCESS_REQUIRED"
    assert not result["connected"]
    assert not result.get("verification_url")


def test_dingtalk_confirm_reports_pending_and_rechecks_saved_credentials(tmp_path, monkeypatch):
    profile = DwsProfile(Path("dws"), tmp_path)
    login = personal._DeviceLogin(None, url="https://login.dingtalk.com/oauth2/device/verify.htm?user_code=TEST")
    monkeypatch.setitem(personal._logins, profile.home, login)
    monkeypatch.setattr(personal, "personal_dws", lambda *_: profile)
    monkeypatch.setattr(personal, "_CONFIRM_WAIT", 0)
    calls = []

    def identity(active, *, readonly):
        assert active == profile
        calls.append(readonly)
        return DingTalkIdentity("owner", "org:owner", "Owner")

    monkeypatch.setattr(personal, "personal_dingtalk_identity", identity)
    pending = personal.connection_status("tenant", "owner", confirm=True)
    assert pending["authorization_state"] == "pending"
    assert calls == []

    login.approved = True
    assert personal.connection_status("tenant", "owner")["authorization_state"] == "processing"
    login.done.set()
    confirmed = personal.connection_status("tenant", "owner", confirm=True)
    assert confirmed["connected"] and confirmed["authorization_id"] == pending["authorization_id"]
    assert calls == [False]
