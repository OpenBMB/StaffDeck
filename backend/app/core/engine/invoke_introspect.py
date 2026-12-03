"""能力信息类能力：交付物列表/读取、知识源读取、能力检索与描述（批次 4.8 自 invoke.py 拆出，mixin 化，零行为改动）。"""

from __future__ import annotations

import logging

import base64
import copy
import hashlib
import json
import mimetypes
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.capabilities.local_general_skill import (
    package_from_row,
)
from app.config import get_settings
from app.core.capability.discovery import (
    CAPABILITY_SEARCH_MAX_RESULTS,
    catalog_entry,
    model_descriptor,
    search_capability_descriptors,
)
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
    first_published_deliverable,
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
from app.knowledge.parser import extract_text
from app.knowledge.schema import KnowledgeSearchRequest
from app.knowledge.search_payload import (
    compact_knowledge_search_payload,
    knowledge_payload_budget,
    serialized_chars,
)
from app.knowledge.service import KnowledgeService
from app.tools.tool_executor import ToolExecutor
from app.tools.tool_schema import ToolCall
from app.web_search import WebSearchError, WebSearchQuery, search_web
from app.web_search.page import (
    DEFAULT_MAX_CHARS,
    MAX_ALLOWED_CHARS,
    PageFetchError,
    fetch_page,
)

from app.core.engine.invoke_support import (
    _audit_arguments,
    _audit_result,
    _clip_for_read,
    _command_nonzero_hint,
    _command_nonzero_message,
    _command_timeout_message,
    _failure,
    _failure_was_not_sent,
    _intersect_knowledge_metadata,
    _is_user_facing_workspace_file,
    _materialize_general_skill_package,
    _model_visible_file_result,
    _replayed_result,
    _request_digest,
    _safe_artifact_label,
    _safe_artifact_name,
    _safe_general_skill_file_path,
    _sandbox_path,
    _skill_package_preview,
    _unique_non_empty,
    _workspace_root,
    _GENERAL_SKILL_PACKAGE_DIRECTORY,
    _INLINE_JSON_TOOL_RESULT_MAX_CHARS,
    _INTERNAL_TOOL_RESULT_DIRECTORY,
    _KNOWLEDGE_SOURCE_READ_DEFAULT_CHARS,
    _KNOWLEDGE_SOURCE_READ_MAX_CHARS,
    _KNOWLEDGE_SOURCE_READ_MAX_IDS,
    _KNOWLEDGE_SOURCE_READ_TOOL_NAME,
    _SANDBOX_JSON_FILE_KIND,
)
from app.core.engine.invoke_support import (
    _audit_arguments,
    _audit_result,
    _clip_for_read,
    _failure,
    _failure_was_not_sent,
    _intersect_knowledge_metadata,
    _materialize_general_skill_package,
    _replayed_result,
    _request_digest,
    _safe_artifact_label,
    _safe_artifact_name,
    _safe_general_skill_file_path,
    _sandbox_path,
    _skill_package_preview,
    _unique_non_empty,
    _workspace_root,
)

logger = logging.getLogger(__name__)

#: 历史交付物正文抽取后内联返回的字数上限。
#:
#: 与 ``fetch_page`` 同一口径：结果要进 transcript，而 transcript 预算只有
#: 12000 字且对非 ``knowledge_search`` 结果**不做降档**，超了直接被截成半截
#: JSON（``preview``），模型读不懂。取 8000 给 ``data`` 里的其他字段留余量。
_DELIVERABLE_TEXT_MAX_CHARS = 8_000

#: 允许抽取正文的文档体积上限（字节）。
#:
#: 复用 Harness 单文件上限（``max_file_bytes`` 默认 10MB）的 2 倍余量意义不大，
#: 这里按「python-docx / pypdf 能在一两秒内解完」的实际体感取 20MB。超限直接
#: 报 ``DOCUMENT_TOO_LARGE``，不做部分抽取——半份报告比没有更危险。
_DELIVERABLE_DOCUMENT_MAX_BYTES = 20 * 1024 * 1024

#: 需要抽取正文、不能按 UTF-8 直接解码的交付物后缀。
#:
#: 以 ``app.knowledge.parser.SUPPORTED_EXTENSIONS`` 为准，去掉纯文本类
#: （``.txt`` / ``.md`` / ``.markdown`` / ``.html`` / ``.htm``）。
#: ``.doc`` 明确**不在**此列：parser 对旧版二进制 .doc 直接抛错，说明它
#: 本质上读不了，早报错比晚期在模型侧报错更清楚——所以仍归入 binary 让
#: ``_read_deliverable_document`` 去报 ``DOCUMENT_EXTRACTION_FAILED``。
_BINARY_DOCUMENT_SUFFIXES = frozenset({".pdf", ".docx", ".doc"})

