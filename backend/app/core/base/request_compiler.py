from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.db.models import ChatSession, Skill
from app.session.session_schema import PlannedTaskFrame


CapabilityKind = Literal[
    "general_skill",
    "knowledge",
    "tool",
    "file",
    "internal",
]


class CapabilityDescriptor(BaseModel):
    capability_id: str
    name: str
    kind: CapabilityKind
    capability_scope: Literal["general", "sop_specific"] = "general"
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    available: bool = True
    unavailable_reason: str | None = None


class CapabilityCatalogEntry(BaseModel):
    capability_id: str
    name: str
    kind: CapabilityKind
    capability_scope: Literal["general", "sop_specific"] = "general"
    description: str = ""


class CapabilityManifest(BaseModel):
    available: list[CapabilityDescriptor] = Field(default_factory=list)
    catalog: list[CapabilityCatalogEntry] = Field(default_factory=list)
    catalog_total: int = 0
    catalog_truncated: bool = False
    catalog_budget_chars: int = 8_000
    unavailable_references: list[CapabilityDescriptor] = Field(default_factory=list)
    snapshot_revision: str = ""

    def allowed_names(self) -> set[str]:
        """可调用的规范能力名（只含 name，不含 capability_id 别名）。

        模型偶尔会照着 capability_id（``builtin.web.fetch_page``）调用，
        但别名归一必须在**解析**阶段做（``canonical_name``），不能塞进这个
        集合：

        2026-12-01 现场故障 —— 曾把 ``builtin.*`` 别名也加进来，结果
        step_loop 的错误提示按字母序取前 24 个，``builtin.*`` 全部排在前面，
        把 ``capability_search``、``capability_describe`` 挤出了列表；
        模型看到「可用能力里没有 capability_search」，于是真的去调它，
        又吃一个 TOOL_NOT_AVAILABLE。别名污染名单比原来的 bug 更糟。
        """

        return {
            item.name
            for item in self.available
            if item.available and str(item.name or "").strip()
        }

    def canonical_name(self, name: str) -> str | None:
        """把 name 或 ``builtin.*`` capability_id 折回规范能力名。

        解析失败返回 ``None``（调用方据此判定「能力不存在」）。
        这里不做任何「宽松匹配」：只认全等，避免把拼错的名称悄悄救回来。
        """

        probe = str(name or "").strip()
        if not probe:
            return None
        for item in self.available:
            if not item.available:
                continue
            if item.name == probe:
                return item.name
            # 只接受 builtin.* 形式的别名：内置能力的 id 是
            # ``builtin.web.fetch_page`` 这种规范标识，而 general_skill 的
            # id 只是 slug（``genskill-weather``），与 name 语义重复，不必兼容。
            capability_id = str(item.capability_id or "").strip()
            if capability_id.startswith("builtin.") and capability_id == probe:
                return item.name
        return None


class TaskRequirement(BaseModel):
    task_frame_id: str
    kind: Literal["sop", "conversation"]
    goal: str
    source_user_message: str = ""
    out_of_scope_task_intents: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)
    sop_context: dict[str, Any] = Field(default_factory=dict)
    required_slots: list[str] = Field(default_factory=list)
    known_slots: dict[str, Any] = Field(default_factory=dict)
    completion_criteria: list[str] = Field(default_factory=list)
    required_capability_names: list[str] = Field(default_factory=list)
    required_knowledge_base_ids: list[str] = Field(default_factory=list)
    allowed_transitions: list[dict[str, Any]] = Field(default_factory=list)
    memory_projection: list[dict[str, str]] = Field(default_factory=list)
    prior_task_results: list[dict[str, Any]] = Field(default_factory=list)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    published_deliverables: list[dict[str, Any]] = Field(default_factory=list)
    capability_manifest: CapabilityManifest = Field(default_factory=CapabilityManifest)


