from __future__ import annotations

import re
from typing import Any, Callable, Literal

from pydantic import BaseModel

from app.config import get_settings
from app.core.capability.discovery import model_descriptor
from app.core.base.request_compiler import (
    CapabilityDescriptor,
    CapabilityManifest,
    TaskRequirement,
)
from app.db.models import AgentResourceBinding, ChatSession, Skill, new_id
from app.session.session_schema import PlannedTaskFrame, TurnPlan


SlashCommandKind = Literal["sop", "skill", "tool"]
_COMMAND_ALIASES: dict[str, SlashCommandKind] = {
    "sop": "sop",
    "流程": "sop",
    "skill": "skill",
    "技能": "skill",
    "tool": "tool",
    "工具": "tool",
}
_COMMAND_PATTERN = re.compile(
    r"^/(?P<kind>sop|skill|tool|流程|技能|工具)(?:\s+|:)(?P<target>\S+)(?:\s+(?P<prompt>[\s\S]*))?$",
    re.IGNORECASE,
)
_INCOMPLETE_COMMAND_PATTERN = re.compile(
    r"^/(?:sop|skill|tool|流程|技能|工具)(?:\s*|:?)$",
    re.IGNORECASE,
)


class SlashCommandSelection(BaseModel):
    kind: SlashCommandKind
    target: str
    prompt: str = ""
    raw: str


class SlashCommandRead(BaseModel):
    kind: SlashCommandKind
    target: str
    label: str
    description: str = ""
    command: str


class SlashCommandError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def parse_slash_command(message: str) -> SlashCommandSelection | None:
    text = str(message or "").strip()
    match = _COMMAND_PATTERN.fullmatch(text)
    if match is None:
        if _INCOMPLETE_COMMAND_PATTERN.fullmatch(text):
            raise SlashCommandError(
                "SLASH_COMMAND_TARGET_REQUIRED",
                "斜杠指令缺少目标，请从候选列表选择一个 SOP、技能或工具。",
            )
        return None
    raw_kind = match.group("kind").lower()
    kind = _COMMAND_ALIASES[raw_kind]
    target = match.group("target").strip()
    prompt = str(match.group("prompt") or "").strip()
    return SlashCommandSelection(
        kind=kind,
        target=target,
        prompt=prompt,
        raw=text,
    )


def slash_command_message(
    selection: SlashCommandSelection,
    *,
    label: str | None = None,
) -> str:
    if selection.prompt:
        return selection.prompt
    display = str(label or selection.target).strip()
    if selection.kind == "sop":
        return f"开始并执行 SOP：{display}"
    if selection.kind == "skill":
        return f"使用技能 {display} 完成当前任务"
    return f"调用工具 {display} 完成当前任务"


def resolve_sop(
    selection: SlashCommandSelection,
    skills: list[Skill],
) -> Skill:
    if selection.kind != "sop":
        raise SlashCommandError("SLASH_COMMAND_KIND_INVALID", "当前指令不是 SOP 指令。")
    target = _normalized(selection.target)
    exact = [
        skill
        for skill in skills
        if target in {_normalized(skill.skill_id), _normalized(skill.name)}
    ]
    if len(exact) != 1:
        raise SlashCommandError(
            "SLASH_COMMAND_NOT_AVAILABLE",
            "指定的 SOP 不存在、未发布或未绑定到当前员工。",
        )
    return exact[0]


