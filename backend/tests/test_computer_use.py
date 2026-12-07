from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sys
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from app import computer_use


def test_computer_use_accepts_only_local_requests(monkeypatch):
    monkeypatch.setattr(computer_use, "computer_use_bundle", lambda: True)
    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(hostname="localhost"),
    )
    assert computer_use.is_local_request(request)
    request.url.hostname = "example.com"
    assert not computer_use.is_local_request(request)
    request.url.hostname = "localhost"
    request.client.host = "192.0.2.8"
    assert not computer_use.is_local_request(request)


def test_setup_distinguishes_remote_missing_and_incomplete_installations(monkeypatch, tmp_path):
    monkeypatch.setattr(computer_use.sys, "platform", "darwin")
    monkeypatch.setattr(computer_use.platform, "mac_ver", lambda: ("15.5", (), "arm64"))
    install_path = tmp_path / "computer-use"
    monkeypatch.setenv("STAFFDECK_COMPUTER_USE_ROOT", str(install_path))
    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(hostname="example.com"),
    )
    assert computer_use.computer_use_setup(request) == {"available": False, "reason": "local_only"}
    request.url.hostname = "localhost"
    assert computer_use.computer_use_setup(request)["reason"] == "not_installed"
    install_path.mkdir()
    assert computer_use.computer_use_setup(request)["reason"] == "installation_incomplete"


def test_mac_setup_checks_both_permissions_without_an_app_approval(monkeypatch, tmp_path):
    monkeypatch.setattr(computer_use, "computer_use_bundle", lambda: tmp_path)
    runtime_directory = tmp_path / "runtime" / "current"
    monkeypatch.setattr(computer_use, "_mac_runtime_helper_directory", lambda _: runtime_directory)

    class Connection:
        def __init__(self, *_args):
            self.queue = SimpleNamespace(put_nowait=self.reply)
            self.worker = asyncio.create_task(asyncio.sleep(60))

        def reply(self, call):
            assert call.turn is None
            assert call.name == "cua_run_code"
            assert call.arguments["code"] == "inspect(JSON.stringify(await cua.getCapabilities()))"
            call.result.set_result(CallToolResult(content=[TextContent(
                type="text",
                text=json.dumps({
                    "sessionLocked": False,
                    "permissions": {"accessibility": False, "screenRecording": True},
                }),
            )]))

        async def close(self):
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    monkeypatch.setattr(computer_use, "_DesktopConnection", Connection)
    result = asyncio.run(computer_use.check_mac_computer_use("tenant", "user"))
    assert result == {
        "state": "permissions_required",
        "permissions": {"accessibility": False, "screen_recording": True},
        "helper_directory": str(runtime_directory),
    }


def test_mac_setup_reports_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(computer_use, "computer_use_bundle", lambda: tmp_path)
    closed = False

    async def close():
        nonlocal closed
        closed = True

    async def wait_until_timeout(*_args, **_kwargs):
        return set(), set()

    connection = SimpleNamespace(
        worker=object(),
        queue=SimpleNamespace(put_nowait=lambda _: None),
        close=close,
    )
    monkeypatch.setattr(computer_use, "_DesktopConnection", lambda *_: connection)
    monkeypatch.setattr(computer_use.asyncio, "wait", wait_until_timeout)

    assert asyncio.run(computer_use.check_mac_computer_use("tenant", "user")) == {
        "state": "helper_timeout",
    }
    assert closed


def test_tutorial_reports_the_current_helper_directory_only_when_requested_locally(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(computer_use.sys, "platform", "darwin")
    data_dir = tmp_path / "staffdeck-data"
    root = tmp_path / "StaffDeck.app/Contents/Resources/computer-use"
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(data_dir))
    monkeypatch.setattr(computer_use, "_desktop_installation", lambda: (root, None))
    executable = computer_use._helper_executable(root)
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"current signed helper")
    (executable.parents[1] / "Info.plist").write_bytes(b"current helper info")
    runtime_key = hashlib.sha256(executable.read_bytes()).hexdigest()
    runtime_root = data_dir / "computer-use/helpers"
    runtime = runtime_root / runtime_key
    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(hostname="localhost"),
    )
    status = computer_use.computer_use_setup(request)
    assert status["available"] is True
    assert "helper_directory" not in status
    assert "helper_directory" not in computer_use.computer_use_setup(
        request, include_helper_directory=True,
    )
    monkeypatch.setattr(computer_use.subprocess, "run", lambda *args, **kwargs: None)
    prepared = computer_use._prepare_mac_helper(root)
    assert prepared == computer_use._helper_executable(runtime)
    assert prepared.read_bytes() == executable.read_bytes()
    tutorial = computer_use.computer_use_setup(request, include_helper_directory=True)
    assert tutorial["helper_directory"] == str(runtime.resolve())
    runtime_executable = computer_use._helper_executable(runtime)
    runtime_executable.write_bytes(b"older signed helper")
    assert "helper_directory" not in computer_use.computer_use_setup(
        request, include_helper_directory=True,
    )
    runtime_executable.write_bytes(executable.read_bytes())
    request.url.hostname = "example.com"
    assert "helper_directory" not in computer_use.computer_use_setup(
        request, include_helper_directory=True,
    )
    request.url.hostname = "localhost"
    request.client.host = "192.0.2.8"
    assert "helper_directory" not in computer_use.computer_use_setup(
        request, include_helper_directory=True,
    )


