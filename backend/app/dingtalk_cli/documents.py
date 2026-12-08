"""Discover and read the signed-in user's DingTalk work documents."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from app.dingtalk_cli.personal import DingTalkCliError, DingTalkIdentity, DwsProfile, run_dws

_RECENT_DAYS = 30
_NODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,159}")
_SOURCE_PREFIX = "https://alidocs.dingtalk.com/i/nodes/"
_REVISION_FIELDS = ("revision", "modifiedTime", "modifyTime", "lastModifiedTime", "gmtModified", "updateTime")


@dataclass(frozen=True)
class DingTalkDocument:
    title: str
    markdown: str
    source_url: str
    revision: str


def dingtalk_node(url: str) -> str:
    node = url.removeprefix(_SOURCE_PREFIX)
    if not url.startswith(_SOURCE_PREFIX) or not _NODE.fullmatch(node):
        raise ValueError("钉钉资料来源无效。")
    return node


def _business_data(envelope: dict) -> dict:
    nested = envelope.get("data")
    if isinstance(nested, dict):
        envelope = nested
    result = envelope.get("result")
    return result if isinstance(result, dict) else envelope


def _recently_edited(value: object, cutoff: datetime) -> bool:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return False
    try:
        if isinstance(value, str) and not value.isdecimal():
            edited = datetime.fromisoformat(value)
            if edited.tzinfo is None:
                edited = edited.replace(tzinfo=UTC)
        else:
            timestamp = float(value)
            if timestamp >= 1e11:
                timestamp /= 1000
            edited = datetime.fromtimestamp(timestamp, UTC)
    except (OSError, OverflowError, ValueError):
        return False
    return edited >= cutoff


def discover_recent_dingtalk_documents(profile: DwsProfile, identity: DingTalkIdentity) -> list[str]:
    cutoff = datetime.now(UTC) - timedelta(days=_RECENT_DAYS)
    args = ["drive", "+recent", "--operate-type", "1", "--creator-type", "1", "--limit", "20"]
    found: dict[str, None] = {}
    seen_cursors: set[str] = set()
    next_page: list[str] = []
    for _ in range(5):
        page = _business_data(run_dws(profile, [*args, *next_page], identity=identity))
        items = page.get("items")
        if not isinstance(items, list):
            raise DingTalkCliError("DINGTALK_DISCOVERY_FAILED", "钉钉未返回有效的近期文档列表。")
        for item in items:
            if not isinstance(item, dict) or item.get("contentType") not in (None, "ALIDOC"):
                continue
            node = item.get("nodeId")
            if isinstance(node, str) and _NODE.fullmatch(node) and _recently_edited(item.get("accessTime"), cutoff):
                found[f"{_SOURCE_PREFIX}{node}"] = None
        cursor = page.get("nextCursor")
        if page.get("hasMore") is not True or not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        next_page = ["--cursor", cursor]
    return list(found)


def _document_info(profile: DwsProfile, identity: DingTalkIdentity, node: str) -> dict:
    data = _business_data(run_dws(profile, ["doc", "info", "--node", node], identity=identity))
    content_type = str(data.get("contentType") or "ALIDOC").upper()
    extension = str(data.get("extension") or "").lower().lstrip(".")
    if content_type != "ALIDOC" or extension != "adoc":
        raise DingTalkCliError("DINGTALK_UNSUPPORTED_DOCUMENT", "个人分身支持钉钉在线文字文档。")
    return data


def _markdown(profile: DwsProfile, identity: DingTalkIdentity, node: str) -> str:
    data = _business_data(run_dws(profile, ["doc", "read", "--node", node], identity=identity))
    content = data.get("markdown")
    if not isinstance(content, str) or not content.strip():
        raise DingTalkCliError("DINGTALK_EMPTY_DOCUMENT", "这篇钉钉文档没有可读取的正文。")
    return content.strip()


def _revision(data: dict) -> str | None:
    for field in _REVISION_FIELDS:
        value = data.get(field)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
            return sha256(f"{field}:{value}".encode()).hexdigest()
    return None


def read_dingtalk_document(profile: DwsProfile, identity: DingTalkIdentity, url: str) -> DingTalkDocument:
    node = dingtalk_node(url)
    info = _document_info(profile, identity, node)
    markdown = _markdown(profile, identity, node)
    title = info.get("name") or info.get("title") or "钉钉文档"
    revision = _revision(info) or sha256(markdown.encode()).hexdigest()
    return DingTalkDocument(str(title).strip()[:160] or "钉钉文档", markdown, url, revision)


def read_dingtalk_revision(profile: DwsProfile, identity: DingTalkIdentity, url: str) -> str:
    node = dingtalk_node(url)
    metadata = _document_info(profile, identity, node)
    return _revision(metadata) or sha256(_markdown(profile, identity, node).encode()).hexdigest()