class TaskExecutionResult(BaseModel):
    task_frame_id: str
    status: Literal[
        "completed",
        "awaiting_user",
        "handoff",
        "failed",
        "blocked",
        "action_budget",
    ]
    reply_fragment: str = ""
    slot_updates: dict[str, Any] = Field(default_factory=dict)
    next_step_id: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    evidence_results: list[dict[str, Any]] = Field(default_factory=list)
    capability_results: list[dict[str, Any]] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    task_summary: str = ""
    action_count: int = 0
    error: dict[str, Any] | None = None
    structured_result: Any | None = None
    # A2UI（MVP）：缺槽询问附带的**表单描述**，由 harness_v2_engine 放进助手
    # 消息 metadata，前端渲染成原生控件。纯展示契约，不参与任何判定。
    ui_form: dict[str, Any] | None = None
    # A2UI（v3）：**块序列**，替代 ui_form 的单值表达。
    #
    # 为什么必须是列表：一条消息可能同时有「引言 + 结果卡 + 追问」（arch §2.4）。
    # ui_form 单值 + 上层 ``next(reversed(...))`` 的写法在「前半帧问表单、后半帧
    # 出结果」时会把表单整段丢掉，而用户看不到任何迹象。
    #
    # 与 ui_form 并存而不是替换：``ui_form`` 已被前端 SlotFormCard 消费，
    # 且既有 ``a2ui`` metadata 键被多处读取。新块走 ``ui_blocks`` 这条**新通道**，
    # 前端按 `chunk.module_key` 选择注册表渲染器（无 module_key 走内置渲染器）。
    ui_blocks: list[dict[str, Any]] = Field(default_factory=list)
    #: 场景渲染参数（按钮文案 / 列映射 / 价格说明），最终写进消息 metadata 的
    #: 顶层 `scene_params` 键。
    #:
    #: 为什么不塞进每个 block：`SceneUiBlock.to_dict()` 契约只透 5 个字段
    #: （见 `app/scene_modules/types.py`），而一条消息的多个块本来就同属一个
    #: 场景、共用同一份参数。放顶层还能让「非场景块」自然没有这个键。
    #:
    #: 消费方：`src/pages/chat/messageBlockSlots.ts::sceneParamsOf()`。
    #: 缺它时的表现是「后端配了参数、聊天里永远用代码默认值」，不报错不打日志。
    scene_params: dict[str, Any] = Field(default_factory=dict)
    #: 本轮实际执行的场景实例 id（非场景帧为空串），最终写进消息 metadata 的
    #: 顶层 `scene_id` 键。
    #:
    #: 为什么必须透出：场景表单（`form` 块）提交时发的是「人数：4；天数：5；
    #: 预算：3000」，一个触发关键词都没有。前端**只能**靠这条消息上的 scene_id
    #: 把它作为 `forced_scene_id` 带回去，否则后端的 `resolve_scene_hit()` 命中
    #: 不到任何场景，整轮落回普通对话 → 用户填完表去查了一遍知识库。
    #:
    #: 消费方：`src/pages/chat/messageBlockSlots.ts::sceneIdOf()` →
    #: `MessageBubble` 的 `onSubmitSlots` → `submitSlotForm(..., forcedSceneId)`。
    scene_id: str = ""
    #: 场景帧的执行结果语义（ok / no_match / error）。聊天层用它决定
    #: 「要不要把这轮当成失败来回退」，空串表示不是场景帧。
    scene_status: str = ""
    loop_checkpoint: dict[str, Any] = Field(default_factory=dict, exclude=True)


