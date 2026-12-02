"""Local desktop authorization and session-owned Computer Use connections."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import platform
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from app import paths
from app.computer_use_linux import LINUX_TOOLS, LinuxComputerUse, local_x11_display
from app.core.cancellation import is_chat_turn_cancelled

_PROFILE = "cua-mcp"
_PROFILE_PATCH = "staffdeck-cua.patch.yml"
_WINDOWS_PATCH = "staffdeck-cua-windows.patch.yml"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_APPROVAL_TIMEOUT_SECONDS = 120
_TOOLS = [
    {
        "name": "cua_get_api_reference",
        "description": "Read the desktop control API before the first Computer Use action.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "cua_run_code",
        "description": (
            "Use the authorized local desktop. Read cua_get_api_reference first. "
            "Observe the target before acting and verify the result afterwards."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["code", "description"],
            "additionalProperties": False,
        },
    },
]
TOOL_NAMES = frozenset(tool["name"] for tool in (*_TOOLS, *LINUX_TOOLS))
logger = logging.getLogger(__name__)


def computer_use_tool_schemas() -> list[dict]:
    if not computer_use_bundle():
        return []
    return LINUX_TOOLS if sys.platform == "linux" else _TOOLS


def computer_use_bundle() -> Path | None:
    if sys.platform not in {"darwin", "win32", "linux"}:
        return None
    if sys.platform == "darwin" and int(platform.mac_ver()[0].split(".")[0] or 0) < 14:
        return None
    if sys.platform == "linux" and not local_x11_display():
        return None
    override = os.environ.get("STAFFDECK_COMPUTER_USE_ROOT")
    if override:
        root = Path(override).resolve()
    elif paths.is_frozen():
        executable_dir = Path(sys.executable).resolve().parent
        resources = executable_dir.parent / "Resources" if sys.platform == "darwin" else executable_dir
        root = resources / "computer-use"
    else:
        return None
    required = [_helper_executable(root)]
    if sys.platform != "linux":
        required.extend((_node_executable(root), _entrypoint(root), _profile_patch(root)))
    if not all(path.is_file() for path in required):
        return None
    return root


def is_local_request(request) -> bool:
    return bool(
        request and request.client and request.client.host in _LOOPBACK
        and request.url.hostname in _LOOPBACK and computer_use_bundle()
    )


def _entrypoint(root: Path) -> Path:
    return root / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"


def _helper_executable(root: Path) -> Path:
    if sys.platform == "win32":
        return root / "windows" / "StaffDeck Computer Use.exe"
    if sys.platform == "linux":
        return root / "staffdeck-computer-use"
    return root / "StaffDeck Computer Use.app" / "Contents" / "MacOS" / "dsh-cua-native"


def _node_executable(root: Path) -> Path:
    return root / ("node.exe" if sys.platform == "win32" else "node")


def _profile_patch(root: Path) -> Path:
    return root / (_WINDOWS_PATCH if sys.platform == "win32" else _PROFILE_PATCH)


@dataclass(frozen=True)
class ComputerUseTurn:
    tenant_id: str
    user_id: str
    client_turn_id: str
    generation: int = field(init=False)

    def __post_init__(self) -> None:
        with _approval_lock:
            generation = _revocation_generations.get((self.tenant_id, self.user_id), 0)
        object.__setattr__(self, "generation", generation)

    def matches(self, context) -> bool:
        return bool(
            context and (context.tenant_id, context.user_id) == (self.tenant_id, self.user_id)
            and context.channel == "web" and self.authorized()
        )

    def authorized(self) -> bool:
        with _approval_lock:
            return self.generation == _revocation_generations.get((self.tenant_id, self.user_id), 0)


@dataclass
class _Approval:
    id: str
    message: str
    decision: asyncio.Future[bool]


_approval_lock = threading.Lock()
_approvals: dict[ComputerUseTurn, _Approval] = {}
_revocation_generations: dict[tuple[str, str], int] = {}


def revoke_computer_use(tenant_id: str, user_id: str) -> None:
    with _approval_lock:
        owner = tenant_id, user_id
        _revocation_generations[owner] = _revocation_generations.get(owner, 0) + 1
        pending = [
            _approvals.pop(turn) for turn in list(_approvals)
            if (turn.tenant_id, turn.user_id) == owner
        ]
    for approval in pending:
        _resolve_approval(approval, False)


def pending_approval(turn: ComputerUseTurn) -> dict[str, str] | None:
    with _approval_lock:
        approval = _approvals.get(turn)
        if approval is None:
            return None
        return {"id": approval.id, "message": approval.message}


def answer_approval(turn: ComputerUseTurn, approval_id: str, allow: bool) -> bool:
    with _approval_lock:
        approval = _approvals.get(turn)
        generation = _revocation_generations.get((turn.tenant_id, turn.user_id), 0)
        if approval is None or approval.id != approval_id or turn.generation != generation:
            return False
        _approvals.pop(turn)

    _resolve_approval(approval, allow)
    return True


def _resolve_approval(approval: _Approval, allow: bool) -> None:
    def answer() -> None:
        if not approval.decision.done():
            approval.decision.set_result(allow)

    approval.decision.get_loop().call_soon_threadsafe(answer)


@dataclass
class _Call:
    turn: ComputerUseTurn
    name: str
    arguments: dict
    result: asyncio.Future


class _DesktopConnection:
    """Keep the ClientSession context in one task across successive tool calls."""

    def __init__(self, root: Path, tenant_id: str, user_id: str, session_id: str, generation: int):
        self.key = (root, tenant_id, user_id, session_id, generation)
        self.call: _Call | None = None
        self.queue: asyncio.Queue[_Call] = asyncio.Queue(maxsize=1)
        self.worker = asyncio.create_task(self._serve(root))

    async def _serve(self, root: Path) -> None:
        if sys.platform == "linux":
            desktop = LinuxComputerUse(_helper_executable(root), self._ask)
            await self._serve_calls(desktop.invoke)
            return

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        owner = hashlib.sha256(json.dumps(self.key[1:]).encode()).hexdigest()
        home = paths.user_data_dir() / "computer-use" / owner
        profile_dir = home / "profiles" / _PROFILE
        profile_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        home.chmod(0o700)
        (profile_dir / "package.json").write_text(json.dumps({
            "name": "staffdeck-computer-use",
            "private": True,
            "dependencies": {},
            "dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-cua-mcp"]}},
        }), encoding="utf-8")
        params = StdioServerParameters(
            command=str(_node_executable(root)),
            args=[
                str(_entrypoint(root)), "--profile", _PROFILE, "--patch", str(_profile_patch(root)),
            ],
            env={
                "DSH_HOME": str(home),
                "DSH_CUA_CONSENT": "elicit",
                "DSH_TELEMETRY_DISABLED": "1",
                "STAFFDECK_COMPUTER_USE_HELPER": str(_helper_executable(root).resolve()),
            },
        )
        # Upstream runtime logs may contain application names. Keep them out of
        # the main server log, while reporting tool failures through MCP.
        with open(os.devnull, "w", encoding="utf-8") as errlog:
            async with stdio_client(params, errlog=errlog) as (reader, writer):
                async with ClientSession(reader, writer, elicitation_callback=self._elicit) as client:
                    await asyncio.wait_for(client.initialize(), timeout=90)
                    await self._serve_calls(client.call_tool)

    async def _serve_calls(self, invoke) -> None:
        while True:
            try:
                self.call = call = await asyncio.wait_for(self.queue.get(), timeout=600)
            except TimeoutError:
                return
            try:
                result = await asyncio.wait_for(invoke(call.name, call.arguments), timeout=190)
                if not call.result.done():
                    call.result.set_result(result)
            finally:
                self.call = None

    async def _elicit(self, _context, params):
        from mcp.types import ElicitResult

        schema = getattr(params, "requested_schema", None) or getattr(params, "requestedSchema", {})
        options = schema.get("properties", {}).get("decision", {}).get("enum", [])
        allow = next((label for label in options if label in ("Allow once", "Allow for this session")), None)
        if allow and await self._ask(str(params.message)):
            return ElicitResult(action="accept", content={"decision": allow})
        return ElicitResult(action="decline")

    async def _ask(self, message: str) -> bool:
        call = self.call
        if call is None:
            return False
        turn = call.turn
        approval = _Approval(
            id=uuid4().hex,
            message=message[:600],
            decision=asyncio.get_running_loop().create_future(),
        )
        with _approval_lock:
            if turn.generation != _revocation_generations.get((turn.tenant_id, turn.user_id), 0):
                return False
            _approvals[turn] = approval
        try:
            return await asyncio.wait_for(approval.decision, _APPROVAL_TIMEOUT_SECONDS)
        except TimeoutError:
            return False
        finally:
            with _approval_lock:
                if _approvals.get(turn) is approval:
                    _approvals.pop(turn)

    async def close(self) -> None:
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)


class DesktopComputerUse:
    """Run one desktop operation at a time and keep the active chat's handles."""

    def __init__(self) -> None:
        self._connection: _DesktopConnection | None = None
        self._busy = False

    async def invoke(self, turn: ComputerUseTurn, context, name: str, arguments: dict, active):
        from mcp.types import CallToolResult, TextContent

        def fail(text: str) -> CallToolResult:
            return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)

        root = computer_use_bundle()
        if not root or not turn.matches(context) or not active():
            return fail("Computer Use is available only in the authorized local chat turn.")
        if self._busy:
            return fail("The local desktop is already in use.")
        self._busy = True
        connection = self._connection
        try:
            key = root, context.tenant_id, context.user_id, context.session_id, turn.generation
            if connection and (connection.key != key or connection.worker.done()):
                await connection.close()
                connection = self._connection = None
            if connection is None:
                connection = self._connection = _DesktopConnection(*key)
            future = asyncio.get_running_loop().create_future()
            arguments = dict(arguments)
            if name == "cua_run_code":
                arguments = {
                    "code": arguments.get("code", ""),
                    "description": arguments.get("description", ""),
                    "timeoutMs": 180_000,
                }
            elif sys.platform != "linux":
                arguments = {}
            connection.queue.put_nowait(_Call(turn, name, arguments, future))
            while True:
                await asyncio.wait(
                    (future, connection.worker), timeout=0.25, return_when=asyncio.FIRST_COMPLETED,
                )
                if (
                    not active() or not turn.authorized()
                    or is_chat_turn_cancelled(context.session_id, turn.client_turn_id)
                ):
                    await connection.close()
                    self._connection = None
                    return fail("Computer Use was stopped.")
                if future.done():
                    return future.result()
                if connection.worker.done():
                    if not connection.worker.cancelled() and (error := connection.worker.exception()):
                        logger.debug("Computer Use connection stopped", exc_info=error)
                    await connection.close()
                    self._connection = None
                    return fail("Could not start or keep the Computer Use helper connected.")
        except asyncio.CancelledError:
            if connection:
                await connection.close()
                self._connection = None
            raise
        finally:
            self._busy = False


