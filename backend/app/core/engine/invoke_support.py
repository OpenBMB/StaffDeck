"""能力调用辅助：沙箱/技能包路径、审计、回执与文件包实体化（批次 4.8 自 invoke.py 搬出）。

invoke.py 保持 re-export。KnowledgeService / ToolExecutor 打桩缝所在的
``_search_knowledge`` / ``_invoke_external_tool`` 留在 invoke.py。
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.capabilities.local_general_skill import (
    package_from_row,
)
from app.core.capability.discovery import (
    CAPABILITY_SEARCH_MAX_RESULTS,
    catalog_entry,
    model_descriptor,
    search_capability_descriptors,
)
from app.core.engine.step_support import COMMAND_DENIED_CORRECTION_GUIDANCE
from app.core.capability.manifest import (
    CapabilityAuthorizationError,
    CapabilityManifestBuilder,
    general_skill_snapshot_digest,
    tool_snapshot_digest,
)
from app.core.engine.step_loop import HarnessExecutionCancelled
from app.core.capability.deliverables import (
    MAX_PUBLISHED_DELIVERABLES,
    find_published_deliverable,
    list_published_deliverables,
)
from app.core.engine.session import harness_task_workspace_path
from app.core.base.request_compiler import CapabilityDescriptor, CapabilityManifest
from app.core.capability.replay_policy import ToolReplayPolicy
from app.db.models import (
    ChatSession,
    GeneralSkill,
    HarnessInvocationRecord,
    KnowledgeChunk,
    KnowledgeConcept,
    ModelConfig,
    Skill,
    Tool,
    UIConfig,
    new_id,
    utc_now,
)
from app.harness import (
    HarnessArtifactAccessError,
    HarnessExecutor,
    HarnessToolCall,
    HarnessToolContext,
    build_file_tool_registry,
    open_harness_artifact,
    publish_changed_harness_artifacts,
    register_command_tools,
    register_skill_script_tools,
    snapshot_harness_workspace,
)
from app.harness.execution_context import SANDBOX_WORKSPACE
from app.harness.errors import HarnessExecutionError
from app.harness.sandbox import parse_network_policy
from app.knowledge.citations import knowledge_citations_from_results
from app.knowledge.schema import KnowledgeSearchRequest
from app.knowledge.search_payload import (
    compact_knowledge_search_payload,
    knowledge_payload_budget,
    serialized_chars,
)
from app.knowledge.service import KnowledgeService
from app.tools.tool_executor import ToolExecutor
from app.tools.tool_schema import ToolCall

_INLINE_JSON_TOOL_RESULT_MAX_CHARS = 2_000
_INTERNAL_TOOL_RESULT_DIRECTORY = ".harness/tool-results"
_GENERAL_SKILL_PACKAGE_DIRECTORY = ".harness/skill-packages"
# 本次技能调用的入参原文（用户提交的待处理内容）。
#
# 为什么由平台写：报告类技能要把「用户原话」原样放进交付物，原先要求模型
# 把它抄进 JSON 的 ``source_text`` 字段。实测一次 2190 字的呈批件，光是
# 复述原文就让 ``write_file`` 的决策间隙从 8s 涨到 24s——输出 token 直接
# 决定延迟。原文本来就在平台手里（``general_skill`` 的 ``query`` 参数），
# 平台落盘、脚本直接读，模型的输出量归零。
#
# 放 ``.harness/`` 下：被 ``_is_user_facing_workspace_file`` 排除，不会混进
# 用户下载列表。
_SKILL_INPUT_RELATIVE_PATH = ".harness/skill-input.txt"
_SANDBOX_JSON_FILE_KIND = "sandbox_json_file"
# 知识检索结果内联后正文按预算裁剪，需要逐字核对时用这个窄接口按 id 取原文
# （替代「让模型盲读整包 JSON」）。
_KNOWLEDGE_SOURCE_READ_TOOL_NAME = "read_knowledge_chunk"
_KNOWLEDGE_SOURCE_READ_MAX_IDS = 6
_KNOWLEDGE_SOURCE_READ_DEFAULT_CHARS = 4_000
_KNOWLEDGE_SOURCE_READ_MAX_CHARS = 12_000
# 互联网检索：Harness 内部能力，实现见 app/web_search。只在员工级开关打开时
# 才会出现在 CapabilityManifest 里（见 capability/manifest._web_search_enabled）。
_WEB_SEARCH_TOOL_NAME = "web_search"
# 网页正文抓取：与 web_search 同开关、同模块。存在的理由是 web_search 只给
# 几十字摘要，撑不起「逐字引用条款原文」这类断言（见 app/web_search/page.py）。
_FETCH_PAGE_TOOL_NAME = "fetch_page"


def _workspace_root(
    tenant_id: str, session_id: str, task_frame_id: str, *, db: Session | None = None
) -> Path:
    return harness_task_workspace_path(
        tenant_id=tenant_id,
        session_id=session_id,
        task_frame_id=task_frame_id,
        db=db,
    )


def _intersect_knowledge_metadata(
    frozen: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    current_ids = {
        str(item)
        for item in current.get("allowed_knowledge_base_ids") or []
        if str(item).strip()
    }
    frozen_ids = [
        str(item)
        for item in frozen.get("allowed_knowledge_base_ids") or []
        if str(item).strip() and str(item) in current_ids
    ]
    version_by_base = (
        frozen.get("knowledge_version_by_base_id")
        if isinstance(frozen.get("knowledge_version_by_base_id"), dict)
        else {}
    )
    filtered_versions = {
        kb_id: str(version_by_base[kb_id])
        for kb_id in frozen_ids
        if str(version_by_base.get(kb_id) or "").strip()
    }
    return {
        **frozen,
        "allowed_knowledge_base_ids": frozen_ids,
        "allowed_knowledge_base_version_ids": list(filtered_versions.values()),
        "knowledge_version_by_base_id": filtered_versions,
    }


def _failure(code: str, message: str, **details: Any) -> dict[str, Any]:
    error = {
        "code": code,
        "message": message,
        "retryable": False,
    }
    error.update(details)
    return {
        "success": False,
        "error": error,
    }


def _unique_non_empty(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _clip_for_read(content: str, limit: int) -> str:
    text = str(content or "")
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}…"


def _safe_artifact_label(
    value: Any,
    *,
    fallback: str,
    max_length: int,
) -> str:
    cleaned = "".join(
        character
        for character in str(value or fallback).strip()
        if ord(character) >= 32 and ord(character) != 127
    )
    return cleaned[:max_length] or fallback[:max_length]


def _skill_package_preview(
    skill: GeneralSkill,
    *,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    package = package_from_row(skill)
    remaining = max_chars

    # 原来按包内顺序截：SKILL.md 后面先塞 4.9K 的法规指南，output-schema /
    # example 只剩半截，模型又逐个 read_file —— 单轮白白多 3 个动作。
    # 先把入口文件和「小体积参考文件」完整内联，剩余空间再按原顺序放预览。
    by_path = {item.path: item for item in package.files}
    priority: list[Any] = []
    entrypoint = by_path.get(package.entrypoint)
    if entrypoint is not None:
        priority.append(entrypoint)
    small_references = sorted(
        (
            item
            for item in package.files
            if item.path.startswith("references/")
            and item.path != package.entrypoint
            and item.mime_type
            and item.mime_type.startswith("text/")
            and 0 < len(str(item.content or "")) <= 4_096
        ),
        key=lambda item: len(str(item.content or "")),
    )
    priority.extend(small_references)
    priority_paths = {item.path for item in priority}
    ordered = priority + [item for item in package.files if item.path not in priority_paths]

    files: list[dict[str, Any]] = []
    for item in ordered:
        if remaining <= 0:
            break
        content = str(item.content or "")
        preview = content[:remaining]
        remaining -= len(preview)
        files.append(
            {
                "path": item.path,
                "size": item.size,
                "mime_type": item.mime_type,
                "content_preview": preview,
                "truncated": len(preview) < len(content),
            }
        )
    return {
        "package_id": package.package_id,
        "version": package.version,
        "digest": package.digest,
        "entrypoint": package.entrypoint,
        "file_count": len(package.files),
        "files": files,
        "truncated": len(files) < len(package.files)
        or any(bool(item.get("truncated")) for item in files),
    }


def _materialize_general_skill_package(
    workspace_root: Path,
    package: Any,
) -> tuple[str, list[str]]:
    """Write an immutable GeneralSkill snapshot into the current TaskFrame workspace."""

    safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(package.slug or "skill")).strip(
        ".-"
    ) or "skill"
    digest_suffix = re.sub(r"[^a-fA-F0-9]", "", str(package.digest or ""))[:12]
    directory_name = safe_slug + (f"-{digest_suffix}" if digest_suffix else "")
    relative_root = f"{_GENERAL_SKILL_PACKAGE_DIRECTORY}/{directory_name}"
    target_root = workspace_root / relative_root
    workspace_resolved = workspace_root.resolve()
    target_resolved = target_root.resolve(strict=False)
    if not target_resolved.is_relative_to(workspace_resolved):
        raise HarnessExecutionError(
            "INVALID_SKILL_PACKAGE",
            "GeneralSkill package path escapes the TaskFrame workspace.",
        )
    if target_root.exists() and (target_root.is_symlink() or not target_root.is_dir()):
        raise HarnessExecutionError(
            "INVALID_SKILL_PACKAGE",
            "GeneralSkill package destination is not a safe directory.",
        )
    target_root.mkdir(parents=True, exist_ok=True)
    file_paths: list[str] = []
    for item in package.files:
        relative_path = _safe_general_skill_file_path(str(item.path or ""))
        target = target_root / relative_path
        if target.exists() and (target.is_symlink() or not target.is_file()):
            raise HarnessExecutionError(
                "INVALID_SKILL_PACKAGE",
                "GeneralSkill package contains an unsafe existing file path.",
                details={"path": relative_path},
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(workspace_resolved):
            raise HarnessExecutionError(
                "INVALID_SKILL_PACKAGE",
                "GeneralSkill package file escapes the TaskFrame workspace.",
                details={"path": relative_path},
            )
        target.write_text(str(item.content or ""), encoding="utf-8")
        file_paths.append(f"{relative_root}/{relative_path}")
    return relative_root, file_paths


def _safe_general_skill_file_path(path: str) -> str:
    normalized = path.replace("\\", "/").strip()
    parts = [part for part in normalized.split("/") if part not in {"", "."}]
    if (
        not parts
        or normalized.startswith("/")
        or re.match(r"^[A-Za-z]:", normalized)
        or any(part == ".." for part in parts)
        or any("\x00" in part for part in parts)
    ):
        raise HarnessExecutionError(
            "INVALID_SKILL_PACKAGE",
            "GeneralSkill package contains an unsafe file path.",
            details={"path": path},
        )
    return "/".join(parts)


def _failure_was_not_sent(result: dict[str, Any]) -> bool:
    error = result.get("error")
    code = str(error.get("code") or "") if isinstance(error, dict) else ""
    return code in {
        "NOT_FOUND",
        "DISABLED",
        "NOT_ALLOWED",
        "UNSUPPORTED_TOOL_TYPE",
        "TOOL_NOT_AVAILABLE",
        "CAPABILITY_AUTHORIZATION_REVOKED",
        "CAPABILITY_SNAPSHOT_CHANGED",
        "CAPABILITY_NOT_ACTIVATED",
        "CAPABILITY_NOT_AVAILABLE",
        "INVALID_ARGUMENTS",
        # Harness 自身的未预期异常（AttributeError/NameError/TypeError 等）。
        # 这类失败发生在能力调度边界内、尚未进入任何外部副作用阶段，
        # 把它归为 outcome_unknown 只会长期占住 logical_action_key，
        # 让后续修复后的重试被判成「结果未知、需人工对账」。
        "HARNESS_TOOL_ERROR",
    }


def _replayed_result(invocation: HarnessInvocationRecord) -> dict[str, Any]:
    result = dict(invocation.response_cache_json or {})
    data = result.get("data")
    replay_metadata = {
        "idempotent_replay": True,
        "replayed_from_invocation_id": invocation.id,
    }
    if isinstance(data, dict):
        result["data"] = {**data, **replay_metadata}
    else:
        result["data"] = {
            "result": data,
            **replay_metadata,
        }
    result["idempotent_replay"] = True
    return result


def _request_digest(name: str, arguments: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"name": name, "arguments": arguments},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _audit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    audited: dict[str, Any] = {}
    for key, value in arguments.items():
        lowered = str(key).lower()
        if any(
            token in lowered
            for token in ("content", "secret", "token", "password", "api_key")
        ):
            audited[str(key)] = "<redacted>"
        else:
            audited[str(key)] = value
    return audited


def _audit_result(result: dict[str, Any]) -> dict[str, Any]:
    audited = dict(result)
    data = audited.get("data")
    if isinstance(data, dict):
        audited["data"] = {
            key: (
                # ``text`` 是 fetch_page 抓回来的网页正文（可能上万字），
                # 与 ``content`` 同性质：文档正文不进审计记录，只留
                # url/title/total_chars/truncated 这些可核对的位置信息。
                # 正文本身仍在 ``response_cache_json`` 里（那是重放与排查用的），
                # 所以这里脱敏不减损可追溯性，只是别让调用明细里糊一大段网页。
                "<redacted>"
                if str(key).lower()
                in {"content", "text", "instructions", "stdout", "stderr"}
                else value
            )
            for key, value in data.items()
        }
    citations = audited.get("citations")
    if isinstance(citations, list):
        audited["citations"] = [
            {
                key: value
                for key, value in item.items()
                if key not in {"content", "excerpt"}
            }
            for item in citations
            if isinstance(item, dict)
        ]
    return audited


def _sandbox_path(relative_path: str) -> str:
    normalized = str(relative_path or "").strip().replace("\\", "/")
    if normalized == SANDBOX_WORKSPACE or normalized.startswith(
        f"{SANDBOX_WORKSPACE}/"
    ):
        return normalized
    if normalized in {"", "."}:
        return SANDBOX_WORKSPACE
    return f"{SANDBOX_WORKSPACE}/{normalized.lstrip('/')}"


def _safe_artifact_name(value: str) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in {"-", "_", "."} else "-"
        for character in Path(str(value or "artifact").replace("\\", "/")).name
    ).strip(".-")
    return cleaned[:180] or "artifact"


def _model_visible_file_result(value: Any, *, key: str = "") -> Any:
    path_keys = {"path", "source_path", "destination_path", "cwd"}
    if isinstance(value, dict):
        return {
            item_key: _model_visible_file_result(item_value, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [_model_visible_file_result(item, key=key) for item in value]
    if isinstance(value, str) and key in path_keys:
        return _sandbox_path(value)
    return value


def _command_nonzero_message(data: dict[str, Any], tool_name: str) -> str:
    exit_code = data.get("exit_code")
    subject = "脚本" if tool_name == "run_skill_script" else "命令"
    if isinstance(exit_code, int):
        return f"{subject}执行完成，但返回非零退出码（exit {exit_code}）。"
    return f"{subject}执行完成，但报告了失败状态。"


def _command_denied_hint() -> str:
    """安全策略拒绝命令时给模型的唯一正确纠正方向。"""
    return COMMAND_DENIED_CORRECTION_GUIDANCE


def _command_nonzero_hint(tool_name: str) -> str:
    if tool_name == "run_skill_script":
        tail = (
            "若 stderr 显示脚本自身或参数错误，改用 exec_command 执行同一脚本"
            "（两者是同一份沙箱文件），不要反复调整 run_skill_script 的 argv。"
        )
    else:
        tail = (
            "先读 stdout/stderr 判断是否影响结论；若属预期，可在命令里显式兜底"
            "（例如 `ls attachments 2>/dev/null || true`），或用 typed 文件工具代替。"
        )
    return (
        "非零退出码只表示进程自己报告了失败：grep/find/ls 等工具在「没有匹配 / "
        "目标不存在」时同样返回非零（常见 exit 1/2），而 stdout 往往仍包含所需信息。"
        + tail
    )


def _command_timeout_message(data: dict[str, Any]) -> str:
    timeout_seconds = data.get("timeout_seconds")
    if isinstance(timeout_seconds, (int, float)) and timeout_seconds > 0:
        return f"受控进程执行超时（上限 {timeout_seconds:g} 秒）。"
    return "受控进程执行超时。"


def _is_user_facing_workspace_file(path: str) -> bool:
    """自动发现时，判断一个变更文件是否应该出现在「生成文件」列表里。

    设计意图：``write_file`` 明确提示「文件已写入隔离工作区；如需提供给用户
    下载，请在校验完成后显式调用 publish_artifact」。也就是说**下载列表本应
    由显式声明驱动**，自动发现只是「模型忘了调用」时的兜底。

    但兜底不能等于「把所有变过的文件都端给用户」。现场故障（2026-11）：
    技能先用 ``write_file`` 写 ``risk_report.json`` 作为 ``generate_report.py``
    的输入，再生成 ``风险描述核查报告.docx``。中间 JSON 也被登记进产物，
    用户下到「生成文件」里混着两个文件，删都删不掉（登记记录只增不删）。

    所以这里在原有「目录/后缀」过滤之上，再排除**中间产物形态**：结构化
    数据文件（json/jsonl/yaml/csv 等）。它们对模型是工作数据，对用户不是
    交付物；真需要交付时，模型可以显式 ``publish_artifact`` 声明。
    """

    parts = Path(path).parts
    if not parts:
        return False
    first = parts[0]
    if (
        first in {"attachments", ".harness"}
        or first.startswith("general_skill_")
    ):
        return False
    if any(
        part in {
            ".git",
            ".harness-trash",
            ".pytest_cache",
            "__pycache__",
            "node_modules",
        }
        or part.startswith(".tmp-")
        for part in parts
    ):
        return False
    suffix = Path(path).suffix.lower()
    if suffix in {".pyc", ".pyo", ".part", ".tmp"}:
        return False
    # 中间产物：脚本的输入数据与临时配置，不是给用户下载的成品。
    return suffix not in _INTERMEDIATE_ARTIFACT_SUFFIXES


#: 自动发现时视为「中间产物」的后缀。判据是「机器消费的工作数据」——
#: 它们由模型/脚本产出再消费，用户要的是最终报告（docx/pdf/xlsx/图片等）。
#: 需要交付这类文件时走显式 ``publish_artifact``，不受本名单限制。
_INTERMEDIATE_ARTIFACT_SUFFIXES = frozenset(
    {
        ".json",
        ".jsonl",
        ".ndjson",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".tsv",
        ".log",
        ".lock",
        ".sqlite",
        ".sqlite3",
        ".parquet",
    }
)


#: 命令里表示「输出到哪个文件」的选项名。技能脚本普遍用 ``--output``，
#: 通用命令常用 ``-o`` / ``--out``，三者都认。
_OUTPUT_FLAGS = frozenset({"--output", "--out", "-o"})

#: 命令里「下一个参数就是输出路径」的选项写法（``--output=X``）。
_OUTPUT_FLAG_PREFIXES = ("--output=", "--out=", "-o=")


def _declared_output_paths(argv: Sequence[str]) -> list[str]:
    """从命令行里解析出它**声明要产出**的文件路径。

    只认显式声明（``--output X`` 这类），**不扫工作区**。理由是产物登记
    一旦变成「凡变过的都算」，就会把脚本的输入数据文件（``risk_report.json``）
    一起端给用户——那正是 ``_is_user_facing_workspace_file`` 想避免的现场故障。

    返回去重后的相对路径（保持声明顺序）；空列表表示这条命令没声明输出。
    """

    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        value = str(raw or "").strip().strip("'\"")
        if not value or value.startswith("-"):
            return
        # 绝对路径（含 /workspace/...）统一转成工作区相对形式，和
        # publish_artifact 的登记口径保持一致。
        if value.startswith("/workspace/"):
            value = value.removeprefix("/workspace/")
        elif value.startswith("/") or ":" in value.split("/")[0]:
            # 工作区外的绝对路径不登记：产物必须落在隔离工作区内。
            return
        value = value.lstrip("./") or value
        if value in seen:
            return
        seen.add(value)
        found.append(value)

    index = 0
    total = len(argv)
    while index < total:
        token = argv[index]
        if token in _OUTPUT_FLAGS:
            if index + 1 < total:
                _add(argv[index + 1])
                index += 2
                continue
        else:
            for prefix in _OUTPUT_FLAG_PREFIXES:
                if token.startswith(prefix):
                    _add(token[len(prefix):])
                    break
        index += 1
    return found