def resolve_capability(
    selection: SlashCommandSelection,
    manifest: CapabilityManifest,
) -> CapabilityDescriptor:
    expected_kind = "general_skill" if selection.kind == "skill" else "tool"
    target = _normalized(selection.target)
    matches: list[CapabilityDescriptor] = []
    for descriptor in manifest.available:
        if not descriptor.available or descriptor.kind != expected_kind:
            continue
        aliases = {
            _normalized(descriptor.capability_id),
            _normalized(descriptor.name),
        }
        if descriptor.kind == "general_skill":
            aliases.add(_normalized(descriptor.metadata.get("slug")))
            aliases.add(_normalized(descriptor.name.removeprefix("general_skill.")))
        if descriptor.kind == "tool":
            aliases.add(_normalized(descriptor.metadata.get("source_tool_name")))
        if target in aliases:
            matches.append(descriptor)
    if len(matches) != 1:
        noun = "技能" if selection.kind == "skill" else "工具"
        raise SlashCommandError(
            "SLASH_COMMAND_NOT_AVAILABLE",
            f"指定的{noun}不存在、未启用、未绑定，或属于只能由 SOP 明确授权的能力。",
        )
    return matches[0]


def build_slash_turn_plan(
    selection: SlashCommandSelection,
    message: str,
    session: ChatSession,
    skills: list[Skill],
    task_frame_state: list[dict[str, object]] | None = None,
) -> TurnPlan:
    if selection.kind == "sop":
        skill = resolve_sop(selection, skills)
        known = _known_sop_frame(skill.skill_id, task_frame_state)
        active = session.active_skill_id == skill.skill_id
        decision = "continue_active" if active else ("switch_to_pending" if known else "start_new_task")
        task_id = str(known.get("task_id") or "") if known else new_id("task")
        step_id = (
            session.active_step_id
            if active and session.active_step_id
            else str((known or {}).get("step_id") or "").strip() or _first_node_id(skill)
        )
        return TurnPlan(
            decision=decision,
            selected_task_id=task_id if decision == "switch_to_pending" else None,
            confidence=1.0,
            user_intent=message,
            reason="用户通过斜杠指令明确选择了 SOP。",
            task_frames=[
                PlannedTaskFrame(
                    task_id=task_id,
                    kind="sop",
                    decision=decision,
                    target_skill_id=skill.skill_id,
                    target_step_id=step_id,
                    user_intent=message,
                    requirements=[message],
                    source_message=message,
                )
            ],
        )
    return TurnPlan(
        decision="answer_only",
        confidence=1.0,
        user_intent=message,
        reason=f"用户通过斜杠指令明确选择了{('技能' if selection.kind == 'skill' else '工具')}。",
        task_frames=[
            PlannedTaskFrame(
                task_id=new_id("task"),
                kind="conversation",
                decision="answer_only",
                user_intent=message,
                requirements=[message],
                source_message=message,
            )
        ],
    )


DISCOVERY_CAPABILITY_NAMES = frozenset({"capability_search", "capability_describe"})

# 单技能场景的脚本执行约束：技能正文常给 shell 示例，模型照抄会用 heredoc /
# 重定向写文件，触发安全策略后再换词重试，错误率被放大。首轮就写在
# requirements 里（每轮 payload 必带），比改全局 system prompt 少一次缓存失效。
SKILL_SCRIPT_EXECUTION_GUIDANCE = (
    "当前员工的技能清单已完整加载，capability_search/capability_describe 不可用，"
    "不要调用，技能说明也不需要重复 read。执行脚本时：写文件用 write_file/edit_file；"
    "运行脚本用 exec_command 或 run_skill_script，按脚本实际依赖选择；"
    "某个工具连续失败就换另一个，不要反复调整同一工具的参数重试。"
    "禁止 heredoc(<<)、重定向写文件、命令替换 $(...)/反引号和后台进程；"
    "命令被安全策略拒绝后不要换词重试同类写法。"
)

# 技能正文里出现这些词，说明它要求「现查法规/联网核验」。单技能画像下若员工
# 没有对应能力，模型会按技能说明反复空搜 knowledge/web_search，必须首轮就明说。
_RETRIEVAL_DIRECTIVE_RE = re.compile(
    r"联网检索|联网核查|现查|实时检索|网页抓取|知识库|知识检索|检索渠道|web[_ ]?search|knowledge[_ ]?search",
    re.IGNORECASE,
)


