"""lark-cli 二进制供给。

**懒加载**：首次执行飞书能力时才下载对应平台的原生程序。已经配置或下载过的
程序直接复用。

解析顺序：
1. ``lark_cli_binary_path``：管理员显式指定（离线部署走这条）。若路径指向官方
   npm 启动脚本，使用同包内的原生二进制。
2. 受管副本：``user_data_dir()/lark_cli/runtime/node_modules/@larksuite/cli/bin/``，
   存在即直接使用，无任何网络动作。
3. 自动安装（``lark_cli_auto_install`` 为真时）：下载官方原生发布资产并校验。

版本和 SHA-256 来自同一个官方发布。只提取预期的可执行文件，验证成功后
再放入受管目录。

并发安全：进程内 RLock + 跨进程文件锁，模式照抄 general_skills/runtime_env.py。
"""

from __future__ import annotations

import platform
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from app import paths
from app.config import get_settings
from app.native_cli import NativeCliArchiveError, extract_binary, provision_file_lock
from app.native_cli import download_verified_archive as _download_verified_archive

PINNED_VERSION = "1.0.100"
_BINARY_NAME = "lark-cli.exe" if sys.platform == "win32" else "lark-cli"
_PREPARE_LOCK = threading.RLock()
_RELEASE_SHA256 = {
    "darwin-amd64.tar.gz": "7f5d442e5da3ae62b03a5b552880b651637b16b2eed91b588afaca6d72a6643a",
    "darwin-arm64.tar.gz": "d068a27f608335016a8a7fb1b3cd1fccfb96bda92075a027e2bf1c4c23134e30",
    "linux-amd64.tar.gz": "cd7363f731c9e5dd2becd909837922cffea8aad229d581a84eb13c6aa0ce6808",
    "linux-arm64.tar.gz": "166e95ffaec34f82123f50316480250329884c09e71a6f92313047e2c5c3fa5d",
    "linux-riscv64.tar.gz": "44ac87c24dab31c840abf0c7fe7cd7ad5b88b5b72b876c5fac866527b0d48022",
    "windows-amd64.zip": "93118ca1992b4e5f1a40c14301f6fbde703d5e9160a9113099e409b4bd1c1d8d",
    "windows-arm64.zip": "69bdaad4925567165086109b2ee02352dc81dc6b90e994095b14638e5cb8709e",
}


LarkCliProvisionError = NativeCliArchiveError


def install_root() -> Path:
    return paths.user_data_dir() / "lark_cli" / "runtime"


def _managed_binary_path() -> Path:
    return install_root() / "node_modules" / "@larksuite" / "cli" / "bin" / _BINARY_NAME


def ensure_lark_cli() -> Path:
    """返回可执行的 lark-cli 路径；必要时自动安装。"""

    configured = str(get_settings().lark_cli_binary_path or "").strip()
    if configured:
        binary = Path(configured).expanduser()
        if not binary.is_file():
            raise LarkCliProvisionError(
                f"lark_cli_binary_path 指向的文件不存在：{binary}"
            )
        resolved = binary.resolve()
        if resolved.parts[-4:] == ("@larksuite", "cli", "scripts", "run.js"):
            native = resolved.parents[1] / "bin" / _BINARY_NAME
            if not native.is_file():
                raise LarkCliProvisionError("已配置 lark-cli 的 npm 启动脚本，但同包内缺少原生程序。")
            return native
        return binary
    binary = _managed_binary_path()
    if binary.is_file():
        return binary
    if not get_settings().lark_cli_auto_install:
        raise LarkCliProvisionError(
            "lark-cli 未安装且自动安装已关闭；请手动安装后配置 lark_cli_binary_path。"
        )
    with _PREPARE_LOCK, provision_file_lock(paths.user_data_dir() / "lark-cli-provision.lock"):
        if binary.is_file():
            return binary
        _install_managed_copy()
    if not binary.is_file():
        raise LarkCliProvisionError("lark-cli 安装流程结束但未找到二进制。")
    return binary


def _install_managed_copy() -> None:
    system = "windows" if sys.platform == "win32" else sys.platform
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    extension = "zip" if system == "windows" else "tar.gz"
    variant = f"{system}-{arch}.{extension}"
    expected = _RELEASE_SHA256.get(variant)
    if expected is None:
        raise LarkCliProvisionError(f"未提供适用于 {system}/{machine} 的 lark-cli 原生程序。")

    filename = f"lark-cli-{PINNED_VERSION}-{variant}"
    urls = (
        f"https://github.com/larksuite/cli/releases/download/v{PINNED_VERSION}/{filename}",
        f"https://registry.npmmirror.com/-/binary/lark-cli/v{PINNED_VERSION}/{filename}",
    )
    binary = _managed_binary_path()
    try:
        binary.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".lark-cli-", dir=binary.parent) as temporary:
            archive = Path(temporary) / filename
            for url in urls:
                try:
                    _download_verified_archive(url, archive, expected)
                    break
                except (OSError, requests.exceptions.RequestException, LarkCliProvisionError):
                    continue
            else:
                raise LarkCliProvisionError("无法下载或校验官方 lark-cli 安装包。")
            extracted = Path(temporary) / _BINARY_NAME
            extract_binary(archive, extracted, _BINARY_NAME)
            extracted.chmod(0o755)
            extracted.replace(binary)
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise LarkCliProvisionError("无法解包或安装 lark-cli 原生程序。") from exc
