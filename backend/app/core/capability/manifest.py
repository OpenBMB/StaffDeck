from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from app.agents.branching import (
    get_agent,
    is_bound_resource_visible_for_agent,
    is_open_gallery_resource,
    visible_knowledge_base_versions,
    visible_tool_rows,
)
from app.capabilities.local_general_skill import package_from_row
from app.config import get_settings
from app.core.base.request_compiler import (
    CapabilityDescriptor,
    CapabilityManifest,
    current_step_capability_refs,
)
from app.db.models import (
    AgentResourceBinding,
    GeneralSkill,
    KnowledgeBase,
    MCPServer,
    Skill,
    Tool,
    UIConfig,
)
from app.harness import (
    build_file_tool_registry,
    register_command_tools,
    register_skill_script_tools,
)
from app.harness.sandbox import available_backend

RESERVED_HARNESS_CAPABILITY_NAMES = {
    "capability_search",
    "capability_describe",
    "list_published_deliverables",
    "read_published_deliverable",
    "exec_command",
    "run_skill_script",
    "knowledge_search",
    "read_knowledge_chunk",
}


class CapabilityAuthorizationError(RuntimeError):
    pass


class CapabilityManifestBuilder:
    def __init__(self, db: Session):
        self.db = db

    def build(
        self,
        tenant_id: str,
        agent_id: str | None,
        skill: Skill | None,
        step_id: str | None,
        *,
        # light=True：给 slash-commands 这类「只用 name/slug/描述做展示」的读路径。
        # 跳过 content_digest/package_digest 计算（它们语义上需要完整文件包，
        # 20MB 包逐条 json 序列化 + sha256 是清单接口秒级耗时的大头）。light 模式
        # 不做 digest 字段，能力锁定执行时 invoker 仍会用完整 build 重新校验，语义不受影响。
        light: bool = False,
        # 本轮是否启用互联网检索（聊天输入框开关 / 公开 API web_search 参数）。
        # 默认 False：web_search 能力不进入冻结清单，模型无从调用。
        # 授权校验重建清单时必须传**同一个值**（invoker 持有该标志），
        # 否则开启态会被误判为「授权已撤销」。
        web_search: bool = False,
    ) -> CapabilityManifest:
        if agent_id and get_agent(self.db, tenant_id, agent_id) is None:
            raise CapabilityAuthorizationError("当前员工不存在、已归档或不属于该租户。")
        refs = current_step_capability_refs(skill, step_id)
        available: list[CapabilityDescriptor] = []
        unavailable: list[CapabilityDescriptor] = []

        available.extend(_internal_capability_descriptors())
        ui_config = self.db.get(UIConfig, tenant_id)
        sandbox_enabled = bool(getattr(ui_config, "sandbox_enabled", False))

        builtin_registry = build_file_tool_registry()
        register_command_tools(builtin_registry)
        register_skill_script_tools(builtin_registry)
        for spec in builtin_registry.specs():
            is_command = spec.name in {"exec_command", "run_skill_script"}
            available.append(
                CapabilityDescriptor(
                    capability_id=(
                        f"builtin.command.{spec.name}" if is_command else f"builtin.fs.{spec.name}"
                    ),
                    name=spec.name,
                    kind="file",
                    description=spec.description,
                    input_schema=dict(spec.input_schema),
                    metadata={
                        "provider": ("builtin.command" if is_command else "builtin.fs"),
                        "side_effect": spec.side_effect,
                        **(
                            {
                                "sandbox": (
                                    available_backend() or "unavailable"
                                    if sandbox_enabled
                                    else "disabled_by_admin"
                                )
                            }
                            if is_command
                            else {}
                        ),
                    },
                )
            )

        visible_general = _visible_general_skills(self.db, tenant_id, agent_id)
        general_by_ref = {ref: row for row in visible_general for ref in (row.id, row.slug)}
        for row in visible_general:
            scope = _scope(row)
            if scope is None:
                unavailable.append(
                    _unavailable(
                        row.id,
                        f"general_skill.{row.slug}",
                        "general_skill",
                        "general",
                        "能力范围配置无效，已按 fail-closed 禁用。",
                    )
                )
                continue
            explicitly_allowed = any(
                general_by_ref.get(ref) is row for ref in refs["general_skill_ids"]
            )
            if scope == "sop_specific" and not explicitly_allowed:
                continue
            available.append(
                CapabilityDescriptor(
                    capability_id=row.id,
                    name=f"general_skill.{row.slug}",
                    kind="general_skill",
                    capability_scope=scope,
                    description=row.description or row.name,
                    input_schema={
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "当前 TaskFrame 中要交给该技能处理的具体需求。",
                            },
                            "operation": {
                                "type": "string",
                                "enum": ["read"],
                                "description": (
                                    "使用 read 将经过快照校验的 SKILL.md 和包内文件说明加载到 "
                                    "当前 AgentLoop；技能只提供执行指导，不会生成或运行临时代码。"
                                ),
                            },
                        },
                        "required": ["query", "operation"],
                    },
                    metadata={
                        "slug": row.slug,
                        "display_name": row.name,
                        "execution_policy": "instructions_only",
                        "script_execution": "use_harness_tools",
                        "permissions": dict(row.permissions_json or {}),
                        "runtime_config": dict(row.runtime_config_json or {}),
                        "sop_explicitly_allowed": explicitly_allowed,
                        **({} if light else {
                            "content_digest": general_skill_snapshot_digest(row),
                            "package_digest": package_from_row(row).digest,
                        }),
                    },
                )
            )

        visible_tools = visible_tool_rows(self.db, tenant_id, agent_id, include_inactive=False)
        tool_by_ref = {ref: row for row in visible_tools for ref in (row.id, row.name)}
        for row in visible_tools:
            app_config = (row.config_json or {}).get("mcp_apps")
            if isinstance(app_config, dict):
                visibility = app_config.get("visibility")
                if isinstance(visibility, list) and "model" not in visibility:
                    # App-only controls stay callable from their isolated view but are not
                    # advertised to the conversation model.
                    continue
            # HTTP tools are first-class agent tools: they are not gated by SOP
            # membership or allowed_skills. MCP keeps the legacy scoped behavior.
            is_http_tool = (row.tool_type or "http") == "http"
            scope = _scope(row)
            explicitly_allowed = any(tool_by_ref.get(ref) is row for ref in refs["tool_ids"])
            if is_http_tool:
                scope = scope or "general"
            else:
                if scope is None:
                    unavailable.append(
                        _unavailable(
                            row.id,
                            row.name,
                            "tool",
                            "general",
                            "能力范围配置无效，已按 fail-closed 禁用。",
                        )
                    )
                    continue
                if scope == "sop_specific" and not explicitly_allowed:
                    continue
                if row.allowed_skills_json and (
                    skill is None or skill.skill_id not in row.allowed_skills_json
                ):
                    if explicitly_allowed:
                        unavailable.append(
                            _unavailable(
                                row.id,
                                row.name,
                                "tool",
                                scope,
                                "当前工具的 allowed_skills 未授权该 SOP。",
                            )
                        )
                    continue
            invocation_name = _available_invocation_name(row.name, row.id, available)
            available.append(
                CapabilityDescriptor(
                    capability_id=row.id,
                    name=invocation_name,
                    kind="tool",
                    capability_scope=scope,
                    description=row.description or row.display_name or row.name,
                    input_schema=dict(row.input_schema or {}),
                    metadata={
                        "tool_type": row.tool_type,
                        "method": row.method,
                        "source_tool_name": row.name,
                        "display_name": row.display_name or row.name,
                        "content_digest": tool_snapshot_digest(self.db, row),
                        "sop_explicitly_allowed": explicitly_allowed,
                    },
                )
            )

        visible_knowledge = visible_knowledge_base_versions(
            self.db, tenant_id, agent_id, include_inactive=False
        )
        allowed_knowledge_ids: list[str] = []
        allowed_knowledge_version_ids: list[str] = []
        knowledge_version_by_base_id: dict[str, str] = {}
        knowledge_scope_by_base_id: dict[str, str] = {}
        knowledge_scopes: list[str] = []
        valid_knowledge_ids: set[str] = set()
        for kb_id, version in visible_knowledge.items():
            scope = _scope(version)
            if scope == "general":
                root = self.db.get(KnowledgeBase, kb_id)
                scope = _scope(root) if root is not None else scope
            if scope is None:
                if kb_id in refs["knowledge_base_ids"]:
                    unavailable.append(
                        _unavailable(
                            kb_id,
                            kb_id,
                            "knowledge",
                            "general",
                            "能力范围配置无效，已按 fail-closed 禁用。",
                        )
                    )
                continue
            if scope == "sop_specific" and kb_id not in refs["knowledge_base_ids"]:
                continue
            valid_knowledge_ids.add(kb_id)
            allowed_knowledge_ids.append(kb_id)
            allowed_knowledge_version_ids.append(version.id)
            knowledge_version_by_base_id[kb_id] = version.id
            knowledge_scope_by_base_id[kb_id] = scope
            knowledge_scopes.append(scope)
        if allowed_knowledge_ids:
            available.append(
                CapabilityDescriptor(
                    capability_id="knowledge.search",
                    name="knowledge_search",
                    kind="knowledge",
                    capability_scope=(
                        "sop_specific"
                        if all(scope == "sop_specific" for scope in knowledge_scopes)
                        else "general"
                    ),
                    description="检索当前 TaskFrame 已授权的企业知识库。",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "knowledge_base_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "max_chunks": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 12,
                            },
                        },
                        "required": ["query"],
                    },
                    metadata={
                        "allowed_knowledge_base_ids": allowed_knowledge_ids,
                        "allowed_knowledge_base_version_ids": (allowed_knowledge_version_ids),
                        "knowledge_version_by_base_id": knowledge_version_by_base_id,
                        "knowledge_scope_by_base_id": knowledge_scope_by_base_id,
                    },
                )
            )
            # 检索结果内联后正文按预算裁剪；需要逐字核对时按 id 取原文。
            # 只在真有知识库授权时出现（与 knowledge_search 同授权、同生命周期）。
            available.append(_knowledge_chunk_read_descriptor())

        # 互联网检索：**受本轮请求开关控制**，默认关闭。
        # 关闭时能力根本不出现在清单里 —— 模型连它的存在都看不到，
        # 与「工具停用」同一语义（不是靠提示词软约束）。
        # 之所以放在「授权清单」这一层而不是执行期拦截：这是能力**可达性**
        # 问题，不是权限问题。执行期拦截会让模型反复尝试调用再被拒，
        # 白烧一次 LLM 决策轮。
        if _web_search_enabled(bool(web_search)):
            available.append(_web_search_descriptor())
            # 抓正文能力与检索**同一个开关**：两者本质是同一个「访问外网」
            # 授权，拆成两个开关只会让技能写得更复杂，而企业要么能联网、
            # 要么不能，不存在「能搜但不能抓」的真实需求。
            #
            # 为什么必须有它：web_search 只返回 50~140 字的搜索摘要（结尾
            # 带「… 阅读更多」），而法规核查这类任务要求逐字引用条款原文。
            # 缺了这一环，模型只能反复换词重试，最后既拿不到原文又跳过了
            # 产出步骤 —— 现场表现就是「没有产物可下载」。
            available.append(_fetch_page_descriptor())

        unavailable.extend(
            self._unavailable_explicit_refs(
                tenant_id,
                refs,
                general_by_ref,
                tool_by_ref,
                valid_knowledge_ids,
            )
        )
        snapshot_revision = _snapshot_revision(available, unavailable)
        return CapabilityManifest(
            available=available,
            unavailable_references=unavailable,
            snapshot_revision=snapshot_revision,
        )

    def _unavailable_explicit_refs(
        self,
        tenant_id: str,
        refs: dict[str, list[str]],
        general_by_ref: dict[str, GeneralSkill],
        tool_by_ref: dict[str, Tool],
        knowledge_ids: set[str],
    ) -> list[CapabilityDescriptor]:
        unavailable: list[CapabilityDescriptor] = []
        for ref in refs["general_skill_ids"]:
            if ref not in general_by_ref:
                unavailable.append(
                    _unavailable(
                        ref,
                        ref,
                        "general_skill",
                        "sop_specific",
                        _explicit_reason(self.db.get(GeneralSkill, ref), tenant_id),
                    )
                )
        for ref in refs["tool_ids"]:
            if ref not in tool_by_ref:
                unavailable.append(
                    _unavailable(
                        ref,
                        ref,
                        "tool",
                        "sop_specific",
                        _explicit_reason(self.db.get(Tool, ref), tenant_id),
                    )
                )
        for ref in refs["knowledge_base_ids"]:
            if ref not in knowledge_ids:
                unavailable.append(
                    _unavailable(
                        ref,
                        ref,
                        "knowledge",
                        "sop_specific",
                        _explicit_reason(self.db.get(KnowledgeBase, ref), tenant_id),
                    )
                )
        return unavailable


