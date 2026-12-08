"""Device authorization for document access in a StaffDeck user's own CLI home."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from sqlmodel import Session

from app.config import get_settings
from app.lark_cli.background import config_init_new_status
from app.lark_cli.documents import FEISHU_DISCOVERY_SCOPE, personal_cli
from app.lark_cli.provision import LarkCliProvisionError, ensure_lark_cli
from app.lark_cli.runner import LarkCliRunError, run_lark_cli, user_home_dir

DOCUMENT_SCOPES = "docs:document.content:read docx:document:readonly wiki:node:read"


@dataclass(frozen=True)
class PersonalFeishuIdentity:
    key: str
    name: str | None
    can_discover: bool = False


@dataclass(frozen=True)
class PendingLogin:
    code: str
    url: str
    expires_at: float
    discover_documents: bool


_pending: dict[tuple[str, str], PendingLogin] = {}
_starting: set[tuple[str, str]] = set()
_pending_lock = Lock()


def setup_personal_feishu(tenant_id: str, user_id: str) -> dict[str, str | None]:
    if not get_settings().lark_cli_enabled:
        raise LarkCliRunError("LARK_CLI_DISABLED", "当前部署未启用飞书文档读取。")
    try:
        binary = ensure_lark_cli()
    except LarkCliProvisionError:
        raise LarkCliRunError(
            "LARK_CLI_NOT_INSTALLED",
            "StaffDeck 未能准备 lark-cli。请检查下载网络或配置本地工具路径。",
        ) from None
    try:
        home = user_home_dir(tenant_id, user_id)
        result = config_init_new_status(binary, home)
    except OSError:
        raise LarkCliRunError(
            "FEISHU_SETUP_UNAVAILABLE", "无法启动飞书开通程序。请检查 lark-cli 的执行权限和资料目录。",
        ) from None

    if result.get("status") == "configured":
        return {"status": "configured"}
    if result.get("status") == "pending_user":
        url = result.get("verification_url")
        if url is None or _valid_oauth_url(url):
            return {"status": "pending_user", "verification_url": url}
    raise LarkCliRunError("FEISHU_SETUP_FAILED", "开通个人飞书资料连接失败，请重试。")


def personal_feishu_identity(binary: Path, home: Path, secret: str) -> PersonalFeishuIdentity | None:
    result = run_lark_cli(binary, home, ["auth", "status", "--json"],
                          timeout_seconds=8, redact=(secret,))
    if result.exit_code:
        raise LarkCliRunError("FEISHU_STATUS_FAILED", "暂时无法检查飞书登录状态，请重试。")
    payload = result.envelope or {}
    identities = payload.get("identities")
    user = identities.get("user") if isinstance(identities, dict) else None
    if not isinstance(user, dict) or user.get("available") is not True:
        return None
    open_id = user.get("openId")
    app_id = payload.get("appId")
    if not isinstance(app_id, str) or not isinstance(open_id, str) or not open_id:
        return None
    key = sha256(f"{app_id}\n{open_id}".encode()).hexdigest()
    name = user.get("userName")
    scope = user.get("scope")
    return PersonalFeishuIdentity(
        key,
        name if isinstance(name, str) else None,
        isinstance(scope, str) and FEISHU_DISCOVERY_SCOPE in scope.split(),
    )


def start_feishu_login(
    db: Session, tenant_id: str, user_id: str, *, discover_documents: bool = False,
) -> str:
    binary, home, secret = personal_cli(db, tenant_id=tenant_id, user_id=user_id)
    key = (tenant_id, user_id)
    with _pending_lock:
        now = monotonic()
        for expired in [k for k, request in _pending.items() if request.expires_at <= now]:
            _pending.pop(expired)
        current = _pending.get(key)
        if current and current.discover_documents == discover_documents:
            return current.url
        if key in _starting:
            raise LarkCliRunError("FEISHU_LOGIN_STARTING", "正在开启飞书授权，请稍候。")
        _starting.add(key)
    try:
        scopes = f"{DOCUMENT_SCOPES} {FEISHU_DISCOVERY_SCOPE}" if discover_documents else DOCUMENT_SCOPES
        result = run_lark_cli(
            binary, home, ["auth", "login", "--scope", scopes, "--no-wait", "--json"],
            timeout_seconds=20, redact=(secret,),
        )
        body = result.envelope or {}
        data = body["data"] if isinstance(body.get("data"), dict) else body
        code = data.get("device_code") or data.get("deviceCode")
        url = (data.get("verification_url") or data.get("verification_uri_complete")
               or data.get("verificationUriComplete") or data.get("verification_uri"))
        if result.exit_code or not isinstance(code, str) or not code or not _valid_oauth_url(url):
            raise LarkCliRunError("FEISHU_LOGIN_START_FAILED", "无法开启飞书授权，请检查应用配置。")
        expires = data.get("expires_in")
        ttl = min(expires, 900) if isinstance(expires, int) and expires > 0 else 600
        with _pending_lock:
            _pending[key] = PendingLogin(code, url, monotonic() + ttl, discover_documents)
        return url
    finally:
        with _pending_lock:
            _starting.discard(key)


def finish_feishu_login(db: Session, tenant_id: str, user_id: str) -> PersonalFeishuIdentity:
    binary, home, secret = personal_cli(db, tenant_id=tenant_id, user_id=user_id)
    key = (tenant_id, user_id)
    with _pending_lock:
        pending = _pending.get(key)
        if pending is None or pending.expires_at <= monotonic():
            _pending.pop(key, None)
            raise LarkCliRunError("FEISHU_LOGIN_EXPIRED", "授权已过期，请重新点连接飞书。")
    try:
        result = run_lark_cli(
            binary, home, ["auth", "login", "--device-code", pending.code, "--json"],
            timeout_seconds=15, redact=(secret, pending.code),
        )
    except LarkCliRunError as exc:
        if exc.code != "LARK_CLI_TIMEOUT":
            raise
        result = None
    if result is None or result.exit_code:
        raise LarkCliRunError("FEISHU_LOGIN_PENDING", "请在飞书完成授权，再点「我已授权」。")
    identity = personal_feishu_identity(binary, home, secret)
    if identity is None:
        raise LarkCliRunError("FEISHU_LOGIN_PENDING", "请在飞书完成授权，再点「我已授权」。")
    with _pending_lock:
        _pending.pop(key, None)
    return identity


def _valid_oauth_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https"
            and parsed.netloc.lower() == host
            and host.endswith((".feishu.cn", ".larksuite.com"))
        )
    except ValueError:
        return False