def test_desktop_bundle_requires_its_helper_and_profile_patch(monkeypatch, tmp_path):
    monkeypatch.setattr(computer_use.sys, "platform", "darwin")
    monkeypatch.setattr(computer_use.platform, "mac_ver", lambda: ("15.5", (), "arm64"))
    monkeypatch.setenv("STAFFDECK_COMPUTER_USE_ROOT", str(tmp_path))
    (tmp_path / "node").touch()
    entry = computer_use._entrypoint(tmp_path)
    entry.parent.mkdir(parents=True)
    entry.touch()
    (tmp_path / "staffdeck-cua.patch.yml").touch()

    assert computer_use.computer_use_bundle() is None
    helper = tmp_path / "StaffDeck Computer Use.app/Contents/MacOS/dsh-cua-native"
    helper.parent.mkdir(parents=True)
    helper.touch()
    assert computer_use.computer_use_bundle() == tmp_path.resolve()

    (tmp_path / "staffdeck-cua.patch.yml").unlink()
    assert computer_use.computer_use_bundle() is None


def test_frozen_windows_uses_adjacent_branded_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(computer_use.sys, "platform", "win32")
    monkeypatch.setattr(computer_use.sys, "executable", str(tmp_path / "staffdeck.exe"))
    monkeypatch.setattr(computer_use.paths, "is_frozen", lambda: True)
    monkeypatch.delenv("STAFFDECK_COMPUTER_USE_ROOT", raising=False)
    root = tmp_path / "computer-use"
    entry = computer_use._entrypoint(root)
    entry.parent.mkdir(parents=True)
    for file in (entry, root / "node.exe", root / "staffdeck-cua-windows.patch.yml"):
        file.touch()
    assert computer_use.computer_use_bundle() is None
    helper = root / "windows/StaffDeck Computer Use.exe"
    helper.parent.mkdir()
    helper.touch()
    assert computer_use.computer_use_bundle() == root.resolve()
    assert "cua_run_code" in {tool["name"] for tool in computer_use.computer_use_tool_schemas()}


@pytest.mark.parametrize(("display", "session_type", "wayland_display", "available"), [
    (":1", "x11", "", True),
    ("unix:10.0", "", "", True),
    ("", "tty", "", False),
    ("localhost:10.0", "x11", "", False),
    (":1", "wayland", "", False),
    (":1", "x11", "wayland-0", False),
])
def test_linux_uses_local_x11_only(
    monkeypatch, tmp_path, display, session_type, wayland_display, available,
):
    monkeypatch.setattr(computer_use.sys, "platform", "linux")
    monkeypatch.setenv("STAFFDECK_COMPUTER_USE_ROOT", str(tmp_path))
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.setenv("XDG_SESSION_TYPE", session_type)
    monkeypatch.setenv("WAYLAND_DISPLAY", wayland_display)
    (tmp_path / "staffdeck-computer-use").touch()
    assert bool(computer_use.computer_use_bundle()) is available
    names = {tool["name"] for tool in computer_use.computer_use_tool_schemas()}
    assert ("cua_screenshot" in names) is available
    assert "cua_run_code" not in names


def test_revoking_access_only_invalidates_the_owner():
    owner = computer_use.ComputerUseTurn("tenant", "revoke-test-owner", "turn")
    other = computer_use.ComputerUseTurn("tenant", "revoke-test-other", "turn")
    computer_use.revoke_computer_use(owner.tenant_id, owner.user_id)
    assert not owner.authorized()
    assert other.authorized()
    assert computer_use.ComputerUseTurn(owner.tenant_id, owner.user_id, "next").authorized()