def _knowledge_chunk_read_descriptor() -> CapabilityDescriptor:
    """按 chunk_id / concept_id 取知识原文的窄接口。

    ``knowledge_search`` 的内联载荷按预算裁剪正文（见 app/knowledge/search_payload.py）。
    需要逐字引用原文时，模型按返回的 ``chunk_id`` 取回完整正文，而不是去读整包 JSON
    或猜测未读到的内容。授权范围与 ``knowledge_search`` 完全一致。
    """

    return CapabilityDescriptor(
        capability_id="builtin.knowledge.read",
        name="read_knowledge_chunk",
        kind="internal",
        description=(
            "Read the full text of knowledge chunks (or OKF Wiki pages) by id. Use it "
            "when knowledge_search returned a trimmed excerpt and the exact wording, "
            "number or surrounding paragraph is required. Pass the chunk_id values "
            "from knowledge_search results verbatim."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "chunk_ids": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": 6,
                    "uniqueItems": True,
                    "description": "chunk_id values copied from knowledge_search results.",
                },
                "concept_ids": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": 6,
                    "uniqueItems": True,
                    "description": "concept_id values for OKF Wiki pages.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 200,
                    "maximum": 12_000,
                    "default": 4_000,
                    "description": "Per-source character budget.",
                },
            },
            "additionalProperties": False,
        },
        metadata={"provider": "harness", "side_effect": "read"},
    )


