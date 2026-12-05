"""Exercise real desktop input and screenshot readback on the platform runners."""

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app import computer_use

TITLE = "StaffDeck Computer Use Acceptance"
TYPED_TEXT = "StaffDeck 123!"
FIXTURE = """
import json
import sys
import tkinter as tk
from pathlib import Path

receipt = Path(sys.argv[1])
control = receipt.with_suffix(".control")
ack = receipt.with_suffix(".ack")
root = tk.Tk(className="StaffDeckAcceptance")
root.title("StaffDeck Computer Use Acceptance")
root.geometry("420x230+50+50")
root.configure(background="#174667")
root.attributes("-topmost", True)
clicks = 0
text = tk.StringVar()
entry = tk.Entry(root, textvariable=text)
entry.place(x=25, y=140, width=360, height=44)

def report(*args):
    temporary = receipt.with_suffix(".tmp")
    temporary.write_text(json.dumps({"clicks": clicks, "typed": text.get()}), encoding="utf-8")
    try:
        temporary.replace(receipt)
    except PermissionError:
        root.after(30, report)

def clicked():
    global clicks
    clicks += 1
    entry.focus_force()
    report()

overlay = None

def respond_to_control():
    global overlay
    if control.is_file():
        command = control.read_text(encoding="utf-8")
        if command == "cover":
            overlay = tk.Toplevel(root)
            overlay.geometry(root.geometry())
            overlay.attributes("-topmost", True)
            overlay.update()
            overlay.lift()
            overlay.focus_force()
        elif command == "uncover":
            overlay.destroy()
            entry.focus_force()
        elif command == "resize":
            root.geometry("440x245+50+50")
            root.update()
        control.unlink()
        ack.write_text(command, encoding="utf-8")
    root.after(30, respond_to_control)

button = tk.Button(root, text="Count Click", command=clicked)
button.place(x=25, y=35, width=360, height=86)
text.trace_add("write", report)
root.update()
entry.focus_force()
root.after(300, report)
root.after(30, respond_to_control)
root.mainloop()
"""