def test_screenshot_is_validated_and_removed_from_tool_history():
    png = base64.b64encode(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
            "0000000c4944415408d763f8ffff3f0005fe02fe0def46b80000000049454e44ae426082"
        )
    ).decode()
    result = CallToolResult(content=[ImageContent(type="image", data=png, mimeType="image/png")])
    projected, images = computer_use.project_screenshots(result)
    assert len(images) == 1 and images[0].data_url.endswith(png)
    assert png not in projected.model_dump_json()


def test_mcp_connection_retains_state_and_approval_belongs_to_current_turn(monkeypatch, tmp_path):
    monkeypatch.setattr(computer_use.sys, "platform", "darwin")
    root = tmp_path / "desktop bundle"
    root.mkdir()
    (root / "node").symlink_to(sys.executable)
    entry = computer_use._entrypoint(root)
    entry.parent.mkdir(parents=True)
    entry.write_text(
        """
import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[0]).parents[4]
assert sys.argv[1:] == ["--profile", "cua-mcp", "--patch", str(root / "staffdeck-cua.patch.yml")]
assert os.environ["STAFFDECK_COMPUTER_USE_HELPER"] == str(
    root.resolve() / "StaffDeck Computer Use.app/Contents/MacOS/dsh-cua-native"
)

def send(value):
    print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)

count = 0
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        send({"id": request["id"], "result": {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}}, "serverInfo": {"name": "test-cua", "version": "1"}
        }})
        continue
    if request["method"] == "tools/list":
        send({"id": request["id"], "result": {"tools": [
            {"name": name, "inputSchema": {"type": "object"}}
            for name in ("cua_get_api_reference", "cua_run_code")
        ]}})
        continue
    count += 1
    if request["params"]["name"] == "cua_run_code":
        send({"id": "ask", "method": "elicitation/create", "params": {
            "mode": "form", "message": "Use the test editor?",
            "requestedSchema": {"type": "object", "properties": {
                "decision": {"type": "string", "enum": ["Allow for this session", "Deny"]}
            }, "required": ["decision"]}
        }})
        answer = json.loads(sys.stdin.readline())
        assert answer["result"]["content"]["decision"] == "Allow for this session"
    send({"id": request["id"], "result": {
        "content": [{"type": "text", "text": str(count)}]
    }})
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(computer_use, "computer_use_bundle", lambda: root)
    monkeypatch.setattr(
        computer_use, "_prepare_mac_helper", lambda path: computer_use._helper_executable(path).resolve(),
    )
    monkeypatch.setattr(computer_use.paths, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(computer_use, "is_chat_turn_cancelled", lambda *args: False)

    async def exercise():
        bridge = computer_use.DesktopComputerUse()
        turn = computer_use.ComputerUseTurn("tenant", "owner", "turn")
        other = computer_use.ComputerUseTurn("tenant", "other", "turn")
        ctx = SimpleNamespace(tenant_id="tenant", user_id="owner", session_id="chat", channel="web")
        try:
            first = await asyncio.wait_for(
                bridge.invoke(turn, ctx, "cua_get_api_reference", {}, lambda: True), 5,
            )
            assert first.content[0].text == "1"
            call = asyncio.create_task(
                bridge.invoke(turn, ctx, "cua_run_code", {"code": "fixture"}, lambda: True),
            )
            for _ in range(150):
                approval = computer_use.pending_approval(turn)
                if approval:
                    break
                await asyncio.sleep(0.02)
            assert approval is not None
            assert not computer_use.answer_approval(other, approval["id"], True)
            assert computer_use.answer_approval(turn, approval["id"], True)
            second = await asyncio.wait_for(call, 5)
            assert second.content[0].text == "2"
            stopped_call = asyncio.create_task(
                bridge.invoke(turn, ctx, "cua_run_code", {"code": "fixture"}, lambda: True),
            )
            for _ in range(150):
                approval = computer_use.pending_approval(turn)
                if approval:
                    break
                await asyncio.sleep(0.02)
            assert approval is not None
            computer_use.revoke_computer_use(turn.tenant_id, turn.user_id)
            assert computer_use.pending_approval(turn) is None
            assert not computer_use.answer_approval(turn, approval["id"], True)
            stopped = await asyncio.wait_for(stopped_call, 8)
            assert "stopped" in stopped.content[0].text
            assert computer_use.pending_approval(turn) is None
        finally:
            if bridge._connection:
                await bridge._connection.close()

    asyncio.run(exercise())