def _web_search_enabled(web_search_requested: bool) -> bool:
    """互联网检索能力是否放进冻结清单。

    两层判定（fail-closed，任一不满足即关闭）：

    1. 部署级总闸 ``WEB_SEARCH_DEFAULT_ENABLED`` —— 本地桌面版默认关，
       不想联网的部署一个环境变量就能整体禁用；
    2. **本轮请求**显式携带 ``web_search=True``（聊天输入框开关 /
       公开 API 参数）。这是用户点名的语义：默认关闭，打开才启用。

    为什么做成「本轮开关」而不是员工级配置：开关挂在聊天输入框上，
    是**每轮对话的选择**（像 ChatGPT 的 Search），不是员工档案里的
    管理配置。请求不携带就等于没开，不需要额外的存储与管理界面。
    """

    if not web_search_requested:
        return False
    return bool(get_settings().web_search_default_enabled)


def _web_search_descriptor() -> CapabilityDescriptor:
    """互联网检索能力描述符（``kind=internal``，由 Harness 进程内实现）。

    描述里刻意写清**何时该用、何时不该用**：这是模型唯一的决策依据，
    写成「搜索互联网」会让它在有知识库时也去搜。
    """

    max_results = max(1, min(int(get_settings().web_search_max_results), 20))
    return CapabilityDescriptor(
        capability_id="builtin.web.search",
        name="web_search",
        kind="internal",
        description=(
            "检索公开互联网（搜索引擎）获取企业知识库之外的实时或外部信息。"
            "适用：最新事件/新闻、政策法规、公开产品资料、通用常识、"
            "知识库明确没有覆盖的外部主题。"
            "不适用：企业内部制度/流程/人名/项目/合同——这些必须以 "
            "knowledge_search 的企业知识库为准，联网结果不可作为内部依据。"
            "若知识库已能回答，优先用知识库；两者都调用时，回答里要分开标注"
            "「企业内部知识」与「互联网来源」。"
            "每条结果都带 site（来源域名）字段：需要权威来源时，按 site 自行筛选，"
            "不要假定检索结果已按来源过滤。"
            "**需要指定站点时用 site 参数**（如 site=\"gov.cn\"）："
            "把域名写进 query 里会被部分引擎当普通关键词，通常是无效的。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "检索词。用关键实体与限定词，不要整句提问。"
                        "**不要**在这写站点名或站点限定语法，限定目标站点请用 site 参数；"
                        "写进 query 里只会被引擎当普通关键词匹配。"
                    ),
                },
                "site": {
                    "type": "string",
                    "description": (
                        "可选。把检索结果限定在指定站点/域名内，例如 "
                        "\"gov.cn\"（全部政务站）、\"mofcom.gov.cn\"（商务部）、"
                        "\"flk.npc.gov.cn\"（国家法律法规数据库）。"
                        "留空表示不限站点、检索整个公开互联网。"
                        "填域名即可，不要带 https:// 或路径。"
                        "若返回 SITE_NOT_MATCHED，说明该站点内没有结果，"
                        "应放宽到上级域名（如 mofcom.gov.cn → gov.cn）或不带 site 重试。"
                    ),
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": max_results,
                    "default": max_results,
                    "description": "最多返回条数。",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        metadata={"provider": "harness", "side_effect": "read"},
    )


