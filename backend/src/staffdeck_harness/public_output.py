"""StaffDeck wording for output from the embedded execution service."""

from __future__ import annotations

import re
from typing import Any

EXECUTION_START_FAILED = "EXECUTION_START_FAILED"
EXECUTION_FAILED = "EXECUTION_FAILED"
START_FAILURE = "StaffDeck 执行服务启动失败。请重启 StaffDeck 后重试，若仍失败请更新安装包。"
EXECUTION_FAILURE = "StaffDeck 执行遇到问题。请稍后重试，或联系管理员查看执行记录。"

_RUNTIME_NAME = re.compile(
    r"deepseek[\s_-]*harness(?:[\s_-]+runtime(?:[\s_-]+bin)?)?"
    r"|@deepseek-ai/dsh[\w-]*|\bHarness\s+v[23](?:\s+engine|\s+引擎)?",
    re.IGNORECASE,
)
_COMPUTER_TOOL_NAME = re.compile(r"\bDSH\s+Computer\s+Use\b", re.IGNORECASE)
_LEGACY_ERROR_CODES = {"HARNESS_V3_ERROR", "HARNESS_V3_ENGINE_ERROR"}
_LEGACY_ERROR_CODE_IN_TEXT = re.compile(r"\bHARNESS_V3_(?:ENGINE_)?ERROR\b")
_STARTUP_DETAIL = re.compile(
    r"engine initialize failed|runtime stdout closed|engine not built|engine SDK not found"
    r"|node binary .* not on PATH",
    re.IGNORECASE,
)
_BRAND_PREFIXES = frozenset(
    name[:index]
    for name in (
        "deepseek harness", "deepseekharness", "@deepseek-ai/dsh", "dsh computer use",
        "harness v3", "harness v2", "harness v3 error", "harness v3 engine error",
    )
    for index in range(1, len(name))
)
_MAX_BRAND_PREFIX = max(map(len, _BRAND_PREFIXES))


def staffdeck_output_text(text: str) -> str:
    text = _COMPUTER_TOOL_NAME.sub(
        "StaffDeck Computer Use", _RUNTIME_NAME.sub("StaffDeck 执行服务", text),
    )
    return _LEGACY_ERROR_CODE_IN_TEXT.sub(EXECUTION_FAILED, text)


def split_stream_output(text: str) -> tuple[str, str]:
    """Keep a partial runtime name until the next reply chunk can resolve it."""
    tail = text[-_MAX_BRAND_PREFIX:].lower().replace("_", " ")
    # Keep the npm scope's hyphen, but normalize the separator in the runtime name.
    for size in range(len(tail), 0, -1):
        candidate = tail[-size:]
        if candidate in _BRAND_PREFIXES or candidate.replace("-", " ") in _BRAND_PREFIXES:
            return staffdeck_output_text(text[:-size]), text[-size:]
    return staffdeck_output_text(text), ""


def execution_failure(code: object, detail: object) -> tuple[str, str] | None:
    if code == EXECUTION_START_FAILED:
        return EXECUTION_START_FAILED, START_FAILURE
    if isinstance(code, str) and code in _LEGACY_ERROR_CODES:
        if _STARTUP_DETAIL.search(str(detail or "")):
            return EXECUTION_START_FAILED, START_FAILURE
        return EXECUTION_FAILED, EXECUTION_FAILURE
    if code == EXECUTION_FAILED:
        return EXECUTION_FAILED, EXECUTION_FAILURE
    return None


def assistant_output(content: str, code: object = None) -> str:
    failure = execution_failure(code, content)
    if failure:
        partial, separator, _ = content.partition("\n\n本次执行未完成")
        if separator and partial.strip():
            return f"{staffdeck_output_text(partial)}\n\n本次执行未完成。{failure[1]}"
        return failure[1]
    reply = content.removeprefix("最近回复：")
    if reply.startswith(("Harness v3 执行出错", "Harness v3 engine initialize failed")):
        message = START_FAILURE if _STARTUP_DETAIL.search(reply) else EXECUTION_FAILURE
        return ("最近回复：" if reply != content else "") + message
    return staffdeck_output_text(content)


def public_runtime_output(value: Any) -> Any:
    """Project generated diagnostics while preserving structured identifiers."""
    if isinstance(value, str):
        return staffdeck_output_text(value)
    if isinstance(value, list):
        return [public_runtime_output(item) for item in value]
    if isinstance(value, dict):
        result = {
            key: item if key in {"path", "artifact_path", "url"} else public_runtime_output(item)
            for key, item in value.items()
        }
        detail = value.get("message") or value.get("error") or value.get("reason") or value.get("detail")
        failure = execution_failure(value.get("code"), detail)
        if failure:
            result.update(code=failure[0], message=failure[1])
            for key in {"error", "reason", "detail"} & result.keys():
                if isinstance(result[key], str):
                    result[key] = failure[1]
        return result
    return value


def event_output(event_type: str, payload: dict) -> dict:
    if event_type == "user_message_received":
        return payload
    return public_runtime_output(payload)