@pytest.mark.skipif(
    os.environ.get("STAFFDECK_TEST_NATIVE_COMPUTER_USE") != "1",
    reason="needs the staged Computer Use helper and a real interactive desktop",
)
def test_native_computer_use_observes_click_and_typing(monkeypatch, tmp_path):
    from PIL import Image

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "staffdeck-data"))

    async def exercise():
        assert computer_use.computer_use_bundle(), "The staged Computer Use payload was not found."
        bridge = computer_use.DesktopComputerUse()
        turn = computer_use.ComputerUseTurn("native-test", "owner", "turn")
        other = computer_use.ComputerUseTurn("native-test", "other", "turn")
        context = SimpleNamespace(
            tenant_id="native-test", user_id="owner", session_id="desktop", channel="web",
        )
        process = None
        receipt = tmp_path / "receipt.json"

        async def change_window(command):
            ack = receipt.with_suffix(".ack")
            ack.unlink(missing_ok=True)
            receipt.with_suffix(".control").write_text(command, encoding="utf-8")
            async with asyncio.timeout(6):
                while not ack.is_file() or ack.read_text(encoding="utf-8") != command:
                    await asyncio.sleep(0.04)

        async def wait_for(pred):
            async with asyncio.timeout(12):
                while True:
                    if process.poll() is not None:
                        raise AssertionError("The disposable desktop test window exited early.")
                    try:
                        value = json.loads(receipt.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        value = None
                    if value and pred(value):
                        return value
                    await asyncio.sleep(0.1)

        async def call(name, arguments=None, *, allow=None, error=False):
            work = asyncio.create_task(bridge.invoke(
                turn, context, name, arguments or {}, lambda: True,
            ))
            async with asyncio.timeout(100):
                while not work.done():
                    approval = computer_use.pending_approval(turn)
                    if approval:
                        assert allow is not None
                        assert "control" in approval["message"].lower()
                        assert not computer_use.answer_approval(other, approval["id"], True)
                        assert computer_use.answer_approval(turn, approval["id"], allow)
                        allow = None
                    await asyncio.sleep(0.02)
                result = await work
            assert bool(getattr(result, "is_error", False)) == error, \
                "\n".join(getattr(item, "text", item.type) for item in result.content)
            return result

        async def windows_code(code, **options):
            return await call("cua_run_code", {"code": code, "description": "Test fixture"}, **options)

        def inspect_image(result):
            _, projected = computer_use.project_screenshots(result)
            assert len(projected) == 1, result
            data = base64.b64decode(projected[0].data_url.split(",", 1)[1], validate=True)
            with Image.open(io.BytesIO(data)) as image:
                assert image.width >= 280 and image.height >= 180
                colors = image.convert("RGB").getcolors(maxcolors=image.width * image.height)
                assert any(count >= 1400 and color == (23, 70, 103) for count, color in colors)
            return data

        try:
            await call("cua_get_api_reference")
            if sys.platform == "win32":
                result = await windows_code("inspect(JSON.stringify(await cua.getCapabilities()))")
                capabilities = json.loads(result.content[0].text)
                assert capabilities["platform"] == "windows", capabilities
                if capabilities["sessionLocked"] is not False:
                    pytest.skip("The Windows runner did not provide an unlocked input desktop.")

            script = tmp_path / "fixture.py"
            script.write_text(FIXTURE, encoding="utf-8")
            fixture_python = os.environ.get("STAFFDECK_TEST_GUI_PYTHON", sys.executable)
            process = subprocess.Popen([fixture_python, str(script), str(receipt)])
            await wait_for(lambda value: value == {"clicks": 0, "typed": ""})
            if sys.platform == "win32":
                await windows_code(
                    f"var qaApp = await cua.getApp({json.dumps(fixture_python)});"
                    " await qaApp.activate(); var qaWindows = await qaApp.getWindows();"
                    f" var qaTarget = qaWindows.find(w => w.title === {json.dumps(TITLE)});"
                    " if (!qaTarget) throw new Error('The QA fixture window was not found');"
                    " var qaWindow = await qaApp.getWindow(qaTarget.windowId);",
                    allow=True,
                )
                before = inspect_image(await windows_code("inspect(await qaWindow.getScreenshot())"))
                await windows_code(
                    "var clickResult = await qaWindow.click([400, 350], {relative:true});"
                    " if (!clickResult.dispatched) throw new Error('Click not dispatched');"
                )
            else:
                await call("cua_screenshot", error=True)
                listed = json.loads((await call("cua_list_windows")).content[0].text)
                target = next(window for window in listed if window["title"] == TITLE)
                selection = {"window_id": target["window_id"]}
                await call("cua_select_window", selection, allow=False, error=True)
                await call("cua_select_window", selection, error=True)
                await call("cua_screenshot", error=True)
                computer_use.revoke_computer_use(turn.tenant_id, turn.user_id)
                turn = computer_use.ComputerUseTurn("native-test", "owner", "new-turn")
                await call("cua_select_window", selection, allow=True)
                before = inspect_image(await call("cua_screenshot"))
                await change_window("cover")
                await call("cua_click", {"x": 110, "y": 80}, error=True)
                await call("cua_type_text", {"text": "Wrong window"}, error=True)
                await wait_for(lambda value: value == {"clicks": 0, "typed": ""})
                await change_window("uncover")
                await change_window("resize")
                await call("cua_click", {"x": 110, "y": 80}, error=True)
                await wait_for(lambda value: value == {"clicks": 0, "typed": ""})
                before = inspect_image(await call("cua_screenshot"))
                await call("cua_click", {"x": 110, "y": 80})

            await wait_for(lambda value: value == {"clicks": 1, "typed": ""})
            typed_text = TYPED_TEXT
            if sys.platform == "win32":
                typed_text += " 北辰"
                await windows_code(
                    f"var typeResult = await qaWindow.typeText({json.dumps(typed_text)});"
                    " if (!typeResult.dispatched) throw new Error('Typing not dispatched');"
                )
                after = inspect_image(await windows_code("inspect(await qaWindow.getScreenshot())"))
            else:
                await call("cua_type_text", {"text": "Unsupported 🧪"}, error=True)
                await wait_for(lambda value: value == {"clicks": 1, "typed": ""})
                await call("cua_type_text", {"text": TYPED_TEXT})
                after = inspect_image(await call("cua_screenshot"))
            await wait_for(lambda value: value == {"clicks": 1, "typed": typed_text})
            assert before != after
        finally:
            if bridge._connection:
                await bridge._connection.close()
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)

    asyncio.run(exercise())