def _fetch_page_descriptor() -> CapabilityDescriptor:
    """网页正文抓取能力描述符（``kind=internal``，Harness 进程内实现）。

    与 ``web_search`` 的分工必须写清楚：``web_search`` 只给搜索摘要
    （50~140 字、结尾常带「… 阅读更多」），**摘要不足以支撑逐字引用**。
    要拿到条文原文只能靠它。现场反复出现的错误是模型拿摘要当原文，
    或在检索里换词循环 —— 描述里直接点明「先搜后抓」的两段式。
    """

    return CapabilityDescriptor(
        capability_id="builtin.web.fetch_page",
        name="fetch_page",
        kind="internal",
        description=(
            "抓取一个已知 URL 的网页正文（去导航/脚本后的纯文本）。"
            "**web_search 只返回几十字的搜索摘要，不是正文**；凡是需要逐字引用、"
            "核对条款原文、复述具体条文数字的场合，都要用它把摘要落到原文。"
            "典型用法：先 web_search 拿到权威来源的 url，再对那个 url 调 fetch_page。"
            "不要对搜索结果里的每一条都抓——只抓你决定要引用的那一两条。"
            "只支持 http/https 的文本页面；内网/本地地址、PDF 与二进制会被拒绝。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "要抓取的页面地址，通常直接取自 web_search 结果的 url 字段。"
                        "必须是完整的 http/https 地址。"
                    ),
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 10000,
                    "description": (
                        "正文字符上限，默认 8000，最大 10000。超出会截断并标记 truncated。"
                        "一般不用改；上限不是随意定的 —— 更大的正文会被调用链截断成"
                        "读不懂的半截 JSON，反而白抓。"
                    ),
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        metadata={"provider": "harness", "side_effect": "read"},
    )