#: 表格类交付物：当前 parser 不支持，单独给一句更具体的读法建议。
_UNSUPPORTED_SHEET_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls", ".csv"})

#: Harness 自动累积 ``fetch_page`` 正文的落盘路径（相对工作区）。
#:
#: 放在 ``.harness/`` 下：该目录被 ``_is_user_facing_workspace_file`` 排除，
#: 不会混进用户下载列表；同时它是纯中间数据，本就不该给用户看。
_FETCHED_SOURCES_RELATIVE_PATH = ".harness/fetched-sources.json"

#: 原文池最多保留多少份页面。一轮任务里同一技能通常只查 2~3 部法规，
#: 取 8 足够覆盖「多抓几次补条款」的实际情况，又能防止反复抓取撑大文件。
_FETCHED_SOURCES_MAX_ENTRIES = 8


def _is_binary_document(path: str) -> bool:
    """该交付物是否必须走正文抽取（而不是按 UTF-8 读）。

    判据只看后缀，不看文件头：后缀是发布时登记的 ``path``，模型看到的也是它，
    用它做分流最符合「模型看到什么就按什么处理」的直觉；文件头嗅探在
    ``.docx`` 与 ``.xlsx``（都是 zip）之间也区分不出来。
    """

    return Path(path).suffix.lower() in _BINARY_DOCUMENT_SUFFIXES