def retrieval_capability_gap(
    skill_markdown: str,
    manifest: CapabilityManifest,
    *,
    web_search_enabled: bool = False,
) -> str | None:
    """技能要求检索、但该员工当前拿不到检索能力时返回给模型的明确提示。

    ``None`` 表示无需提示：技能不要求检索，或员工确实绑了知识库/联网能力。

    必须区分两种「没有联网」：**本轮开关没开**（用户点一下就能解决）与
    **部署层禁用/员工未配置**（用户无论如何都解决不了）。旧文案一律写成
    「未配置联网能力」，把前者也说成后者——用户会以为员工压根没有联网能力，
    而实际上开关就在输入框上。两种情况的应对动作完全不同，不能混为一谈。
    """

    if not _RETRIEVAL_DIRECTIVE_RE.search(skill_markdown or ""):
        return None
    has_retrieval = web_search_enabled or any(
        item.kind in {"knowledge", "tool"}
        and getattr(item, "available", True)
        for item in manifest.available
    )
    if has_retrieval:
        return None
    if _web_search_switchable():
        # 能力其实存在，只是本轮没打开。提示里必须写明「如何开启」，
        # 否则模型会照旧输出「未配置联网能力」，用户找不到出路。
        return (
            "【能力边界提示】该技能要求联网或知识库检索，但本轮对话未开启「互联网检索」"
            "（输入框工具栏上的开关，当前为关闭状态），也未被授予知识库。"
            "请勿调用 capability_search、knowledge_search 或 web_search，"
            "也不要反复换词寻找检索工具。请只依据技能包内 references 示例与自身知识"
            "完成核查，并在法条/数字处明确标注「需人工复核」，禁止编造条款号或原文摘录。"
            "回答结尾必须用一句话提示用户：如需逐字核验法规原文，"
            "请打开输入框的「互联网检索」开关后重新提问。"
        )
    return (
        "【能力边界提示】该技能说明要求联网或知识库检索，但当前部署已禁用互联网检索，"
        "该数字员工也未配置知识库；请勿调用 capability_search、knowledge_search "
        "或 web_search，也不要反复换词寻找检索工具。"
        "请只依据技能包内 references 示例与自身知识完成核查，"
        "并在法条/数字处明确标注「需人工复核」，禁止编造条款号或原文摘录。"
    )


def _web_search_switchable() -> bool:
    """互联网检索是否「用户可自行开启」（部署总闸未被关掉）。

    与 ``capability.manifest._web_search_enabled`` 同源判定，避免两处口径漂移：
    总闸关闭时向用户提示「去点开关」是误导，因为那个开关怎么点都不会生效。
    """

    try:
        return bool(get_settings().web_search_default_enabled)
    except Exception:  # noqa: BLE001 - 配置读取失败按「不可开启」保守处理
        return False


def single_general_skill_profile(manifest: CapabilityManifest) -> CapabilityDescriptor | None:
    """清单里恰好一个「随身」通用技能、且没有任何工具/知识库时返回该技能。

    这是「无需能力发现」的画像：既然只有一个已强制注入的技能，模型再调
    ``capability_search`` / ``capability_describe`` 只会空搜。调用方据此把
    这两个发现类能力从模型可见清单里裁掉，节省白跑的决策轮。
    """
    available = [
        item for item in manifest.available if getattr(item, "available", True)
    ]
    skills = [
        item
        for item in available
        if item.kind == "general_skill"
        and getattr(item, "capability_scope", "general") == "general"
    ]
    other_business = [
        item for item in available if item.kind in {"tool", "knowledge"}
    ]
    if len(skills) != 1 or other_business:
        return None
    return skills[0]