class TaskRequestCompiler:
    """Compiles one persisted frame and the current SOP node into one task."""

    def compile(
        self,
        frame: PlannedTaskFrame,
        session: ChatSession,
        skill: Skill | None,
        manifest: CapabilityManifest,
        memory_context: list[dict[str, object]] | None = None,
        prior_task_results: list[dict[str, Any]] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        published_deliverables: list[dict[str, Any]] | None = None,
        source_user_message: str | None = None,
        out_of_scope_task_intents: list[str] | None = None,
    ) -> TaskRequirement:
        current_node = _current_node(skill, frame.target_step_id or session.active_step_id)
        expected_fields = _text_list((current_node or {}).get("expected_user_info"))
        known_slots = (
            {
                str(key): value
                for key, value in dict(session.slots_json or {}).items()
                if value not in (None, "", [], {})
            }
            if frame.kind == "sop"
            else {}
        )
        required_slots = [
            field for field in expected_fields if not _slot_satisfied(known_slots.get(field))
        ]
        requirements = _unique(
            [
                str((current_node or {}).get("instruction") or "").strip(),
                ("补齐以下字段：" + "、".join(required_slots) if required_slots else ""),
                *frame.requirements,
            ]
        )
        goal = _goal(frame, skill, current_node, requirements)
        completion_criteria = _unique(
            [
                (
                    "收集并确认当前步骤要求的字段：" + "、".join(expected_fields)
                    if expected_fields
                    else ""
                ),
                *(_text_list((skill.content_json or {}).get("goal")) if skill is not None else []),
                "完整处理 TaskRequirement 中的全部子需求。",
            ]
        )
        required_capability_names, required_knowledge_base_ids = _required_step_capabilities(
            current_node,
            manifest,
        )
        if required_capability_names:
            completion_criteria = _unique(
                [
                    *completion_criteria,
                    "成功调用当前 SOP 节点标记为强制执行的能力："
                    + "、".join(required_capability_names),
                ]
            )
        if required_knowledge_base_ids:
            completion_criteria = _unique(
                [
                    *completion_criteria,
                    "检索当前 SOP 节点要求的知识库：" + "、".join(required_knowledge_base_ids),
                ]
            )
        return TaskRequirement(
            task_frame_id=str(frame.task_id or ""),
            kind=frame.kind,
            goal=goal,
            source_user_message=str(source_user_message or "").strip()[:4_000],
            out_of_scope_task_intents=_unique(
                [str(item or "") for item in out_of_scope_task_intents or []]
            ),
            requirements=requirements or [goal],
            sop_context=_sop_context(skill, current_node),
            required_slots=required_slots,
            known_slots=known_slots,
            completion_criteria=completion_criteria,
            required_capability_names=required_capability_names,
            required_knowledge_base_ids=required_knowledge_base_ids,
            allowed_transitions=_transitions(skill, current_node),
            memory_projection=_memory_projection(memory_context),
            prior_task_results=list(prior_task_results or []),
            attachments=list(attachments or []),
            published_deliverables=list(published_deliverables or []),
            capability_manifest=manifest,
        )


def current_step_capability_refs(skill: Skill | None, step_id: str | None) -> dict[str, list[str]]:
    node = _current_node(skill, step_id)
    refs = (node or {}).get("capability_refs")
    result = {
        "general_skill_ids": [],
        "tool_ids": [],
        "knowledge_base_ids": [],
    }
    if isinstance(refs, dict):
        for key in result:
            result[key] = _text_list(refs.get(key))

    # Backward compatibility while old SOP content is migrated.
    for action in _text_list((node or {}).get("allowed_actions")):
        if action.startswith("call_tool:"):
            tool_ref = action.partition(":")[2].strip()
            if tool_ref and tool_ref not in result["tool_ids"]:
                result["tool_ids"].append(tool_ref)
    knowledge_scope = (node or {}).get("knowledge_scope")
    if isinstance(knowledge_scope, dict):
        for kb_id in _text_list(knowledge_scope.get("knowledge_base_ids")):
            if kb_id not in result["knowledge_base_ids"]:
                result["knowledge_base_ids"].append(kb_id)
    return result


def _current_node(skill: Skill | None, step_id: str | None) -> dict[str, Any] | None:
    if skill is None:
        return None
    content = skill.content_json or {}
    resolved_step_id = str(step_id or content.get("start_node_id") or "").strip()
    for node in content.get("nodes") or content.get("steps") or []:
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("node_id") or node.get("step_id") or "").strip()
        if node_id and node_id == resolved_step_id:
            return node
    return None


def _required_step_capabilities(
    current_node: dict[str, Any] | None,
    manifest: CapabilityManifest,
) -> tuple[list[str], list[str]]:
    if not current_node:
        return [], []
    refs = current_node.get("capability_refs")
    if not isinstance(refs, dict):
        return [], []
    required_tool_refs = set(_text_list(refs.get("required_tool_ids")))
    required_skill_refs = set(_text_list(refs.get("required_general_skill_ids")))
    required_knowledge_base_ids = _text_list(refs.get("required_knowledge_base_ids"))
    required: list[str] = []
    for descriptor in manifest.available:
        if not descriptor.available:
            continue
        matches_tool = descriptor.kind == "tool" and (
            descriptor.capability_id in required_tool_refs or descriptor.name in required_tool_refs
        )
        matches_skill = descriptor.kind == "general_skill" and (
            descriptor.capability_id in required_skill_refs
            or descriptor.name in required_skill_refs
        )
        if matches_tool or matches_skill:
            required.append(descriptor.name)
    if required_knowledge_base_ids:
        required.append("knowledge_search")
    return _unique(required), required_knowledge_base_ids