class _CapabilityInfoMixin:
    def _list_published_deliverables(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_limit = arguments.get("limit", MAX_PUBLISHED_DELIVERABLES)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            return _failure("INVALID_ARGUMENTS", "limit 必须是整数。")
        rows = list_published_deliverables(
            self.db,
            tenant_id=self.tenant_id,
            session_id=self.session.id,
            query=str(arguments.get("query") or ""),
            limit=raw_limit,
            exclude_task_frame_id=self.task_frame_id,
        )
        return {
            "success": True,
            "data": {
                "deliverables": rows,
                "count": len(rows),
                "notice": (
                    "使用 read_published_deliverable 读取所需文件，"
                    "不要用 read_file 猜测旧工作区路径。"
                ),
            },
        }

    def _read_published_deliverable(self, arguments: dict[str, Any]) -> dict[str, Any]:
        task_frame_id = str(arguments.get("task_frame_id") or "").strip()
        path = str(arguments.get("path") or "").strip()
        if not task_frame_id:
            return _failure("INVALID_ARGUMENTS", "task_frame_id 不能为空。")
        # path 允许为空：只给 task_frame_id 时，返回该交付物的元信息
        # （大小/sha256/类型 + 正确读法指引），而不是报参数错误。
        # 现场用法就是把「历史交付物」当上下文，第一步只需知道它是什么。
        if path:
            artifact = find_published_deliverable(
                self.db,
                tenant_id=self.tenant_id,
                session_id=self.session.id,
                task_frame_id=task_frame_id,
                path=path,
            )
        else:
            # 没给 path 时不能走 find_published_deliverable：它内部要规范化路径，
            # 空串会直接返回 None，元信息分支永远到不了。改用「该帧最新一个」。
            artifact = first_published_deliverable(
                self.db,
                tenant_id=self.tenant_id,
                session_id=self.session.id,
                task_frame_id=task_frame_id,
            )
        if artifact is None:
            return _failure(
                "PUBLISHED_DELIVERABLE_NOT_FOUND",
                (
                    "当前会话中没有该历史交付物。"
                    if path
                    else "该任务帧没有发布过任何交付物。"
                ),
            )
        workspace_root = _workspace_root(
            self.tenant_id,
            self.session.id,
            task_frame_id,
            db=self.db,
        )

        # 只问「这是什么」时，不需要读正文：直接回元信息。
        if not path:
            target = str(artifact.get("path") or "").strip()
            if not target:
                return _failure(
                    "PUBLISHED_DELIVERABLE_NOT_FOUND",
                    "该交付物没有可读取的路径。",
                )
            return self._deliverable_metadata(workspace_root, target, artifact)
        opened = None
        try:
            opened = open_harness_artifact(workspace_root, path)
            actual_sha256 = opened.sha256()
            expected_sha256 = str(artifact.get("sha256") or "").strip().lower()
            expected_size = artifact.get("size")
            if (
                (expected_sha256 and expected_sha256 != actual_sha256.lower())
                or (isinstance(expected_size, int) and expected_size != opened.size)
            ):
                return _failure(
                    "PUBLISHED_DELIVERABLE_CHANGED",
                    "历史交付物在发布后已发生变化，拒绝读取。",
                )
        except (HarnessArtifactAccessError, OSError):
            return _failure(
                "PUBLISHED_DELIVERABLE_NOT_FOUND",
                "历史交付物不存在或无法安全读取。",
            )
        finally:
            if opened is not None:
                opened.close()

        read_arguments = {
            key: arguments[key]
            for key in ("path", "offset", "max_bytes", "continuation_token")
            if key in arguments
        }
        read_context = HarnessToolContext(
            run_id=self.run_id,
            task_frame_id=task_frame_id,
            tenant_id=self.tenant_id,
            workspace_root=workspace_root,
            limits=self._file_context.limits,
            sandbox_enabled=self._file_context.sandbox_enabled,
            sandbox_network_mode=self._file_context.sandbox_network_mode,
            sandbox_allowed_domains=self._file_context.sandbox_allowed_domains,
        )

        # 二进制文档不能走 read_file。
        #
        # 现场故障（2026-12-01）：历史交付物是 `.docx`，read_file 一律按 UTF-8
        # 解码，于是必然报 `UNSUPPORTED_ENCODING: File is not valid UTF-8 text.`
        # 模型看到这句会以为文件坏了，转而去调 `extract_document_text`，
        # 而那个工具只在**当前**运行的工作区里找文件，`.docx` 在上一次任务帧的
        # 目录里，于是又吃一个 `NOT_FOUND`。两次失败、两个决策轮，最后仍然没读到。
        #
        # 正确做法是：文本类走 read_file（保留分页与 offset 语义），
        # 二进制文档直接抽正文返回。
        if _is_binary_document(path):
            return self._read_deliverable_document(
                workspace_root,
                path,
                artifact,
                task_frame_id=task_frame_id,
            )

        result = self._file_executor.execute(
            read_context,
            HarnessToolCall(
                call_id=new_id("hcall"),
                name="read_file",
                arguments=read_arguments,
            ),
        )
        if not result.success:
            return {
                "success": False,
                "error": {
                    "code": (
                        result.error.code
                        if result.error
                        else "PUBLISHED_DELIVERABLE_READ_FAILED"
                    ),
                    "message": (
                        result.error.message if result.error else "历史交付物读取失败。"
                    ),
                    "retryable": bool(result.error.retryable) if result.error else False,
                    "details": dict(result.error.details) if result.error else {},
                },
            }
        data = dict(result.data or {})
        data.update(
            {
                "task_frame_id": task_frame_id,
                "display_name": artifact.get("display_name"),
                "published_at": artifact.get("published_at"),
            }
        )
        return {"success": True, "data": data}

    def _deliverable_metadata(
        self,
        workspace_root: Any,
        path: str,
        artifact: dict[str, Any],
    ) -> dict[str, Any]:
        """只回交付物元信息，不读正文（用于「这是什么东西」这类查询）。"""

        opened = None
        try:
            opened = open_harness_artifact(workspace_root, path)
            size = opened.size
            sha256 = opened.sha256()
        except (HarnessArtifactAccessError, OSError):
            return _failure(
                "PUBLISHED_DELIVERABLE_NOT_FOUND",
                "历史交付物不存在或无法安全读取。",
            )
        finally:
            if opened is not None:
                opened.close()

        display_name = str(artifact.get("display_name") or Path(path).name)
        binary = _is_binary_document(path)
        hint = (
            f"这是二进制文档（{Path(path).suffix}）。读取正文请直接调用 "
            "read_published_deliverable 并传 path，它会自动抽取文字；"
            "不要用 read_file 读它（会报 UNSUPPORTED_ENCODING），"
            "也不要用 extract_document_text（它只在当前运行的工作区里找文件）。"
            if binary
            else "这是文本类交付物，可直接用 read_published_deliverable 传 path 读取，"
            "支持 offset / max_bytes 分页。"
        )
        return {
            "success": True,
            "data": {
                "task_frame_id": artifact.get("task_frame_id"),
                "path": path,
                "display_name": display_name,
                "size": size,
                "sha256": sha256,
                "content_type": (
                    mimetypes.guess_type(display_name)[0] or "application/octet-stream"
                ),
                "is_binary_document": binary,
                "published_at": artifact.get("published_at"),
                "read_hint": hint,
            },
        }

    def _read_deliverable_document(
        self,
        workspace_root: Any,
        path: str,
        artifact: dict[str, Any],
        *,
        task_frame_id: str,
    ) -> dict[str, Any]:
        """抽取二进制文档（docx/pdf 等）的正文并内联返回。

        为什么不落盘成中间文件再让模型读第二遍：那正好是 `extract_document_text`
        的老路——多一次工具调用、多一个决策轮。这里直接把正文放进结果，
        模型一步到位。体积由 ``_DELIVERABLE_TEXT_MAX_CHARS`` 兜住。
        """

        opened = None
        try:
            opened = open_harness_artifact(workspace_root, path)
            if opened.size > _DELIVERABLE_DOCUMENT_MAX_BYTES:
                return _failure(
                    "DOCUMENT_TOO_LARGE",
                    f"文档 {opened.size} 字节，超过可抽取上限"
                    f"（{_DELIVERABLE_DOCUMENT_MAX_BYTES} 字节）。",
                )
            # OpenedHarnessArtifact 只有 iter_bytes()，没有 read()：
            # 它是持有 fd 的流式读取器，读完后自带 close()（幂等）。
            raw = b"".join(opened.iter_bytes())
        except (HarnessArtifactAccessError, OSError):
            return _failure(
                "PUBLISHED_DELIVERABLE_NOT_FOUND",
                "历史交付物不存在或无法安全读取。",
            )
        finally:
            if opened is not None:
                opened.close()

        try:
            text, document_format = extract_text(Path(path).name, raw)
        except Exception as exc:  # noqa: BLE001 - 解析失败要转成显式错误码
            return _failure(
                "DOCUMENT_EXTRACTION_FAILED",
                f"文档正文抽取失败：{type(exc).__name__}",
                details={"path": path},
            )

        full_length = len(text)
        truncated = full_length > _DELIVERABLE_TEXT_MAX_CHARS
        if truncated:
            text = text[:_DELIVERABLE_TEXT_MAX_CHARS]

        display_name = str(artifact.get("display_name") or Path(path).name)
        self._emit_trace(
            "read_published_deliverable_extracted",
            {
                "path": path,
                "format": document_format,
                "characters": full_length,
                "truncated": truncated,
            },
        )
        return {
            "success": True,
            "data": {
                "task_frame_id": task_frame_id,
                "path": path,
                "display_name": display_name,
                "format": document_format,
                "content": text,
                "characters": full_length,
                "truncated": truncated,
                "published_at": artifact.get("published_at"),
                "notice": (
                    f"以上为该文档的正文文字（共 {full_length} 字）。"
                    + ("内容过长已截断。" if truncated else "")
                    + "这是你自己生成的报告，无需再核对文件是否存在。"
                ),
            },
        }

    def _allowed_knowledge_base_ids(self) -> set[str]:
        """当前 TaskFrame 冻结清单里授权的知识库 id。

        ``read_knowledge_source`` 与 ``knowledge_search`` 共用同一份授权，
        避免「检索受限但按 id 能读全租户」的越权通道。
        """

        for descriptor in self._descriptors.values():
            if descriptor.kind != "knowledge":
                continue
            raw = (descriptor.metadata or {}).get("allowed_knowledge_base_ids")
            if not isinstance(raw, list):
                continue
            return {str(item).strip() for item in raw if str(item).strip()}
        return set()

    def _read_knowledge_source(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """按 id 取知识原文的窄接口。

        知识检索结果内联后正文会按预算裁剪；需要逐字引用、核对数字或看完整段落时，
        用本工具按 ``chunk_id`` / ``concept_id`` 取回原文，而不是去读整包 JSON。
        """

        allowed = self._allowed_knowledge_base_ids()
        if not allowed:
            return _failure(
                "KNOWLEDGE_NOT_AVAILABLE",
                "当前 TaskFrame 没有已授权的知识库。",
            )
        chunk_ids = _unique_non_empty(arguments.get("chunk_ids"))
        concept_ids = _unique_non_empty(arguments.get("concept_ids"))
        if not chunk_ids and not concept_ids:
            return _failure(
                "INVALID_ARGUMENTS",
                "chunk_ids 或 concept_ids 至少提供一个。",
            )
        raw_max_chars = arguments.get("max_chars")
        if raw_max_chars is None:
            max_chars = _KNOWLEDGE_SOURCE_READ_DEFAULT_CHARS
        elif isinstance(raw_max_chars, bool) or not isinstance(raw_max_chars, int):
            return _failure("INVALID_ARGUMENTS", "max_chars 必须是整数。")
        else:
            max_chars = max(200, min(raw_max_chars, _KNOWLEDGE_SOURCE_READ_MAX_CHARS))
        sources: list[dict[str, Any]] = []
        missing: list[str] = []
        for chunk_id in chunk_ids[:_KNOWLEDGE_SOURCE_READ_MAX_IDS]:
            row = self.db.get(KnowledgeChunk, chunk_id)
            if (
                row is None
                or row.tenant_id != self.tenant_id
                or str(row.knowledge_base_id or "") not in allowed
            ):
                missing.append(chunk_id)
                continue
            metadata = row.metadata_json or {}
            content = str(row.content or "")
            sources.append(
                {
                    "kind": "chunk",
                    "chunk_id": row.id,
                    "document_id": row.document_id,
                    "bucket_id": row.bucket_id,
                    "section_path": metadata.get("section_path"),
                    "title": metadata.get("section_title") or metadata.get("bucket_title"),
                    "page": metadata.get("section_title"),
                    "summary": row.summary,
                    "content": _clip_for_read(content, max_chars),
                    "truncated": len(content) > max_chars,
                    "content_chars": len(content),
                }
            )
        for concept_id in concept_ids[:_KNOWLEDGE_SOURCE_READ_MAX_IDS]:
            row = self.db.get(KnowledgeConcept, concept_id)
            if row is None:
                row = self.db.exec(
                    select(KnowledgeConcept)
                    .where(KnowledgeConcept.tenant_id == self.tenant_id)
                    .where(KnowledgeConcept.concept_id == concept_id)
                ).first()
            if (
                row is None
                or row.tenant_id != self.tenant_id
                or str(row.knowledge_base_id or "") not in allowed
            ):
                missing.append(concept_id)
                continue
            content = str(row.content_md or "")
            sources.append(
                {
                    "kind": "concept",
                    "concept_id": row.concept_id,
                    "document_id": row.document_id,
                    "title": row.title,
                    "summary": row.description,
                    "content": _clip_for_read(content, max_chars),
                    "truncated": len(content) > max_chars,
                    "content_chars": len(content),
                }
            )
        self._emit_trace(
            "knowledge_source_read",
            {
                "requested": len(chunk_ids) + len(concept_ids),
                "returned": len(sources),
                "missing": missing[:5],
            },
        )
        return {
            "success": True,
            "data": {
                "sources": sources,
                "missing": missing,
                "notice": (
                    "以上为知识库原文；引用时请使用 knowledge_search 返回的编号，"
                    "并保持原文措辞不要改写数字与专有名词。"
                ),
            },
        }

    def _search_web(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """互联网检索（Harness 内部能力）。

        只有员工级开关打开时本能力才会出现在冻结清单里，因此这里不再重复
        判权；但仍要做「本能力是否仍在清单中」的软校验，防止快照陈旧。

        返回形状与 ``knowledge_search`` 对齐（``data.chunks`` +
        ``data.evidence_pack``）：引用卡片、正文引用编号、公开 API 结果
        投影都复用同一条链路，不需要为网页结果单开一套。
        """

        query = str(arguments.get("query") or "").strip()
        if not query:
            return _failure("INVALID_ARGUMENTS", "web_search query 不能为空。")
        # 站点限定：空/缺省表示不限站点。归一化在检索层做（那里还要用它
        # 过滤结果），这里只做类型校验 —— 传了非字符串说明模型把参数写歪了，
        # 直接告诉它，比默默当成「不限站点」更省一轮。
        raw_site = arguments.get("site")
        if raw_site is None:
            site = ""
        elif isinstance(raw_site, str):
            site = raw_site.strip()
        else:
            return _failure("INVALID_ARGUMENTS", "site 必须是字符串域名，例如 \"gov.cn\"。")
        raw_max = arguments.get("max_results")
        settings = get_settings()
        default_max = max(1, min(int(settings.web_search_max_results), 20))
        if raw_max is None:
            max_results = default_max
        elif isinstance(raw_max, bool) or not isinstance(raw_max, int):
            return _failure("INVALID_ARGUMENTS", "max_results 必须是整数。")
        else:
            max_results = max(1, min(raw_max, default_max))
        try:
            result = search_web(
                WebSearchQuery(
                    query=query,
                    max_results=max_results,
                    site=site,
                    engines=settings.web_search_engine_list,
                    timeout_seconds=settings.web_search_timeout_seconds,
                    resolve_redirects=settings.web_search_resolve_redirects,
                )
            )
        except WebSearchError as exc:
            # 显式错误码透给模型：让它知道「是检索被拦/失败」而不是
            # 「搜了但没有结果」——后者会让它自信地回答「未找到相关信息」。
            self._emit_trace(
                "web_search_failed",
                {
                    "query": query,
                    "site": site,
                    "error_code": exc.code,
                    "retryable": exc.retryable,
                    "attempts": exc.details.get("attempts") or [],
                },
            )
            return _failure(
                exc.code,
                exc.message,
                retryable=exc.retryable,
                details=exc.details,
            )
        payload = result.to_payload()
        self._emit_trace(
            "web_search_completed",
            {
                "query": query,
                # 实际送引擎的词 + 改写类型：线上排查「检索到了黄历站」这类
                # 问题时，光看 result_count=8 会误判成检索成功。
                "search_query": result.search_query,
                "query_rewrite": result.query_rewrite,
                "engine": result.engine,
                # 站点限定是否真的生效：site 为空说明没限定；site_filtered>0
                # 说明引擎无视了 site: 语法、是靠本地域名筛兜住的。
                "site": result.site,
                "site_filtered": result.site_filtered,
                "result_count": result.count,
                "sufficient": result.sufficient,
                "elapsed_ms": result.elapsed_ms,
                "attempts": [
                    {
                        "engine": item.get("engine"),
                        "ok": item.get("ok"),
                        "error_code": item.get("error_code") or "",
                    }
                    for item in result.attempts
                ],
            },
        )
        data: dict[str, Any] = dict(payload)
        if not result.sufficient:
            # 召回不足必须显式告知模型，否则它会拿 1 条摘要硬答成定论。
            data["notice"] = (
                f"{result.insufficient_reason}"
                "回答时请明确说明「公开信息有限」，不要给出确定性结论，"
                "必要时向用户追问更具体的检索方向。"
            )
        return {
            "success": True,
            "data": data,
            "result_count": result.count,
            "citations": result.to_citations(),
        }

    def _fetch_page(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """抓取网页正文（Harness 内部能力），与 ``web_search`` 同开关。

        为什么单独存在：``web_search`` 返回的是搜索引擎摘要（实测 50~140 字，
        结尾带「… 阅读更多」），只够判断「这条法规存在」，拿不出条文原文。
        需要逐字引用时必须把 URL 落到正文，否则模型只能反复换词重试，
        最后既没有原文、又可能跳过产出步骤。

        返回形状刻意保持「一段文本 + 元数据」，不再套 ``chunks``：正文是
        单一文档，没有多条目，套检索的形状只会让模型误以为还有别的条目。
        """

        url = str(arguments.get("url") or "").strip()
        if not url:
            return _failure("INVALID_ARGUMENTS", "fetch_page url 不能为空。")
        raw_max = arguments.get("max_chars")
        if raw_max is None:
            max_chars = DEFAULT_MAX_CHARS
        elif isinstance(raw_max, bool) or not isinstance(raw_max, int):
            return _failure("INVALID_ARGUMENTS", "max_chars 必须是整数。")
        else:
            # 上限压到 MAX_ALLOWED_CHARS 而不是随手 clamp 到 20000：
            # 结果要进 transcript，而 transcript 预算只有 12000 且对非知识检索
            # 结果**不做降档**，超了直接截成半截 JSON（preview），模型读不懂，
            # 这次抓取就完全白费。宁可少给正文，也不能给一段读不了的东西。
            max_chars = max(500, min(raw_max, MAX_ALLOWED_CHARS))

        # 同一 run 内完全相同的抓取直接复用。
        #
        # 现场记录（2026-12-03）：模型连着两次用一模一样的参数抓同一个
        # gov.cn 页面（第二次出现在 1.5s 之后，参数逐字节相同）。多花的不是
        # 那 46ms 的网络时间，而是一个决策轮次，加上把 5000 字正文又塞进
        # transcript 一遍——之后每次决策都要重读它。
        cache_key = f"{url}|{max_chars}"
        cached = self._page_cache.get(cache_key)
        if cached is not None:
            self._emit_trace(
                "fetch_page_cache_hit",
                {"url": url, "max_chars": max_chars},
            )
            replay = copy.deepcopy(cached)
            replay["data"]["cache_hit"] = True
            replay["data"]["notice"] = (
                "同一地址与同一下限在本轮已抓过，以上是复用结果（未重新请求）。"
                "正文与上次完全一致，不要再抓第二遍。"
            )
            return replay

        try:
            page = fetch_page(url, max_chars=max_chars)
        except PageFetchError as exc:
            # 显式错误码透给模型：让它区分「地址错」「被拦」「不是文本页」
            # 与「页面没内容」。含糊的失败会让它对着同一个坏地址反复重试。
            self._emit_trace(
                "fetch_page_failed",
                {
                    "url": url,
                    "error_code": exc.code,
                    "retryable": exc.retryable,
                },
            )
            return _failure(exc.code, exc.message, retryable=exc.retryable)

        self._emit_trace(
            "fetch_page_completed",
            {
                "url": url,
                "final_url": page.final_url,
                "total_chars": page.total_chars,
                "returned_chars": len(page.text),
                "truncated": page.truncated,
                "elapsed_ms": page.elapsed_ms,
            },
        )
        data = page.to_payload()
        if page.truncated:
            data["notice"] = (
                f"正文共 {page.total_chars} 字，已截断为前 {len(page.text)} 字。"
                "若需要的条文在截断处之后，调高 max_chars 重新抓取。"
            )
        else:
            data["notice"] = (
                "以上为页面正文原文，可直接逐字引用。"
                "引用时请标注页面标题与 URL，不要改写条文里的数字与专有名词。"
            )
        # 抓到的正文由 Harness 自动累积到工作区文件，模型不必再手抄一遍。
        sources_file = self._accumulate_fetched_source(
            url=page.final_url,
            title=page.title,
            text=page.text,
        )
        if sources_file:
            data["sources_file"] = sources_file
            data["sources_hint"] = (
                f"本次抓取的正文已自动追加到 {sources_file}（无需你用 write_file 手写）。"
                f"需要按条款号逐字取原文时，直接把该路径传给脚本的 --sources 参数。"
            )
        articles = data.get("articles") or []
        if articles:
            # 现场故障（2026-12-01）：模型看不到条款目录，只能逐条 exec_command
            # 打印正文试探「第七条在哪」，一次运行里探了 10 次、动作数打满 16
            # 被中途中断。把条标一次列全 + 明确禁止翻正文，才能掐掉这条路径。
            data["articles_hint"] = (
                f"本页条标：{'、'.join(articles)}。"
                "直接在 laws[].article 写条号，脚本会按条号逐字截取原文；"
                "不要用 exec_command/read_file 去正文里 find 条号（白烧动作轮次）。"
            )
        result = {
            "success": True,
            "data": data,
            "citations": [
                {
                    "index": 1,
                    "title": page.title or page.final_url,
                    "url": page.final_url,
                    "source_ref": page.final_url,
                    "source_type": "web",
                }
            ],
        }
        # 只缓存成功结果：失败（超时、被拦、不是文本页）往往是瞬时的，
        # 缓存下来等于替模型放弃重试机会。
        self._page_cache[cache_key] = copy.deepcopy(result)
        return result

    def _accumulate_fetched_source(
        self,
        *,
        url: str,
        title: str,
        text: str,
    ) -> str | None:
        """把本次抓取的正文追加进 Harness 自己维护的原文池，返回其相对路径。

        ## 为什么必须由 Harness 做

        原先的设计是「模型把 ``fetch_page`` 的 5000 字正文原样写成
        ``sources.json``」。实测代价极高：那一次 ``write_file`` 的决策间隙
        高达 **11.9s / 12.8s**（两次现场记录），因为它要求模型把整段网页正文
        逐字重新生成一遍——摘要是 50 字，正文是 5000 字，输出 token 直接决定
        延迟（实测约 190 tok/s）。

        正文本来就在 Harness 手里，让它自己落盘即可，模型的输出量归零。

        文件放在 ``.harness/`` 下有两个原因：
        ① ``_is_user_facing_workspace_file`` 排除该目录，不会误进下载列表；
        ② 这是纯中间数据，用户不该看到。

        同一 URL 重复抓取时**替换**旧条目而不是追加，避免模型换个
        ``max_chars`` 重抓就产生重复来源、把 ``laws[].source`` 索引打乱。
        """

        target = self.workspace_root / _FETCHED_SOURCES_RELATIVE_PATH
        existing: list[dict[str, Any]] = []
        try:
            raw = target.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                existing = [
                    item
                    for item in parsed
                    if isinstance(item, dict) and str(item.get("url") or "").strip()
                ]
        except (OSError, ValueError):
            # 文件不存在 / 内容损坏 → 从空列表重建。这是纯缓存，不值得报错。
            existing = []

        entry = {"url": url, "title": title or url, "text": text}
        replaced = False
        for index, item in enumerate(existing):
            if str(item.get("url") or "").strip() == url:
                existing[index] = entry
                replaced = True
                break
        if not replaced:
            existing.append(entry)

        # 只保留最近 N 份，防止一轮任务里反复抓取把文件撑大。
        if len(existing) > _FETCHED_SOURCES_MAX_ENTRIES:
            existing = existing[-_FETCHED_SOURCES_MAX_ENTRIES:]

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(existing, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except OSError:
            # 落盘失败不影响本次抓取结果：正文已经内联在 data 里，模型仍可引用。
            self._emit_trace(
                "fetch_page_sources_persist_failed",
                {"url": url},
            )
            return None
        return _FETCHED_SOURCES_RELATIVE_PATH

    def _search_capabilities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return _failure("INVALID_ARGUMENTS", "capability_search query 不能为空。")
        raw_kinds = arguments.get("kinds")
        allowed_kinds = {"general_skill", "tool", "knowledge", "file"}
        kinds: set[str] | None = None
        if raw_kinds is not None:
            if not isinstance(raw_kinds, list) or any(
                not isinstance(item, str) or item not in allowed_kinds
                for item in raw_kinds
            ):
                return _failure(
                    "INVALID_ARGUMENTS",
                    "capability_search kinds 包含不支持的能力类型。",
                )
            kinds = set(raw_kinds)
        raw_limit = arguments.get("limit", 8)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            return _failure(
                "INVALID_ARGUMENTS",
                "capability_search limit 必须是整数。",
            )
        limit = max(1, min(raw_limit, CAPABILITY_SEARCH_MAX_RESULTS))
        matches = search_capability_descriptors(
            self._descriptors.values(),
            query,
            kinds=kinds,
            limit=limit,
        )
        if matches:
            notice = "搜索结果仍未激活；选择后调用 capability_describe 加载完整 schema。"
        else:
            # 生产 session 实测：员工只绑了 1 个技能时，模型连续 8 次
            # capability_search 找根本不存在的「知识库 / 联网检索」，每次
            # match_count=0 却仍收到「选择后 describe」的提示，于是继续搜。
            # 零结果必须明确说「这里没有」，否则是在鼓励重复搜索。
            notice = (
                "当前数字员工未配置此类能力（match_count=0）；请勿换词反复搜索。"
                "请只使用 task_requirement.capability_manifest 中已列出的能力完成任务，"
                "或说明当前能力无法完成。"
            )
        payload = {
            "snapshot_revision": self.manifest.snapshot_revision,
            "query": query,
            "matches": [
                catalog_entry(item).model_dump(mode="json") for item in matches
            ],
            "match_count": len(matches),
            "notice": notice,
        }
        self._emit_trace(
            "capability_search_completed",
            {
                "query": query,
                "kinds": sorted(kinds) if kinds else [],
                "match_count": len(matches),
                "matches": [item.name for item in matches],
            },
        )
        return {"success": True, "data": payload}

    def _describe_capabilities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_refs = arguments.get("capabilities")
        if not isinstance(raw_refs, list) or not raw_refs or len(raw_refs) > 8:
            return _failure(
                "INVALID_ARGUMENTS",
                "capability_describe capabilities 必须包含 1 到 8 个能力名称或 ID。",
            )
        refs = [str(item or "").strip() for item in raw_refs]
        if any(not item for item in refs) or len(set(refs)) != len(refs):
            return _failure(
                "INVALID_ARGUMENTS",
                "capability_describe capabilities 不能包含空值或重复项。",
            )
        by_ref = {
            ref: descriptor
            for descriptor in self._descriptors.values()
            for ref in (descriptor.capability_id, descriptor.name)
        }
        activated: list[dict[str, Any]] = []
        not_found: list[str] = []
        revoked: list[str] = []
        for ref in refs:
            descriptor = by_ref.get(ref)
            if descriptor is None or descriptor.kind == "internal":
                not_found.append(ref)
                continue
            if self._currently_authorized_descriptor(descriptor) is None:
                revoked.append(ref)
                continue
            activated.append(model_descriptor(descriptor).model_dump(mode="json"))
            self._activated_names.add(descriptor.name)
        self._emit_trace(
            "capability_described",
            {
                "requested": refs,
                "activated": [item["name"] for item in activated],
                "not_found": not_found,
                "revoked": revoked,
            },
        )
        if not activated:
            return _failure(
                "CAPABILITY_NOT_AVAILABLE",
                "请求的能力不存在或已不可用。",
            )
        return {
            "success": True,
            "data": {
                "snapshot_revision": self.manifest.snapshot_revision,
                "activated_capabilities": activated,
                "not_found": not_found,
                "revoked": revoked,
                "notice": "以上能力已在当前 TaskFrame AgentLoop 中激活。",
            },
        }
