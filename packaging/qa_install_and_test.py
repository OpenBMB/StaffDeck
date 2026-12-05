"""Run smoke checks from copies extracted from the installer artifacts."""

import os
import hashlib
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
        log = directory / "staffdeck-setup.log"
        installer = OUT / "StaffDeck-windows-x64-setup.exe"
        quiet = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/LOG={log}"]
        if os.environ.get("STAFFDECK_QA_WINDOWS_NATIVE_ONLY") == "1":
            location = Path(os.environ["LOCALAPPDATA"]) / "Programs/StaffDeck"
            run(installer, *quiet)
            payload = location / "computer-use"
            print("Testing the native helper at the default installed path.", flush=True)
            try:
                native_tools(payload)
            except subprocess.CalledProcessError:
                diagnostic = payload / "windows/dsh-cua-windows.log"
                if diagnostic.exists():
                    print("Native helper log:", flush=True)
                    lines = diagnostic.read_text(encoding="utf-8", errors="replace").splitlines()
                    print("\n".join(line for line in lines[-30:]
                                    if not any(part in line.lower() for part in (
                                        "authorization", "password", "secret", "token",
                                    ))), flush=True)
                destination = Path(os.environ["RUNNER_TEMP"]) / "sdcu-reference"
                run(sys.executable, "packaging/stage_computer_use.py", destination,
                    "--platform", "win32", "--arch", "x86_64")
                def manifest(path):
                    return {p.relative_to(path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in path.rglob("*") if p.is_file() and p.suffix != ".log"}
                installed = manifest(payload / "windows")
                control = manifest(destination / "windows")
                print("Native file differences", {
                    "missing": sorted(control.keys() - installed.keys()),
                    "extra": sorted(installed.keys() - control.keys()),
                    "modified": sorted(k for k in installed.keys() & control.keys()
                                       if installed[k] != control[k]),
                }, flush=True)
                print("Testing the freshly staged control on the same runner.", flush=True)
                native_tools(destination)
                raise
            return
        try:
            run(installer, *quiet, f"/DIR={location}")
        except subprocess.CalledProcessError:
            if log.is_file():
                print("Windows installer diagnostic tail:", flush=True)
                print("\n".join(log.read_text(encoding="utf-8-sig", errors="replace")
                                .splitlines()[-35:]), flush=True)
            if os.environ.get("STAFFDECK_QA_DIAGNOSE_WINDOWS") != "1":
                raise
            location = Path(os.environ["LOCALAPPDATA"]) / "Programs/StaffDeck"
            print("Retrying the same installer at its default per-user location.", flush=True)
            try:
                run(installer, *quiet)
            except subprocess.CalledProcessError:
                if log.is_file():
                    print("\n".join(log.read_text(encoding="utf-8-sig", errors="replace")
                                    .splitlines()[-35:]), flush=True)
                raise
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
