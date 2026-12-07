"""Run smoke checks from copies extracted from the installer artifacts."""

import os
import platform
import plistlib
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


def verify_computer_use_payload(payload: Path) -> None:
    platform_files = {
        "darwin": ("node", "staffdeck-cua.patch.yml", "StaffDeck Computer Use.app/Contents/Info.plist"),
        "win32": ("node.exe", "staffdeck-cua-windows.patch.yml", "windows/StaffDeck Computer Use.exe"),
        "linux": ("staffdeck-computer-use",),
    }
    required = platform_files[sys.platform]
    foreign = {
        name.split("/")[0]
        for system, paths in platform_files.items()
        if system != sys.platform
        for name in paths
    }
    missing = [name for name in required if not (payload / name).is_file()]
    unexpected = sorted(name for name in foreign if (payload / name).exists())
    if missing or unexpected:
        raise RuntimeError(
            f"Invalid desktop payload for {sys.platform}: missing={missing}, unexpected={unexpected}"
        )
    if sys.platform == "darwin":
        bundle = payload / "StaffDeck Computer Use.app"
        metadata = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
        if metadata.get("CFBundleIdentifier") != "ai.staffdeck.desktop.computer-use":
            raise RuntimeError("The macOS installer has the wrong desktop helper identity.")
        run("codesign", "--verify", "--deep", "--strict", bundle)
    print(f"Verified StaffDeck Computer Use payload for {sys.platform}/{platform.machine()}", flush=True)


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


def stop_windows_test_helper(payload: Path) -> None:
    # The shared helper can outlive its last client and hold the test DLLs open.
    # Stop only the executable from this disposable installation.
    helper = payload / "windows/StaffDeck Computer Use.exe"
    script = """
$helpers = Get-Process -Name 'StaffDeck Computer Use' -ErrorAction SilentlyContinue |
  Where-Object { $_.Path -eq $env:STAFFDECK_QA_HELPER_PATH }
foreach ($helper in $helpers) {
  if ($helper.HasExited) { continue }
  $helper.Kill()
  if (-not $helper.WaitForExit(10000)) {
    throw 'The Windows test helper is still running.'
  }
}
"""
    run("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script,
        env={**os.environ, "STAFFDECK_QA_HELPER_PATH": str(helper.resolve())}, timeout=25)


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
        verify_computer_use_payload(app / "Contents/Resources/computer-use")
        native = app / "Contents" / "MacOS"
        smoke(native / "staffdeck", native / "staffdeck-cli")
        return

    if sys.platform == "win32":
        location = directory / "StaffDeck"
        log = directory / "staffdeck-setup.log"
        installer = OUT / "StaffDeck-windows-x64-setup.exe"
        quiet = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/LOG={log}"]
        try:
            run(installer, *quiet, f"/DIR={location}")
        except subprocess.CalledProcessError:
            if log.is_file():
                lines = log.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                end = next((i for i, line in enumerate(lines) if "Rolling back changes." in line), len(lines))
                print("Windows installer diagnostic:", flush=True)
                print("\n".join(lines[max(0, end - 24):end]), flush=True)
            raise
        payload = location / "computer-use"
        verify_computer_use_payload(payload)
        smoke(location / "staffdeck.exe", location / "staffdeck-cli.exe")
        try:
            native_tools(payload)
        finally:
            stop_windows_test_helper(payload)
        return

    deb = directory / "deb"
    run("dpkg-deb", "-x", OUT / "StaffDeck-linux-x86_64.deb", deb)
    binary = deb / "opt/staffdeck"
    verify_computer_use_payload(binary / "computer-use")
    smoke(binary / "staffdeck", binary / "staffdeck-cli")
    run(OUT / "StaffDeck-linux-x86_64.AppImage", "--appimage-extract", cwd=directory)
    image = directory / "squashfs-root"
    payload = image / "usr/lib/staffdeck/computer-use"
    verify_computer_use_payload(payload)
    smoke(image / "AppRun", image / "usr/bin/staffdeck-cli")
    native_tools(payload)


if __name__ == "__main__":
    runner_temp = os.environ.get("RUNNER_TEMP") if sys.platform == "win32" else None
    with tempfile.TemporaryDirectory(prefix="sd-qa-", dir=runner_temp) as tmp:
        verify_installer(Path(tmp))