def _internal_capability_descriptors() -> list[CapabilityDescriptor]:
    return [
        CapabilityDescriptor(
            capability_id="builtin.deliverables.list",
            name="list_published_deliverables",
            kind="internal",
            description=(
                "List recent files published by earlier TaskFrames in this same conversation. "
                "Use this before continuing work from a document delivered in a previous turn."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 20,
                    },
                },
                "additionalProperties": False,
            },
            metadata={"provider": "harness", "side_effect": "read"},
        ),
        CapabilityDescriptor(
            capability_id="builtin.deliverables.read",
            name="read_published_deliverable",
            kind="internal",
            description=(
                "Read one file returned by list_published_deliverables. "
                "Pass task_frame_id and path exactly. "
                "PDF/DOCX and other binary documents are auto-extracted to plain text "
                "(no separate extract_document_text call needed). "
                "Omit path to get metadata only (size, sha256, type, how to read it), "
                "which is the cheapest first step for an old deliverable. "
                "Text files support offset / max_bytes paging via continuation_token."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task_frame_id": {"type": "string", "minLength": 1},
                    "path": {
                        "type": "string",
                        "description": (
                            "Deliverable path from list_published_deliverables. "
                            "Omit to return metadata only."
                        ),
                    },
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "max_bytes": {"type": "integer", "minimum": 1},
                    "continuation_token": {"type": "string", "minLength": 1},
                },
                "required": ["task_frame_id"],
                "additionalProperties": False,
            },
            metadata={"provider": "harness", "side_effect": "read"},
        ),
        CapabilityDescriptor(
            capability_id="builtin.discovery.search",
            name="capability_search",
            kind="internal",
            description=(
                "Search the complete frozen capability catalog for skills and tools "
                "relevant to the current TaskRequirement. Use this when the compact "
                "catalog is truncated or no visible candidate is clearly suitable."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "kinds": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["general_skill", "tool", "knowledge", "file"],
                        },
                        "uniqueItems": True,
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 8,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            metadata={"provider": "harness", "side_effect": "read"},
        ),
        CapabilityDescriptor(
            capability_id="builtin.discovery.describe",
            name="capability_describe",
            kind="internal",
            description=(
                "Load the full input schema for one or more authorized capabilities "
                "from the compact catalog or capability_search results. Described "
                "capabilities become callable in this TaskFrame AgentLoop."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "capabilities": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "minItems": 1,
                        "maxItems": 8,
                        "uniqueItems": True,
                        "description": "Capability IDs or invocation names to activate.",
                    }
                },
                "required": ["capabilities"],
                "additionalProperties": False,
            },
            metadata={"provider": "harness", "side_effect": "read"},
        ),
    ]