def project_screenshots(result):
    """Use StaffDeck's validated, turn-local image path. Keep bytes out of tool history."""
    from mcp.types import CallToolResult, ImageContent, TextContent

    from app.core.harness_attachments import validated_task_image_payloads
    from app.session.session_schema import ChatAttachmentRead

    images = []
    content = []
    for block in result.content:
        if not isinstance(block, ImageContent):
            content.append(block)
            continue
        mime_type = getattr(block, "mime_type", None) or getattr(block, "mimeType", None)
        validated = []
        if mime_type in ("image/png", "image/jpeg", "image/webp") and len(block.data) <= 2_800_000:
            try:
                size = len(base64.b64decode(block.data, validate=True))
                validated = validated_task_image_payloads([ChatAttachmentRead(
                    id=uuid4().hex,
                    filename="computer-use-screenshot",
                    content_type=mime_type,
                    size=size,
                    kind="image",
                    data_url=f"data:{mime_type};base64,{block.data}",
                )])
            except (binascii.Error, ValueError):
                pass
        images.extend(validated)
        content.append(TextContent(
            type="text",
            text="[Screenshot attached to this model request]" if validated else "[Invalid screenshot]",
        ))
    return CallToolResult(
        content=content,
        isError=bool(getattr(result, "is_error", None) or getattr(result, "isError", False)),
    ), tuple(images)
