"""Read a Feishu document in the requesting StaffDeck user's managed CLI profile."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import unescape
from urllib.parse import urlsplit

from sqlmodel import Session

from app.config import get_settings
from app.lark_cli.provision import LarkCliProvisionError, ensure_lark_cli
from app.lark_cli.runner import LarkCliRunError, configured_app_ids, ensure_configured
from app.lark_cli.runner import run_lark_cli, user_home_dir
from app.lark_cli.service import _resolve_app_credentials


@dataclass(frozen=True)
class FeishuDocument:
    title: str
    markdown: str
    source_url: str
    token: str


def _document_url(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname or ""
        valid_origin = parsed.scheme == "https" and parsed.netloc.lower() == host
    except ValueError:
        valid_origin = False
        host = ""
    if not valid_origin or not any(
        host == domain or host.endswith(f".{domain}")
        for domain in ("feishu.cn", "larksuite.com")
    ):
        raise ValueError("请使用飞书云文档或知识库的 HTTPS 链接。")
    match = re.fullmatch(r"/(docx|wiki)/([A-Za-z0-9]{8,128})/?", parsed.path)
    if not match:
        raise ValueError("仅支持飞书文档和指向文档的知识库链接。")
    kind, token = match.groups()
    return f"https://{host}/{kind}/{token}", token


def read_feishu_document(
    db: Session, *, tenant_id: str, user_id: str, agent_id: str | None, url: str
) -> FeishuDocument:
    source_url, token = _document_url(url)
    if not get_settings().lark_cli_enabled:
        raise LarkCliRunError("LARK_CLI_DISABLED", "当前部署未启用飞书文档读取。")
    try:
        binary = ensure_lark_cli()
    except LarkCliProvisionError as exc:
        raise LarkCliRunError("LARK_CLI_NOT_INSTALLED", str(exc)) from exc

    home = user_home_dir(tenant_id, user_id)
    app_secret = ""
    if not configured_app_ids(home):
        error, app_id, app_secret = _resolve_app_credentials(db, tenant_id, agent_id)
        if error or not app_id or not app_secret:
            raise LarkCliRunError(
                "FEISHU_AUTH_REQUIRED", "请先在 StaffDeck 中配置飞书应用并以本人身份授权。"
            )
        ensure_configured(binary, home, app_id=app_id, app_secret=app_secret)

    result = run_lark_cli(
        binary,
        home,
        ["docs", "+fetch", "--doc", source_url, "--doc-format", "markdown", "--as", "user"],
        timeout_seconds=45,
        redact=(app_secret,),
    )
    envelope = result.envelope or {}
    if result.exit_code or envelope.get("ok") is not True:
        raise LarkCliRunError(
            "FEISHU_DOCUMENT_UNREADABLE",
            "无法读取飞书文档。请确认已在 StaffDeck 中以本人身份授权，且有该文档的读取权限。",
        )
    data = envelope.get("data")
    document = data.get("document") if isinstance(data, dict) else None
    content = document.get("content") if isinstance(document, dict) else None
    if not isinstance(content, str):
        raise LarkCliRunError("FEISHU_INVALID_DOCUMENT", "飞书没有返回可读取的文档正文。")
    markdown = content.strip()
    title_match = re.match(r"<title>([^<]*)</title>\s*", markdown)
    title = "飞书文档"
    if title_match:
        title = unescape(title_match.group(1)).strip() or title
        markdown = markdown[title_match.end():].strip()
    if not markdown:
        raise LarkCliRunError("FEISHU_EMPTY_DOCUMENT", "这篇飞书文档没有可入库的正文。")
    return FeishuDocument(title[:200], markdown, source_url, token)
