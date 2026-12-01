"""Stage the separately versioned Computer Use runtime for the macOS installer."""

from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

NODE_VERSION = "24.22.3"
NODE_ARCHIVES = {
    "arm64": ("arm64", "1d64136c8a43d648d1b3bad10797a4c995b1ca032d2bde8799de43b37f058fe5"),
    "x86_64": ("x64", "4daeec962855c1a6e66cda398a25037319dc1bbd4a0939188b3547afbbfb6490"),
}
PACKAGING = Path(__file__).resolve().parent
HELPER_NAME = "StaffDeck Computer Use"
HELPER_IDENTIFIER = "ai.staffdeck.desktop.computer-use"


def stage_node(destination: Path, arch: str) -> None:
    node_arch, expected_sha = NODE_ARCHIVES[arch]
    archive_root = f"node-v{NODE_VERSION}-darwin-{node_arch}"
    url = f"https://r2.nodejs.org/download/release/v{NODE_VERSION}/{archive_root}.tar.xz"
    with tempfile.TemporaryFile() as archive:
        with urlopen(url, timeout=90) as remote:
            shutil.copyfileobj(remote, archive)
        archive.seek(0)
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
        if digest != expected_sha:
            raise RuntimeError("Computer Use Node archive checksum does not match")
        archive.seek(0)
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


def prune_unused_native_products(destination: Path, arch: str) -> None:
    # The upstream CLI ships every profile's dependencies. Our standalone
    # profile does not load the office preview or speech providers.
    dependencies = destination / "node_modules"
    for pattern in (
        "@deepseek-ai/libreoffice-kit", "@deepseek-ai/libreoffice-kit-darwin-*",
        "sherpa-onnx-darwin-*",
    ):
        for path in dependencies.glob(pattern):
            shutil.rmtree(path)
    office_cli = dependencies / ".bin/dsoffice"
    if office_cli.is_symlink() and not office_cli.exists():
        office_cli.unlink()
    node_arch, _ = NODE_ARCHIVES[arch]
    pty_prebuilds = dependencies / "node-pty/prebuilds"
    for path in pty_prebuilds.glob("darwin-*"):
        if path.name != f"darwin-{node_arch}":
            shutil.rmtree(path)


def stage(destination: Path, arch: str) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    stage_node(destination, arch)
    shutil.copyfile(PACKAGING / "computer-use-package.json", destination / "package.json")
    shutil.copyfile(
        PACKAGING / "computer-use-package-lock.json", destination / "package-lock.json",
    )
    env = dict(os.environ, PATH=f"{destination}{os.pathsep}{os.environ.get('PATH', '')}")
    subprocess.run(
        ["npm", "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund"],
        cwd=destination,
        env=env,
        check=True,
    )
    prune_unused_native_products(destination, arch)
    stage_native_helper(destination, arch)
    shutil.copyfile(PACKAGING / "staffdeck-cua.patch.yml", destination / "staffdeck-cua.patch.yml")
    entry = destination / "node_modules/@deepseek-ai/dsh/lib/bin.js"
    subprocess.run([str(destination / "node"), str(entry), "--version"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--arch", required=True, choices=NODE_ARCHIVES)
    args = parser.parse_args()
    stage(args.destination.resolve(), args.arch)
