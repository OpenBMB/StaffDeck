"""Stage the separately versioned Computer Use runtime for macOS and Windows."""

from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree
from zipfile import ZipFile

NODE_VERSION = "24.22.3"
NODE_ARCHIVES = {
    "arm64": ("arm64", "1d64136c8a43d648d1b3bad10797a4c995b1ca032d2bde8799de43b37f058fe5"),
    "x86_64": ("x64", "4daeec962855c1a6e66cda398a25037319dc1bbd4a0939188b3547afbbfb6490"),
}
WINDOWS_NODE_SHA = "e612af99f626ab415ea225af6bce5c971feb448cb5cae250bb1c3fa50c5f7d9f"
WINDOWS_SOURCE_TAG = "dsh-v0.2.3-alpha.3"
WINDOWS_SOURCE_COMMIT = "841f76d3c51966375ebed9b25512ebce4ac02079"
WINDOWS_SOURCE_PATH = "packages/experimental/cua-windows/native"
PACKAGING = Path(__file__).resolve().parent
HELPER_NAME = "StaffDeck Computer Use"
HELPER_IDENTIFIER = "ai.staffdeck.desktop.computer-use"


def stage_node(destination: Path, arch: str, system: str = "darwin") -> None:
    node_arch, expected_sha = NODE_ARCHIVES[arch]
    if system == "win32":
        archive_root = f"node-v{NODE_VERSION}-win-{node_arch}"
        filename = f"{archive_root}.zip"
        expected_sha = WINDOWS_NODE_SHA
    else:
        archive_root = f"node-v{NODE_VERSION}-darwin-{node_arch}"
        filename = f"{archive_root}.tar.xz"
    url = f"https://r2.nodejs.org/download/release/v{NODE_VERSION}/{filename}"
    with tempfile.TemporaryFile() as archive:
        with urlopen(url, timeout=90) as remote:
            shutil.copyfileobj(remote, archive)
        archive.seek(0)
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
        if digest != expected_sha:
            raise RuntimeError("Computer Use Node archive checksum does not match")
        archive.seek(0)
        if system == "win32":
            with ZipFile(archive) as package:
                for source, target in (("node.exe", "node.exe"), ("LICENSE", "LICENSE.node")):
                    with package.open(f"{archive_root}/{source}") as entry:
                        with (destination / target).open("wb") as output:
                            shutil.copyfileobj(entry, output)
            return
        with tarfile.open(fileobj=archive, mode="r:xz") as package:
            for source, target in (("bin/node", "node"), ("LICENSE", "LICENSE.node")):
                entry = package.extractfile(f"{archive_root}/{source}")
                if entry is None:
                    raise RuntimeError(f"Missing Node runtime file {source}")
                with entry, (destination / target).open("wb") as output:
                    shutil.copyfileobj(entry, output)
    (destination / "node").chmod(0o755)


def stage_native_helper(destination: Path, arch: str) -> None:
    node_arch, _ = NODE_ARCHIVES[arch]
    native = destination / "node_modules/@deepseek-ai/dsh-cua-macos/native/bin"
    helpers = list((native / f"darwin-{node_arch}").glob("*/DSH Computer Use.app"))
    if len(helpers) != 1:
        raise RuntimeError(f"Expected one signed Computer Use helper for {arch}, found {len(helpers)}")
    upstream = helpers[0]
    verify = ["codesign", "--verify", "--deep", "--strict"]
    subprocess.run([*verify, str(upstream)], check=True)

    helper = destination / f"{HELPER_NAME}.app"
    if helper.exists():
        shutil.rmtree(helper)
    upstream.rename(helper)
    info = helper / "Contents/Info.plist"
    metadata = plistlib.loads(info.read_bytes())
    metadata.update(
        CFBundleName=HELPER_NAME,
        CFBundleDisplayName=HELPER_NAME,
        CFBundleIdentifier=HELPER_IDENTIFIER,
    )
    info.write_bytes(plistlib.dumps(metadata))
    # A stapled notary ticket applies to the upstream signature only.
    (helper / "Contents/CodeResources").unlink(missing_ok=True)
    identity = os.environ.get("MAC_SIGN_ID") or "-"
    signing = ["--timestamp=none"] if identity == "-" else ["--timestamp", "--options", "runtime"]
    subprocess.run(
        ["codesign", "--force", "--sign", identity, "--preserve-metadata=entitlements",
         *signing, str(helper)],
        check=True,
    )
    subprocess.run([*verify, str(helper)], check=True)
    shutil.rmtree(native)


