"""Isolate DingTalk authorization and commands to one StaffDeck user."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Event, Lock, Thread, Timer
from urllib.parse import parse_qs, urlsplit

from app import paths
from app.config import get_settings
from app.dingtalk_cli.provision import ensure_dws
from app.native_cli import NativeCliArchiveError

_LOGIN_TIMEOUT = 930
_MAX_OUTPUT = 2 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9_.@-]{1,160}")


class DingTalkCliError(Exception):
    def __init__(self, code: str, message: str, verification_url: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.verification_url = verification_url

    def detail(self) -> dict:
        detail = {"code": self.code, "message": self.message}
        if self.verification_url:
            detail["verification_url"] = self.verification_url
        return detail


@dataclass(frozen=True)
class DwsProfile:
    binary: Path
    home: Path


@dataclass(frozen=True)
class DingTalkIdentity:
    key: str
    profile: str
    name: str | None


@dataclass
class _DeviceLogin:
    process: subprocess.Popen[str]
    ready: Event = field(default_factory=Event)
    url: str | None = None


_logins: dict[Path, _DeviceLogin] = {}
_login_lock = Lock()


def profile_home(tenant_id: str, user_id: str) -> Path:
    key = sha256(f"{tenant_id}\0{user_id}".encode()).hexdigest()
    return paths.user_data_dir() / "dingtalk_cli" / "profiles" / key


def personal_dws(tenant_id: str, user_id: str, *, create: bool = False) -> DwsProfile:
    if not get_settings().dingtalk_cli_enabled:
        raise DingTalkCliError("DINGTALK_DISABLED", "当前部署未启用钉钉文档读取。")
    home = profile_home(tenant_id, user_id)
    if not create and not home.is_dir():
        raise DingTalkCliError("TWIN_DINGTALK_CONNECTION_REQUIRED", "请先连接个人钉钉账号。")
    try:
        binary = ensure_dws()
        if create:
            home.mkdir(parents=True, mode=0o700, exist_ok=True)
            home.chmod(0o700)
    except (NativeCliArchiveError, OSError) as exc:
        raise DingTalkCliError(
            "DINGTALK_CLI_UNAVAILABLE", "无法准备钉钉命令行工具。请检查部署网络或管理员配置。",
        ) from exc
    return DwsProfile(binary, home)


def _environment(home: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in (
        "PATH", "SystemRoot", "TEMP", "TMP", "TMPDIR",
        "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
    ) if key in os.environ}
    return {
        **env,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "appdata"),
        "LOCALAPPDATA": str(home / "local-appdata"),
        "XDG_CONFIG_HOME": str(home / "xdg-config"),
        "XDG_DATA_HOME": str(home / "xdg-data"),
        "DWS_CONFIG_DIR": str(home / "config"),
        "DINGTALK_DWS_AGENTCODE": "staffdeck-personal-twin",
        "DWS_AGENT_PRODUCT": "staffdeck",
        "DWS_LANG": "zh",
        "NO_COLOR": "1",
        "CI": "1",
    }


def _oauth_url(value: object) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) < 4096 or any(c.isspace() for c in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    host = parsed.hostname or ""
    if (
        parsed.scheme == "https" and parsed.netloc == host
        and (host == "dingtalk.com" or host.endswith(".dingtalk.com"))
    ):
        return value
    return None


def _device_url(line: str) -> str | None:
    url = _oauth_url(line.strip())
    if url:
        address = urlsplit(url)
        if address.hostname == "login.dingtalk.com" and address.path == "/oauth2/device/verify.htm":
            if parse_qs(address.query).get("user_code"):
                return url
    return None


def _monitor_login(home: Path, login: _DeviceLogin) -> None:
    process = login.process
    timeout = Timer(_LOGIN_TIMEOUT, process.kill)
    timeout.daemon = True
    timeout.start()
    try:
        assert process.stdout is not None
        with process.stdout:
            for line in process.stdout:
                if url := _device_url(line):
                    login.url = url
                    login.ready.set()
    finally:
        timeout.cancel()
        process.wait()
        with _login_lock:
            if _logins.get(home) is login:
                _logins.pop(home)
        login.ready.set()


def start_dingtalk_login(tenant_id: str, user_id: str) -> str:
    profile = personal_dws(tenant_id, user_id, create=True)
    with _login_lock:
        login = _logins.get(profile.home)
        if login is None:
            try:
                process = subprocess.Popen(
                    [str(profile.binary), "auth", "login", "--device", "--no-browser", "--format", "json"],
                    cwd=profile.home, env=_environment(profile.home), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    encoding="utf-8", errors="replace",
                )
            except OSError as exc:
                raise DingTalkCliError(
                    "DINGTALK_CLI_UNAVAILABLE", "无法启动钉钉命令行工具，请检查部署配置。",
                ) from exc
            login = _DeviceLogin(process)
            _logins[profile.home] = login
            Thread(target=_monitor_login, args=(profile.home, login), daemon=True).start()
    if login.ready.wait(30) and login.url and login.process.poll() is None:
        return login.url
    raise DingTalkCliError("DINGTALK_LOGIN_START_FAILED", "暂时无法开启钉钉授权，请检查网络后重试。")


def _json_value(output: str) -> dict | None:
    try:
        data = json.loads(output)
        return data if isinstance(data, dict) else None
    except ValueError:
        for line in reversed(output.splitlines()):
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
    return None


def run_dws(profile: DwsProfile, args: list[str], *, identity: DingTalkIdentity | None = None) -> dict:
    account = ["--profile", identity.profile] if identity else []
    try:
        result = subprocess.run(
            [str(profile.binary), *account, *args, "--format", "json", "--timeout", "22"],
            cwd=profile.home, env=_environment(profile.home), stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DingTalkCliError("DINGTALK_TIMEOUT", "钉钉响应超时，请稍后重试。") from exc
    except OSError as exc:
        raise DingTalkCliError(
            "DINGTALK_CLI_UNAVAILABLE", "无法启动钉钉命令行工具，请检查部署配置。",
        ) from exc
    if len(result.stdout) > _MAX_OUTPUT or len(result.stderr) > _MAX_OUTPUT:
        raise DingTalkCliError("DINGTALK_RESPONSE_TOO_LARGE", "钉钉返回的资料过长，暂时无法读取。")
    value = _json_value(result.stdout)
    if not result.returncode and value is not None and value.get("success") is not False:
        return value
    error = _json_value(result.stderr) or value or {}
    data = error.get("data")
    authorization = _oauth_url(data.get("uri")) if isinstance(data, dict) else None
    if result.returncode == 4 or error.get("code") in ("PAT_SCOPE_AUTH_REQUIRED", "PAT_AUTH_CHECK"):
        raise DingTalkCliError(
            "DINGTALK_DOCUMENT_AUTH_REQUIRED", "请在钉钉授权查找和读取云文档。", authorization,
        )
    if error.get("code") in ("AUTH_REQUIRED", "AUTH_MISSING", "AUTH_NOT_CONFIGURED", "AUTH_TOKEN_EXPIRED"):
        raise DingTalkCliError("TWIN_DINGTALK_CONNECTION_REQUIRED", "钉钉连接已失效，请重新授权。")
    raise DingTalkCliError("DINGTALK_REQUEST_FAILED", "暂时无法从钉钉读取资料，请稍后重试。")


def personal_dingtalk_identity(
    profile: DwsProfile, *, readonly: bool = False,
) -> DingTalkIdentity | None:
    args = ["auth", "status"]
    if readonly:
        args.append("--readonly")
    result = run_dws(profile, args)
    if result.get("authenticated") is not True:
        return None
    corp, user = result.get("corp_id"), result.get("user_id")
    if not isinstance(user, str) or not _ID.fullmatch(user):
        return None
    if corp and (not isinstance(corp, str) or not _ID.fullmatch(corp)):
        return None
    profile_name = f"{corp}:{user}" if corp else user
    key = sha256(f"dingtalk\0{corp or ''}\0{user}".encode()).hexdigest()
    name = result.get("user_name")
    return DingTalkIdentity(key, profile_name, name if isinstance(name, str) else None)


def connection_status(tenant_id: str, user_id: str) -> dict:
    try:
        profile = personal_dws(tenant_id, user_id)
        identity = personal_dingtalk_identity(profile, readonly=True)
    except DingTalkCliError as exc:
        if exc.code == "TWIN_DINGTALK_CONNECTION_REQUIRED":
            return {"connected": False, "can_connect": True}
        return {"connected": False, "can_connect": False, **exc.detail()}
    with _login_lock:
        pending = _logins.get(profile.home)
    return {
        "connected": identity is not None,
        "can_connect": True,
        "can_discover": identity is not None,
        "name": identity.name if identity else None,
        "verification_url": pending.url if pending else None,
    }