def _transitions(skill: Skill | None, current_node: dict[str, Any] | None) -> list[dict[str, Any]]:
    if skill is None or current_node is None:
        return []
    node_id = str(current_node.get("node_id") or current_node.get("step_id") or "").strip()
    # 目标节点名：让 Laya 出边决策的 criteria 可读（「进入『二级审批』」
    # 而不是裸露的 node_id）。纯增量字段，不参与任何现有判定。
    content = skill.content_json or {}
    node_names = {
        str(node.get("node_id") or node.get("step_id") or "").strip(): str(node.get("name") or "").strip()
        for node in (content.get("nodes") or [])
        if isinstance(node, dict)
    }
    transitions: list[dict[str, Any]] = []
    for edge in content.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        if str(edge.get("source_node_id") or "").strip() != node_id:
            continue
        item = {
            key: edge.get(key)
            for key in ("next_node_id", "condition", "label", "priority")
            if edge.get(key) not in (None, "")
        }
        next_node_id = str(edge.get("next_node_id") or "").strip()
        next_node_name = node_names.get(next_node_id) or ""
        if next_node_name:
            item["next_node_name"] = next_node_name
        transitions.append(item)
    return transitions


def _goal(
    frame: PlannedTaskFrame,
    skill: Skill | None,
    current_node: dict[str, Any] | None,
    requirements: list[str],
) -> str:
    node_name = str((current_node or {}).get("name") or "").strip()
    skill_name = str(getattr(skill, "name", "") or "").strip()
    if frame.kind == "sop" and (node_name or skill_name):
        return f"完成 {skill_name or 'SOP'} 的{node_name or '当前步骤'}。"
    if requirements:
        return requirements[0]
    return str(frame.user_intent or "完成用户本轮请求。").strip()


def _sop_context(skill: Skill | None, current_node: dict[str, Any] | None) -> dict[str, Any]:
    if skill is None:
        return {}
    content = skill.content_json or {}
    # 全图声明的槽位字段并集（保持图内出现顺序）：确定性执行器用它隔离
    # 会话历史遗留的脏槽位（不在白名单内的槽位不作路由证据/不进回复摘要）
    slot_fields: list[str] = []
    for node in content.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        for item in node.get("expected_user_info") or []:
            field = str(item).strip()
            if field and field not in slot_fields:
                slot_fields.append(field)
    # 字段的显示名（拼用户可见回复用）。只带**技能自己声明过**的条目：内置
    # 词典在 slot_display 里兜底，无需抄进来。这样 sop_context 不会因为标签
    # 而膨胀（它每轮都会随 TaskRequirement 发给模型）。
    declared = content.get("slot_labels")
    slot_labels: dict[str, str] = {}
    if isinstance(declared, dict):
        for field in slot_fields:
            text = str(declared.get(field) or "").strip()
            if text:
                slot_labels[field] = text
    return {
        "skill_id": skill.skill_id,
        "skill_name": skill.name,
        "step": current_node or {},
        "slot_fields": slot_fields,
        "slot_labels": slot_labels,
    }


def _memory_projection(
    memory_context: list[dict[str, object]] | None,
) -> list[dict[str, str]]:
    projected: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in memory_context or []:
        if not isinstance(item, dict):
            continue
        content = " ".join(str(item.get("content") or "").split()).strip()
        if not content or content in seen:
            continue
        seen.add(content)
        projected.append(
            {
                "kind": str(item.get("kind") or "memory"),
                "content": content[:1_000],
            }
        )
    return projected


def _text_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return _unique([str(item or "").strip() for item in value])


def _unique(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        text = " ".join(str(value or "").split()).strip()
        if text and text not in result:
            result.append(text)
    return result


def _slot_satisfied(value: object) -> bool:
    return value not in (None, "", [], {})