def tool_snapshot_digest(db: Session, tool: Tool) -> str:
    """Hash every persisted field that can change an external tool invocation."""

    server_payload: dict[str, Any] | None = None
    if tool.mcp_server_id:
        server = db.get(MCPServer, tool.mcp_server_id)
        if server is not None:
            server_payload = {
                "id": server.id,
                "tenant_id": server.tenant_id,
                "transport": server.transport,
                "url": server.url,
                "headers": server.headers_json or {},
                "command": server.command,
                "args": server.args_json or [],
                "env": server.env_json or {},
                "cwd": server.cwd,
                # 派生工具的调用超时取自 server，属于调用语义的一部分，
                # 中途变更要让已冻结的能力快照失效。
                "timeout_seconds": server.timeout_seconds,
                "enabled": server.enabled,
            }
    payload = {
        "id": tool.id,
        "tenant_id": tool.tenant_id,
        "name": tool.name,
        "tool_type": tool.tool_type,
        "method": tool.method,
        "url": tool.url,
        "headers": tool.headers_json or {},
        "auth": tool.auth_json or {},
        "config": tool.config_json or {},
        "input_schema": tool.input_schema or {},
        "output_schema": tool.output_schema or {},
        "allowed_skills": tool.allowed_skills_json or [],
        "mcp_server_id": tool.mcp_server_id,
        "capability_scope": tool.capability_scope,
        "mcp_server": server_payload,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def general_skill_snapshot_digest(skill: GeneralSkill) -> str:
    """Hash the package and every persisted field used by the skill runner."""

    package = package_from_row(skill)
    payload = {
        "id": skill.id,
        "tenant_id": skill.tenant_id,
        "slug": skill.slug,
        "name": skill.name,
        "description": skill.description,
        "homepage": skill.homepage,
        "package_digest": package.digest,
        "metadata": skill.metadata_json or {},
        "permissions": skill.permissions_json or {},
        "runtime_config": skill.runtime_config_json or {},
        "capability_scope": skill.capability_scope,
        "status": skill.status,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _visible_general_skills(
    db: Session, tenant_id: str, agent_id: str | None
) -> list[GeneralSkill]:
    agent = get_agent(db, tenant_id, agent_id)
    # slim 投影（exclude skill_files_json）：manifest/catalog 只需要 name/slug/描述等
    # 元信息，MB 级文件包整表拉取曾把 slash-commands 等清单接口拖到十几秒。
    # load_only 列表与 app/api/general_skills._GENERAL_SKILL_SLIM_COLUMNS 保持一致
    # （在 core 层内联定义，避免 core→api 的循环导入）。
    slim_columns = (
        GeneralSkill.id,
        GeneralSkill.tenant_id,
        GeneralSkill.slug,
        GeneralSkill.name,
        GeneralSkill.description,
        GeneralSkill.homepage,
        GeneralSkill.skill_markdown,
        GeneralSkill.metadata_json,
        GeneralSkill.status,
        GeneralSkill.capability_scope,
        GeneralSkill.permissions_json,
        GeneralSkill.runtime_config_json,
        GeneralSkill.created_at,
        GeneralSkill.updated_at,
    )
    rows = db.exec(
        select(GeneralSkill)
        .where(
            GeneralSkill.tenant_id == tenant_id,
            GeneralSkill.status == "published",
        )
        .options(load_only(*slim_columns))
    ).all()
    if agent_id and not agent:
        return []
    if not agent or agent.is_overall:
        return [
            row for row in rows if is_open_gallery_resource(db, tenant_id, "general_skill", row)
        ]
    bindings = db.exec(
        select(AgentResourceBinding).where(
            AgentResourceBinding.tenant_id == tenant_id,
            AgentResourceBinding.agent_id == agent.id,
            AgentResourceBinding.resource_type == "general_skill",
            AgentResourceBinding.status == "active",
        )
    ).all()
    by_id = {row.id: row for row in rows}
    visible: list[GeneralSkill] = []
    for binding in bindings:
        row = by_id.get(binding.resource_id)
        if row is not None and is_bound_resource_visible_for_agent(
            db, tenant_id, "general_skill", row, binding
        ):
            visible.append(row)
    return visible


def _scope(row: object | None) -> str | None:
    value = str(getattr(row, "capability_scope", "") or "").strip()
    return value if value in {"general", "sop_specific"} else None


def _unavailable(
    capability_id: str,
    name: str,
    kind: str,
    scope: str,
    reason: str,
) -> CapabilityDescriptor:
    return CapabilityDescriptor(
        capability_id=capability_id,
        name=name,
        kind=kind,  # type: ignore[arg-type]
        capability_scope=scope,  # type: ignore[arg-type]
        available=False,
        unavailable_reason=reason,
    )


def _explicit_reason(row: object | None, tenant_id: str) -> str:
    if row is None or str(getattr(row, "tenant_id", "")) != tenant_id:
        return "SOP 引用的能力不存在。"
    return "SOP 引用的能力未发布、未启用或未绑定到当前员工。"


def _snapshot_revision(
    available: list[CapabilityDescriptor],
    unavailable: list[CapabilityDescriptor],
) -> str:
    def stable_key(item: CapabilityDescriptor) -> tuple[str, str, str]:
        return (item.kind, item.name, item.capability_id)

    payload = {
        "available": [item.model_dump(mode="json") for item in sorted(available, key=stable_key)],
        "unavailable": [
            item.model_dump(mode="json") for item in sorted(unavailable, key=stable_key)
        ],
    }
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
    )


def _available_invocation_name(
    preferred: str,
    capability_id: str,
    available: list[CapabilityDescriptor],
) -> str:
    # Knowledge is appended after external tools, so reserve its stable builtin
    # name up front as well as every descriptor already emitted.
    used = {item.name for item in available} | RESERVED_HARNESS_CAPABILITY_NAMES
    if preferred not in used:
        return preferred
    base = f"external_tool.{capability_id}"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}.{suffix}"
        suffix += 1
    return candidate