def drop_discovery_capabilities(manifest: CapabilityManifest) -> bool:
    """从模型可见清单移除能力发现工具；返回是否实际改动。

    只裁剪投影给模型的 manifest，不碰 Harness 的完整授权快照——后者仍保留
    发现工具用于其它场景的授权校验，此处仅让当前 TaskFrame 的模型无从空搜。
    """
    before = len(manifest.available) + len(manifest.catalog)
    manifest.available = [
        item
        for item in manifest.available
        if item.name not in DISCOVERY_CAPABILITY_NAMES
    ]
    manifest.catalog = [
        item
        for item in manifest.catalog
        if item.name not in DISCOVERY_CAPABILITY_NAMES
    ]
    manifest.catalog_total = len(manifest.catalog)
    return len(manifest.available) + len(manifest.catalog) != before


def auto_skill_selection(
    db: Any,
    session: ChatSession,
    message: str,
    manifest: CapabilityManifest,
    available_skills: list[Skill],
    task_frame_state: list[dict[str, Any]] | None,
    interaction_mode: str,
    *,
    on_trace: Callable[[str, dict[str, Any]], None] | None = None,
) -> SlashCommandSelection | None:
    """「这个数字员工只绑了一个技能」时，把本轮当成用户显式 ``/skill`` 处理。

    为什么值得做：只绑一个通用技能（无 SOP、无知识库、无工具、无场景）时，
    LLM 在规划阶段没有任何路由决策空间，Harness 里也没有第二个业务能力可
    选。但现状仍要先花一次 planner LLM，再花一次 task_action 决策去
    ``capability_describe``，然后模型往往还会连搜几轮根本不存在的知识库/
    联网工具——生产 session 里实测 16 步撞上动作上限，回复只有一句
    「已达到本轮自动执行上限」。

    命中后返回一个虚拟的 ``/skill <slug>`` selection，下游完全复用显式斜杠
    的能力强制注入路径（``force_capability_for_requirement``），不新增
    execution_mode，也不需要持久化任何新字段。FAQ 优先级由调用方保证：
    本函数只在 FAQ 短路未命中之后才评估。

    守卫逐条都不能少（任何一条不满足即返回 None，回落原链路）：
    - normal 模式、无活跃 SOP / 待处理任务 / 待补槽 / 进行中帧；
    - 消息非空、非 ``/`` 开头（显式命令已有自己的路径）、非转人工、非寒暄；
    - manifest 里恰好一个可用通用技能，且没有可用工具 / 知识库能力；
    - 没有激活的场景实例（场景直通已在更前面评估，未命中也说明本轮有其他
      业务语义，不抢）。
    """

    from app.core.knowledge_flow.prefetch import is_smalltalk
    from app.core.plan.planner_fastpath import is_handoff_intent

    if interaction_mode != "normal":
        return None
    if (
        str(session.active_skill_id or "").strip()
        or str(session.active_step_id or "").strip()
        or session.pending_tasks_json
        or session.awaiting_input_json
        or available_skills
    ):
        return None
    blocking_frames = [
        frame
        for frame in (task_frame_state or [])
        if not (
            str(frame.get("kind") or "") == "conversation"
            and str(frame.get("status") or "") == "handoff"
        )
    ]
    if blocking_frames:
        return None
    text = " ".join(str(message or "").split()).strip()
    if not text or text.startswith("/") or is_smalltalk(text) or is_handoff_intent(text):
        return None

    # sop_specific 技能是给某个流程节点显式授权的，不属于「员工随身技能」。
    target = single_general_skill_profile(manifest)
    if target is None:
        return None
    slug = str((target.metadata or {}).get("slug") or "").strip()
    if not slug:
        slug = str(target.name or "").removeprefix("general_skill.").strip()
    if not slug:
        return None

    # 场景绑定不进 manifest；有场景就说明「只绑了一个技能」这个前提不成立。
    from sqlmodel import select

    try:
        scene_rows = db.exec(
            select(AgentResourceBinding.id).where(
                AgentResourceBinding.tenant_id == session.tenant_id,
                AgentResourceBinding.agent_id == (session.agent_id or ""),
                AgentResourceBinding.resource_type == "scene",
                AgentResourceBinding.status == "active",
            )
        ).all()
    except Exception:  # noqa: BLE001 - 查询失败按「有场景」保守回落
        return None
    if scene_rows:
        return None

    if on_trace is not None:
        on_trace(
            f"仅绑定一个技能，自动调用：{slug}",
            {
                "auto_skill": slug,
                "auto_triggered": True,
                "query": text,
            },
        )
    return SlashCommandSelection(
        kind="skill",
        target=slug,
        prompt=text,
        raw=f"/skill {slug}",
    )


