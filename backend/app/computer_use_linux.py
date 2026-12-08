"""Window-scoped Computer Use operations for a local X11 desktop."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from mcp.types import CallToolResult, ImageContent, TextContent

from app import paths


def _tool(name: str, description: str, **properties: dict) -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


LINUX_TOOLS = [
    _tool("cua_get_api_reference", "Read the StaffDeck Linux desktop control API."),
    _tool("cua_list_windows", "Find visible application windows on the local desktop."),
    _tool("cua_select_window", "Request access to one listed window.", window_id={"type": "string"}),
    _tool("cua_screenshot", "Capture the approved window and return an image."),
    _tool(
        "cua_click", "Click a point in the last screenshot of the approved window.",
        x={"type": "integer", "minimum": 0}, y={"type": "integer", "minimum": 0},
    ),
    _tool(
        "cua_type_text", "Type text using the current keyboard layout into the approved window.",
        text={"type": "string", "minLength": 1, "maxLength": 200},
    ),
]

_API_REFERENCE = (
    "StaffDeck Computer Use on Linux uses window-scoped X11 tools. "
    "List windows, select one by its window_id, and capture it after approval. "
    "Click using pixels from the most recent screenshot, starting at the top left. "
    "The point must be visible in the selected window. Typing requires keyboard focus in that "
    "window. Send up to 200 printable characters produced by the current keyboard layout. "
    "Capture again to verify the result after input."
)


def local_x11_display() -> bool:
    return (
        os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland"
        and not os.environ.get("WAYLAND_DISPLAY")
        and re.fullmatch(r"(?:unix)?:\d+(?:\.\d+)?", os.environ.get("DISPLAY", "")) is not None
    )


@dataclass(frozen=True)
class Window:
    window_id: str
    app: str
    process_id: str
    title: str


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    image_width: int
    image_height: int


def _png(frame: Frame, rgb: bytes) -> bytes:
    row_size = frame.image_width * 3
    if (
        not 0 < frame.image_width <= frame.width
        or not 0 < frame.image_height <= frame.height
        or len(rgb) != row_size * frame.image_height
        or len(rgb) > 1_890_000
    ):
        raise ValueError("The window screenshot has invalid dimensions.")

    def chunk(name: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + name + data + struct.pack("!I", zlib.crc32(name + data))

    header = struct.pack("!IIBBBBB", frame.image_width, frame.image_height, 8, 2, 0, 0, 0)
    pixels = b"".join(b"\0" + rgb[i:i + row_size] for i in range(0, len(rgb), row_size))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(pixels, level=3))
        + chunk(b"IEND", b"")
    )


class LinuxComputerUse:
    def __init__(self, executable: Path, ask):
        self.executable = executable
        self.ask = ask
        self.window: Window | None = None
        self.frame: Frame | None = None
        self.denied: set[tuple[str, str, str]] = set()

    async def _native(self, *args: str, input_bytes: bytes | None = None) -> bytes:
        env = dict(os.environ)
        if paths.is_frozen():
            original = env.get("LD_LIBRARY_PATH_ORIG")
            if original:
                env["LD_LIBRARY_PATH"] = original
            else:
                env.pop("LD_LIBRARY_PATH", None)
        process = await asyncio.create_subprocess_exec(
            str(self.executable), *args,
            stdin=asyncio.subprocess.PIPE if input_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            output, error = await asyncio.wait_for(process.communicate(input_bytes), timeout=12)
        except (asyncio.CancelledError, TimeoutError):
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(process.communicate(), timeout=1)
            except TimeoutError:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await process.communicate()
            raise
        if process.returncode:
            raise RuntimeError(error.decode("utf-8", errors="replace").strip()[:400])
        return output

    async def _windows(self) -> list[Window]:
        output = await self._native("list")
        return [
            Window(*line.split("\t", 3)) for line in output.decode("utf-8", errors="replace").split("\n")
            if line
        ]

    async def _select(self, window_id: str) -> str:
        self.frame = None
        windows = await self._windows()
        target = next((window for window in windows if window.window_id == window_id), None)
        if target is None:
            raise ValueError("The window is unavailable. List the current windows and try again.")
        scope = target.window_id, target.app, target.process_id
        if self.window and self._target() == scope:
            return "This window is already approved. Capture it before interacting."
        self.window = None
        if scope in self.denied:
            raise ValueError("Window access was declined for this session.")
        label = " ".join((target.title or target.app).split())[:180]
        if not await self.ask(
            f'Allow StaffDeck Computer Use to read and control "{label}" ({target.app})?'
        ):
            self.denied.add(scope)
            raise ValueError("Window access was declined for this session.")
        self.window = target
        return "Window approved. Capture the window before interacting."

    def _target(self) -> tuple[str, str, str]:
        if self.window is None:
            raise ValueError("Select a window and get approval first.")
        return self.window.window_id, self.window.app, self.window.process_id

    async def invoke(self, name: str, arguments: dict) -> CallToolResult:
        try:
            if not local_x11_display():
                raise ValueError("StaffDeck Computer Use requires a local X11 desktop session.")
            match name:
                case "cua_get_api_reference":
                    message = _API_REFERENCE
                case "cua_list_windows":
                    windows = await self._windows()
                    message = json.dumps([
                        {"window_id": window.window_id, "app": window.app, "title": window.title}
                        for window in windows
                    ], ensure_ascii=False)
                case "cua_select_window":
                    message = await self._select(arguments.get("window_id", ""))
                case "cua_screenshot":
                    self.frame = None
                    output = await self._native("screenshot", *self._target())
                    dimensions, rgb = output.split(b"\n", 1)
                    frame = Frame(*map(int, dimensions.split()))
                    image = base64.b64encode(_png(frame, rgb)).decode("ascii")
                    self.frame = frame
                    return CallToolResult(content=[ImageContent(
                        type="image", data=image, mimeType="image/png",
                    )])
                case "cua_click":
                    frame = self.frame
                    x, y = arguments.get("x"), arguments.get("y")
                    if (
                        frame is None or type(x) is not int or type(y) is not int
                        or not 0 <= x < frame.image_width or not 0 <= y < frame.image_height
                    ):
                        raise ValueError("Click a point inside the window's most recent screenshot.")
                    await self._native(
                        "click", *self._target(), str(frame.width), str(frame.height),
                        str(x * frame.width // frame.image_width),
                        str(y * frame.height // frame.image_height),
                    )
                    self.frame = None
                    message = "Clicked. Take a fresh screenshot to verify."
                case "cua_type_text":
                    text = arguments.get("text")
                    if not isinstance(text, str) or not 1 <= len(text) <= 200 or not text.isprintable():
                        raise ValueError("Enter between 1 and 200 printable characters.")
                    text_input = " ".join(str(ord(character)) for character in text).encode("ascii")
                    await self._native("type", *self._target(), input_bytes=text_input)
                    self.frame = None
                    message = "Typed into the focused window. Take a screenshot to verify."
                case _:
                    raise ValueError("Unknown Linux Computer Use tool.")
            return CallToolResult(content=[TextContent(type="text", text=message)])
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            return CallToolResult(content=[TextContent(
                type="text", text=str(exc) or "The Linux Computer Use operation failed.",
            )], isError=True)
