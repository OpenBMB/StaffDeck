"""Isolate DingTalk authorization and commands to one StaffDeck user."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Event, Lock, Thread, Timer
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app import paths
from app.config import get_settings
from app.dingtalk_cli.provision import ensure_dws
from app.native_cli import NativeCliArchiveError

_LOGIN_TIMEOUT = 930
# The pinned DWS CLI stops polling after 10 minutes even if the device code lasts longer.
_DEVICE_POLL_LIMIT = 600
_CONFIRM_WAIT = 6
_LOGIN_RESULT_TTL = 300
_LOGIN_EXPIRY = re.compile(r"授权码将在\s*(\d+)\s*秒后过期")
_LOGIN_FAILURES = (
    (("用户拒绝了授权请求",), "DINGTALK_LOGIN_REJECTED"),
    (("设备授权码已过期",), "DINGTALK_LOGIN_EXPIRED"),
    (("暂无 CLI 数据访问权限", "未授权您通过 CLI 访问个人数据", "尚未开启CLI数据访问权限",
      "未获得该组织授权", "当前组织已开启渠道管控", "未通过企业安全认证",
      "不在该组织的 CLI 授权人员范围内"), "DINGTALK_ORG_ACCESS_REQUIRED"),
    (("无法检查 CLI 数据访问权限", "检查 CLI 授权状态失败"),
     "DINGTALK_ORG_CHECK_FAILED"),
    (("本地登录态无法安全更新", "保存 token 失败"), "DINGTALK_LOGIN_SAVE_FAILED"),
    (("换取 token 失败",), "DINGTALK_LOGIN_EXCHANGE_FAILED"),
)
_LOGIN_ERRORS = {
    "DINGTALK_LOGIN_REJECTED": "这次钉钉授权已被拒绝，可以重新连接。",
    "DINGTALK_LOGIN_EXPIRED": "钉钉授权链接已过期，请重新连接获取新链接。",
    "DINGTALK_ORG_ACCESS_REQUIRED": "当前组织未开放钉钉 CLI 访问。请联系组织管理员开通，或重新连接并选择已开通的组织。",
    "DINGTALK_ORG_CHECK_FAILED": "钉钉已确认授权，但组织权限检查暂时失败。请稍后重新连接。",
    "DINGTALK_LOGIN_SAVE_FAILED": "钉钉已确认授权，但未能保存登录状态。请检查本机凭据存储后重试。",
    "DINGTALK_LOGIN_EXCHANGE_FAILED": "钉钉已确认授权，但连接未完成。请稍后重新连接。",
    "DINGTALK_LOGIN_POST_AUTH_FAILED": "钉钉已确认授权，但连接未能完成。请重新连接。",
    "DINGTALK_LOGIN_FAILED": "钉钉授权流程中断，请重新连接。",
}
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
    id: str = field(default_factory=lambda: uuid4().hex)
    ready: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    url: str | None = None
    expires_at: float | None = None
    approved: bool = False
    failure: str | None = None
    finished_at: float | None = None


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


def _monitor_login(login: _DeviceLogin) -> None:
    process = login.process
    timeout = Timer(_LOGIN_TIMEOUT, process.kill)
    timeout.daemon = True
    timeout.start()
    last_failure = None
    try:
        assert process.stdout is not None
        with process.stdout:
            for line in process.stdout:
                expiry = _LOGIN_EXPIRY.search(line)
                if expiry:
                    with _login_lock:
                        login.approved = False
                        login.expires_at = time.time() + min(int(expiry[1]), _DEVICE_POLL_LIMIT)
                    last_failure = None
                if url := _device_url(line):
                    with _login_lock:
                        login.url = url
                        if login.expires_at is None:
                            login.expires_at = time.time() + _DEVICE_POLL_LIMIT
                    login.ready.set()
                if "授权成功!" in line or "检查组织 CLI 授权状态" in line:
                    with _login_lock:
                        login.approved = True
                for markers, failure in _LOGIN_FAILURES:
                    if any(marker in line for marker in markers):
                        last_failure = failure
                        break
    finally:
        timeout.cancel()
        result = process.wait()
        with _login_lock:
            if result:
                login.failure = last_failure or (
                    "DINGTALK_LOGIN_POST_AUTH_FAILED" if login.approved else "DINGTALK_LOGIN_FAILED"
                )
            login.finished_at = time.monotonic()
            login.done.set()
        login.ready.set()


def _login_status(login: _DeviceLogin) -> dict:
    # Read under the same lock used by the monitor when publishing a result.
    if login.failure:
        state = "expired" if login.failure == "DINGTALK_LOGIN_EXPIRED" else "failed"
        return {
            "authorization_id": login.id, "authorization_state": state,
            "code": login.failure, "message": _LOGIN_ERRORS[login.failure],
        }
    state = "processing" if login.approved else "pending" if login.url else "starting"
    return {
        "authorization_id": login.id, "authorization_state": state,
        "authorization_expires_at": int(login.expires_at) if login.expires_at else None,
        "verification_url": login.url if state == "pending" else None,
    }


def start_dingtalk_login(tenant_id: str, user_id: str) -> dict:
    profile = personal_dws(tenant_id, user_id, create=True)
    with _login_lock:
        now = time.monotonic()
        expired = [
            home for home, attempt in _logins.items()
            if attempt.finished_at is not None and now - attempt.finished_at > _LOGIN_RESULT_TTL
        ]
        for home in expired:
            _logins.pop(home)
        login = _logins.get(profile.home)
        if login is None or login.done.is_set():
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
            Thread(target=_monitor_login, args=(login,), daemon=True).start()

    login.ready.wait(30)
    with _login_lock:
        if login.failure:
            raise DingTalkCliError(login.failure, _LOGIN_ERRORS[login.failure])
        result = _login_status(login)
    return {"connected": False, "can_connect": True, **result}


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


def connection_status(tenant_id: str, user_id: str, *, confirm: bool = False) -> dict:
    disconnected = {"connected": False, "can_connect": True, "authorization_state": "idle"}
    try:
        profile = personal_dws(tenant_id, user_id)
    except DingTalkCliError as exc:
        if exc.code == "TWIN_DINGTALK_CONNECTION_REQUIRED":
            return disconnected
        return {**disconnected, "can_connect": False, **exc.detail()}

    with _login_lock:
        login = _logins.get(profile.home)
    if login and confirm:
        # Give DWS one polling interval to receive the approval just made in DingTalk.
        login.done.wait(_CONFIRM_WAIT)
    with _login_lock:
        login = _logins.get(profile.home)
        if login and (not login.done.is_set() or login.failure):
            return {**disconnected, **_login_status(login)}

    try:
        identity = personal_dingtalk_identity(profile, readonly=not confirm)
    except DingTalkCliError as exc:
        return {**disconnected, **exc.detail()}
    if identity is None:
        if login:
            code = "DINGTALK_LOGIN_SAVE_FAILED"
            return {
                **disconnected, "authorization_id": login.id, "authorization_state": "failed",
                "code": code, "message": _LOGIN_ERRORS[code],
            }
        return disconnected
    return {
        "connected": True, "can_connect": True, "can_discover": True,
        "authorization_state": "connected", "authorization_id": login.id if login else None,
        "name": identity.name,
    }
