"""Provision the pinned DingTalk Workspace CLI for the host platform."""

from __future__ import annotations

import platform
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from tarfile import TarError
from zipfile import BadZipFile

import requests

from app import paths
from app.config import get_settings
from app.native_cli import (
    NativeCliArchiveError,
    download_verified_archive,
    extract_binary,
    provision_file_lock,
)

VERSION = "1.0.71"
_RELEASE_ROOT = f"https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/download/v{VERSION}"
_LOCK = threading.Lock()
_SHA256 = {
    "darwin-amd64.tar.gz": "15bdb5c6367ee4d61081d5162a2973e954193a6671f65596d16606ae72289796",
    "darwin-arm64.tar.gz": "9f6a33341bdcdeace1110c5067c0f54ab059037e26fd8b15258ce307c4ac7897",
    "linux-amd64.tar.gz": "5fbd26ca9861cefef071b02c0bde05826abb9bc48226bc4644d8f6d3d34dce2f",
    "linux-arm64.tar.gz": "615b8d5eea72961b008b4b5cbc7c734c6ef88e5d4615e0320deba067cd48d851",
    "windows-amd64.zip": "8d9e0f00d7f58104bbf523bde55fa3517086b1396ce3412d4a6b86ddb895bd56",
    "windows-arm64.zip": "11b284aac2a97537afda6acc07a0e7335dfb60be48f21f000eefc8b5aa36671b",
}


def ensure_dws() -> Path:
    settings = get_settings()
    if settings.dingtalk_cli_binary_path:
        binary = Path(settings.dingtalk_cli_binary_path).expanduser().resolve()
        if not binary.is_file():
            raise NativeCliArchiveError("钉钉命令行工具路径无效。")
        return binary
    system = "windows" if sys.platform == "win32" else sys.platform
    binary_name = "dws.exe" if system == "windows" else "dws"
    root = paths.user_data_dir() / "dingtalk_cli" / "runtime" / VERSION
    binary = root / binary_name
    if binary.is_file():
        return binary
    if not settings.dingtalk_cli_auto_install:
        raise NativeCliArchiveError("请配置可执行的钉钉命令行工具。")
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    extension = "zip" if system == "windows" else "tar.gz"
    variant = f"{system}-{arch}.{extension}"
    expected = _SHA256.get(variant)
    if not expected:
        raise NativeCliArchiveError("当前系统没有适用的钉钉命令行工具。")
    root.mkdir(parents=True, exist_ok=True)
    with _LOCK, provision_file_lock(root / "install.lock"):
        if binary.is_file():
            return binary
        filename = f"dws-{variant}"
        try:
            with TemporaryDirectory(prefix=".dws-", dir=root) as temporary:
                archive = Path(temporary) / filename
                download_verified_archive(f"{_RELEASE_ROOT}/{filename}", archive, expected)
                executable = Path(temporary) / binary_name
                extract_binary(archive, executable, binary_name)
                executable.chmod(0o755)
                executable.replace(binary)
        except (OSError, TarError, BadZipFile, requests.exceptions.RequestException) as exc:
            raise NativeCliArchiveError("无法下载钉钉命令行工具，请检查部署网络。") from exc
    return binary