def force_capability_for_requirement(
    requirement: TaskRequirement,
    projected_manifest: CapabilityManifest,
    descriptor: CapabilityDescriptor,
) -> None:
    projected = model_descriptor(descriptor)
    target_manifests = [projected_manifest]
    if requirement.capability_manifest is not projected_manifest:
        target_manifests.append(requirement.capability_manifest)
    for target_manifest in target_manifests:
        target_manifest.available = [
            item for item in target_manifest.available if item.name != projected.name
        ]
        target_manifest.available.append(projected)
        target_manifest.catalog = [
            item for item in target_manifest.catalog if item.name != projected.name
        ]
    if projected.name not in requirement.required_capability_names:
        requirement.required_capability_names.append(projected.name)
    requirement.completion_criteria = _unique(
        [
            *requirement.completion_criteria,
            f"成功调用用户通过斜杠指定的能力：{projected.name}",
        ]
    )


def slash_command_catalog(
    skills: list[Skill],
    manifest: CapabilityManifest,
) -> list[SlashCommandRead]:
    rows = [
        SlashCommandRead(
            kind="sop",
            target=skill.skill_id,
            label=skill.name,
            description=skill.description or "",
            command=f"/sop {skill.skill_id}",
        )
        for skill in skills
    ]
    for descriptor in manifest.available:
        if not descriptor.available or descriptor.kind not in {"general_skill", "tool"}:
            continue
        if descriptor.kind == "general_skill":
            target = str(descriptor.metadata.get("slug") or descriptor.capability_id).strip()
            kind: SlashCommandKind = "skill"
        else:
            target = str(
                descriptor.metadata.get("source_tool_name") or descriptor.capability_id
            ).strip()
            kind = "tool"
        rows.append(
            SlashCommandRead(
                kind=kind,
                target=target,
                label=(
                    str(descriptor.metadata.get("display_name") or "").strip()
                    or descriptor.name.removeprefix("general_skill.")
                ),
                description=descriptor.description,
                command=f"/{kind} {target}",
            )
        )
    order = {"sop": 0, "skill": 1, "tool": 2}
    return sorted(rows, key=lambda item: (order[item.kind], item.label.lower(), item.target.lower()))


def _known_sop_frame(
    skill_id: str,
    task_frame_state: list[dict[str, object]] | None,
) -> dict[str, object] | None:
    candidates: list[dict[str, object]] = []
    for item in task_frame_state or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("skill_id") or "").strip() != skill_id:
            continue
        if str(item.get("status") or "").strip() in {"completed", "cancelled", "failed"}:
            continue
        candidates.append(item)
    return next(
        (item for item in candidates if item.get("active") is True),
        candidates[0] if candidates else None,
    )


def _first_node_id(skill: Skill) -> str | None:
    content = skill.content_json or {}
    start = str(content.get("start_node_id") or "").strip()
    if start:
        return start
    for node in content.get("nodes") or content.get("steps") or []:
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("node_id") or node.get("step_id") or "").strip()
        if node_id:
            return node_id
    return None


def _normalized(value: object) -> str:
    return " ".join(str(value or "").split()).strip().casefold()


def _unique(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        text = " ".join(str(value or "").split()).strip()
        if text and text not in result:
            result.append(text)
    return result


__all__ = [
    "SlashCommandError",
    "SlashCommandRead",
    "SlashCommandSelection",
    "build_slash_turn_plan",
    "force_capability_for_requirement",
    "parse_slash_command",
    "resolve_capability",
    "resolve_sop",
    "slash_command_catalog",
    "slash_command_message",
]
