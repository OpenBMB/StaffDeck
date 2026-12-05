"""Run smoke checks from copies extracted from the installer artifacts."""

import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "packaging" / "out"


def run(*args, cwd=ROOT, env=None, timeout=600):
    print("Package QA:", Path(str(args[0])).name, flush=True)
    subprocess.run([str(arg) for arg in args], cwd=cwd, env=env, check=True, timeout=timeout)


def smoke(server, cli):
    assert server.is_file() and cli.is_file()
    run(sys.executable, ROOT / "packaging/smoke_oss.py", "--server", server, "--cli", cli,
        "--restart-with-cli", "--qa-features", timeout=1000)


def native_tools(payload):
    assert payload.is_dir()
    env = dict(
        os.environ, STAFFDECK_TEST_NATIVE_COMPUTER_USE="1",
        STAFFDECK_COMPUTER_USE_ROOT=str(payload), ULTRARAG_DOTENV=os.devnull,
    )
    if sys.platform == "linux":
        env["STAFFDECK_TEST_GUI_PYTHON"] = "/usr/bin/python3"
    run(sys.executable, "-m", "pytest", "-q", "-rs",
        "backend/tests/test_computer_use_native.py", env=env)


def verify_installer(directory):
    if sys.platform == "darwin":
        image = OUT / f"StaffDeck-macos-{platform.machine()}.dmg"
        mount = directory / "dmg"
        mount.mkdir()
        run("hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, image)
        try:
            app = directory / "StaffDeck.app"
            run("ditto", mount / "StaffDeck.app", app)
        finally:
            run("hdiutil", "detach", mount)
        run("codesign", "--verify", "--deep", "--strict", app)
        native = app / "Contents" / "MacOS"
        smoke(native / "staffdeck", native / "staffdeck-cli")
        return

    if sys.platform == "win32":
        location = directory / "StaffDeck"
        run(OUT / "StaffDeck-windows-x64-setup.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES",
            "/NORESTART", "/SP-", f"/DIR={location}")
        smoke(location / "staffdeck.exe", location / "staffdeck-cli.exe")
        native_tools(location / "computer-use")
        return

    deb = directory / "deb"
    run("dpkg-deb", "-x", OUT / "StaffDeck-linux-x86_64.deb", deb)
    binary = deb / "opt/staffdeck"
    smoke(binary / "staffdeck", binary / "staffdeck-cli")
    run(OUT / "StaffDeck-linux-x86_64.AppImage", "--appimage-extract", cwd=directory)
    image = directory / "squashfs-root"
    smoke(image / "AppRun", image / "usr/bin/staffdeck-cli")
    native_tools(image / "usr/lib/staffdeck/computer-use")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="staffdeck-installed-qa-") as tmp:
        verify_installer(Path(tmp))