def stage_windows_helper(destination: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="staffdeck-cua-windows-") as temp:
        source = Path(temp) / "upstream"
        subprocess.run([
            "git", "clone", "--filter=blob:none", "--sparse", "--single-branch", "--depth", "1",
            "--branch", WINDOWS_SOURCE_TAG, "https://github.com/deepseek-ai/deepseek-harness.git",
            str(source),
        ], check=True)
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
        if commit != WINDOWS_SOURCE_COMMIT:
            raise RuntimeError("Windows Computer Use source does not match the pinned release")
        subprocess.run(["git", "sparse-checkout", "set", WINDOWS_SOURCE_PATH], cwd=source, check=True)
        project = source / WINDOWS_SOURCE_PATH / "entry/CuaWindows.csproj"
        document = ElementTree.parse(project)
        name = document.find("./PropertyGroup/AssemblyName")
        if name is None or name.text != "dsh-cua-windows":
            raise RuntimeError("Windows Computer Use helper project changed")
        name.text = HELPER_NAME
        properties = document.find("./PropertyGroup")
        ElementTree.SubElement(properties, "AssemblyTitle").text = HELPER_NAME
        ElementTree.SubElement(properties, "Product").text = HELPER_NAME
        document.write(project, encoding="utf-8")

        output = destination / "windows"
        if output.exists():
            shutil.rmtree(output)
        packages = Path(temp) / "nuget"
        subprocess.run([
            "dotnet", "publish", str(project), "--nologo", "--configuration", "Release",
            "--runtime", "win-x64", "--self-contained", "true", "--output", str(output),
            "-p:EnableWindowsTargeting=true", "-p:RestoreLockedMode=true",
        ], env={**os.environ, "NUGET_PACKAGES": str(packages)}, check=True)
        if not (output / f"{HELPER_NAME}.exe").is_file():
            raise RuntimeError("The Windows Computer Use executable is missing")
        shutil.copyfile(source / "LICENSE", output / "LICENSE.DeepSeek-Harness")
        for file in packages.glob("*/*/*"):
            if file.is_file() and ("license" in file.name.lower() or "notices" in file.name.lower()):
                name = f"{file.parents[1].name}-{file.parent.name}-{file.name}"
                (output / "licenses").mkdir(exist_ok=True)
                shutil.copyfile(file, output / "licenses" / name)


def stage_linux_helper(destination: Path) -> None:
    flags = subprocess.check_output([
        "pkg-config", "--cflags", "--libs", "x11", "xcomposite", "xtst", "xkbcommon",
    ], text=True)
    compiler = shlex.split(os.environ.get("CC", "cc"))
    subprocess.run([
        *compiler, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
        str(PACKAGING / "staffdeck-computer-use-x11.c"), "-o",
        str(destination / "staffdeck-computer-use"), *shlex.split(flags),
    ], check=True)


def prune_unused_native_products(destination: Path, arch: str, system: str) -> None:
    # The upstream CLI ships every profile's dependencies. Our standalone
    # profile does not load the office preview or speech providers.
    dependencies = destination / "node_modules"
    speech_platform = "win" if system == "win32" else "darwin"
    for pattern in ("@deepseek-ai/libreoffice-kit*", f"sherpa-onnx-{speech_platform}-*"):
        for path in dependencies.glob(pattern):
            shutil.rmtree(path)
    for office_cli in (dependencies / ".bin").glob("dsoffice*"):
        office_cli.unlink()
    node_arch, _ = NODE_ARCHIVES[arch]
    pty_prebuilds = dependencies / "node-pty/prebuilds"
    for path in pty_prebuilds.glob(f"{system}-*"):
        if path.name != f"{system}-{node_arch}":
            shutil.rmtree(path)


def stage(destination: Path, arch: str, system: str = "darwin") -> None:
    if system == "win32" and arch != "x86_64":
        raise ValueError("The StaffDeck Windows installer currently targets x64.")
    destination.mkdir(parents=True, exist_ok=True)
    if system == "linux":
        stage_linux_helper(destination)
        return
    stage_node(destination, arch, system)
    shutil.copyfile(PACKAGING / "computer-use-package.json", destination / "package.json")
    shutil.copyfile(
        PACKAGING / "computer-use-package-lock.json", destination / "package-lock.json",
    )
    env = dict(os.environ, PATH=f"{destination}{os.pathsep}{os.environ.get('PATH', '')}")
    npm = "npm.cmd" if system == "win32" else "npm"
    subprocess.run(
        [npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund"],
        cwd=destination,
        env=env,
        check=True,
    )
    prune_unused_native_products(destination, arch, system)
    if system == "win32":
        stage_windows_helper(destination)
        patch = "staffdeck-cua-windows.patch.yml"
        node = "node.exe"
    else:
        stage_native_helper(destination, arch)
        patch = "staffdeck-cua.patch.yml"
        node = "node"
    shutil.copyfile(PACKAGING / patch, destination / patch)
    entry = destination / "node_modules/@deepseek-ai/dsh/lib/bin.js"
    subprocess.run([str(destination / node), str(entry), "--version"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--arch", required=True, choices=NODE_ARCHIVES)
    parser.add_argument("--platform", default="darwin", choices=("darwin", "win32", "linux"))
    args = parser.parse_args()
    stage(args.destination.resolve(), args.arch, args.platform)
