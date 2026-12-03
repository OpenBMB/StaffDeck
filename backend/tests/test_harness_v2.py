from __future__ import annotations

import hashlib
import json
import sys
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.agents.branching import ensure_open_gallery_binding
from app.core.engine import step_loop as harness_agent_module
from app.core.engine import turn as harness_v2_engine_module
from app.core.plan import planner as turn_planner_module
from app.core.engine.facade import AgentLoop
from app.core.capability.manifest import (
    CapabilityManifestBuilder,
    _available_invocation_name,
    general_skill_snapshot_digest,
    tool_snapshot_digest,
)
from app.core.engine.step_loop import HarnessTaskAgent, _transcript_for_model
from app.core.engine.step_defs import MAX_SUCCESSFUL_WEB_SEARCHES_PER_TASK
from app.core.engine.step_support import WEB_SEARCH_DELIVER_NOW_GUIDANCE
from app.core.engine.attachments import (
    ValidatedTaskImagePayload,
    materialize_task_attachments,
    validated_task_image_payloads,
)
from app.core.engine.invoke import (
    HarnessCapabilityInvoker,
    _failure_was_not_sent,
)
from app.core.engine.session import harness_task_workspace_path
from app.core.engine.turn import (
    HarnessV2Engine,
    _combine_results,
    _enforce_required_slots,
    _globalize_citations,
    _is_recoverable_action_protocol_failure,
    _prior_result,
    _response_task_payload,
    _sibling_task_intents,
    _single_task_reply,
    _turn_planner_message,
    _turn_skill_projection,
    _with_recoverable_first_session,
)
from app.core.engine.frames import (
    MAX_TASK_FRAMES_PER_TURN,
    TaskFrameClaimConflict,
    TaskFrameStore,
    planned_frame_from_record,
)
from app.config import get_settings
from app.llm import LLMError
from app.core.base.request_compiler import (
    CapabilityDescriptor,
    CapabilityManifest,
    TaskExecutionResult,
    TaskRequestCompiler,
    TaskRequirement,
)
from app.core.plan.planner import TurnPlanner
from app.db.models import (
    AgentEvent,
    AgentProfile,
    ChatSession,
    GeneralSkill,
    HarnessAgentLoopRecord,
    HarnessInvocationRecord,
    HarnessRunRecord,
    HarnessTaskFrameRecord,
    HarnessTurnRecord,
    KnowledgeChunk,
    KnowledgeConcept,
    Message,
    ModelConfig,
    ScheduledTask,
    ScheduledTaskRun,
    Skill,
    Tenant,
    Tool,
    utc_now,
)
from app.general_skills.schema import GeneralSkillRunResponse
from app.harness.errors import HarnessExecutionError
from app.knowledge.schema import KnowledgeSearchResponse
from app.knowledge.search_payload import (
    KNOWLEDGE_PAYLOAD_MAX_CHARS,
    serialized_chars,
)
from app.observability.event_log import EventLog
from app.scheduled_tasks.service import (
    _finish_task_schedule,
    _prepare_scheduled_task_run,
    _scheduled_harness_outcome,
    _skip_misfired_run,
    due_scheduled_tasks,
)
from app.session.session_schema import (
    ChatAttachmentRead,
    ChatTurnRequest,
    ChatTurnResponse,
    PlannedTaskFrame,
    SessionPublic,
    TurnPlan,
)
from app.session.attachment_store import stage_chat_attachment
from app.skills.skill_schema import SkillCapabilityRefs
from app.tools.tool_schema import ToolResult


def test_first_harness_turn_derives_a_recoverable_session_id() -> None:
    request = ChatTurnRequest(
        tenant_id="tenant-demo",
        user_id="user-1",
        client_turn_id="client-turn-1",
        message="hello",
    )

    first = _with_recoverable_first_session(request)
    retry = _with_recoverable_first_session(request.model_copy())
    other_user = _with_recoverable_first_session(request.model_copy(update={"user_id": "user-2"}))

    assert first.session_id
    assert first.session_id == retry.session_id
    assert first.session_id != other_user.session_id
    assert "client-turn-1" not in first.session_id
    assert request.session_id is None






def test_agent_loop_has_no_legacy_runtime_switch(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_run(self, request):  # noqa: ANN001
        calls.append((request.channel, request.interaction_mode))
        return request.message

    monkeypatch.setattr(HarnessV2Engine, "run", fake_run)
    monkeypatch.setattr(HarnessV2Engine, "close", lambda self: None)
    engine = _test_engine()
    with Session(engine) as db:
        loop = AgentLoop(db)

        assert not hasattr(loop, "_uses_harness_v2")
        assert (
            loop.handle_turn(
                ChatTurnRequest(
                    tenant_id="tenant-demo",
                    message="普通对话",
                    channel="web",
                    interaction_mode="normal",
                )
            )
            == "普通对话"
        )
        assert (
            loop.handle_turn(
                ChatTurnRequest(
                    tenant_id="tenant-demo",
                    message="执行自动任务",
                    channel="scheduled_task",
                    interaction_mode="scheduled_task",
                )
            )
            == "执行自动任务"
        )

    assert calls == [("web", "normal"), ("scheduled_task", "scheduled_task")]


def test_first_harness_turn_recovers_from_a_concurrent_session_insert(
    tmp_path,
) -> None:
    database = create_engine(
        f"sqlite:///{tmp_path / 'harness-race.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(database)
    request = _with_recoverable_first_session(
        ChatTurnRequest(
            tenant_id="tenant-demo",
            user_id="user-1",
            agent_id="agent-1",
            client_turn_id="client-turn-race",
            message="hello",
        )
    )

    def concurrent_insert(_: ChatTurnRequest) -> ChatSession:
        with Session(database) as other_db:
            other_db.add(
                ChatSession(
                    id=str(request.session_id),
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                    agent_id=request.agent_id,
                )
            )
            other_db.commit()
        raise IntegrityError(
            "INSERT INTO chat_sessions",
            {},
            RuntimeError("duplicate primary key"),
        )

    with Session(database) as db:
        harness_engine = object.__new__(HarnessV2Engine)
        harness_engine.db = db
        harness_engine.owner = SimpleNamespace(
            db=db,
            _get_or_create_session=concurrent_insert,
        )

        session = harness_engine._get_or_create_session(request)

        assert session.id == request.session_id
        assert session.tenant_id == request.tenant_id
        assert session.user_id == request.user_id


def test_harness_stream_retry_bootstraps_the_same_first_session(
    monkeypatch,
) -> None:
    engine = _test_engine()
    request = ChatTurnRequest(
        tenant_id="tenant-demo",
        user_id="user-1",
        agent_id="agent-1",
        client_turn_id="client-turn-stream",
        message="hello",
    )
    expected_session_id = _with_recoverable_first_session(request).session_id
    seen_session_ids: list[str] = []

    with Session(engine) as db:
        loop = AgentLoop(db)

        def fake_handle_turn(scoped: ChatTurnRequest) -> ChatTurnResponse:
            seen_session_ids.append(str(scoped.session_id))
            session = db.get(ChatSession, scoped.session_id)
            assert session is not None
            return ChatTurnResponse(
                reply="done",
                session_id=session.id,
                session_state=SessionPublic(
                    session_id=session.id,
                    tenant_id=session.tenant_id,
                    user_id=session.user_id,
                    agent_id=session.agent_id,
                ),
            )

        monkeypatch.setattr(loop, "handle_turn", fake_handle_turn)
        first_events = list(loop._handle_turn_stream_v2(request))
        retry_events = list(loop._handle_turn_stream_v2(request.model_copy()))
        sessions = db.exec(
            select(ChatSession).where(ChatSession.tenant_id == request.tenant_id)
        ).all()

    assert seen_session_ids == [expected_session_id, expected_session_id]
    assert [event for event in first_events if event["event"] == "session_created"]
    assert not [event for event in retry_events if event["event"] == "session_created"]
    assert [session.id for session in sessions] == [expected_session_id]


def test_turn_planner_falls_back_to_an_isolated_conversation_frame() -> None:
    session = _chat_session()
    plan = TurnPlan(
        decision="answer_only",
        user_intent="解释退款规则",
        task_frames=[],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "请解释退款规则",
        session,
        available_skills=[],
    )

    assert normalized.decision == "answer_only"
    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "conversation"
    assert frame.decision == "answer_only"
    assert frame.task_id
    assert frame.requirements == ["解释退款规则"]
    assert frame.source_message == "请解释退款规则"
    assert frame.target_skill_id is None
    assert frame.target_step_id is None
    assert frame.execution_mode == "standard"


def test_turn_planner_preserves_handoff_decision_without_active_skill() -> None:
    """纯对话员工（无活跃 SOP）的「转人工」不能在空帧兜底里丢决策。

    线上故障：LLM 输出顶层 decision=handoff_human + 空 task_frames，
    无活跃 SOP 时兜底分支写死 answer_only，帧上决策丢失 → 下游
    conversation handoff 分支不触发 → HumanHandoffRequest 不创建，
    owner 的待回答收件箱收不到任何东西，而 bot 回复却是「已转接人工」。
    """
    session = _chat_session()
    plan = TurnPlan(
        decision="handoff_human",
        user_intent="用户要求转接人工客服",
        reason="用户明确表达转人工诉求，无需本地任务执行，交由人工处理",
        task_frames=[],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "转人工",
        session,
        available_skills=[],
    )

    assert normalized.decision == "handoff_human"
    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "conversation"
    assert frame.decision == "handoff_human"
    assert frame.target_skill_id is None


def test_turn_planner_normalizes_execution_mode_defaults() -> None:
    session = _chat_session()
    # 模型可能输出非法 execution_mode：TurnPlan.model_validate 会拒绝并触发
    # schema repair；这里用未类型化 dict 绕过构造校验，验证 _normalize 兜底。
    plan = TurnPlan.model_validate({
        "decision": "answer_only",
        "user_intent": "你好",
        "task_frames": [
            {
                "task_id": "greet",
                "kind": "conversation",
                "decision": "answer_only",
                "user_intent": "用户打招呼",
                "execution_mode": "direct_reply",
            },
            {
                "task_id": "intro",
                "kind": "conversation",
                "decision": "answer_only",
                "user_intent": "询问能力介绍",
                "execution_mode": "capability_intro",
            },
            {
                "task_id": "policy",
                "kind": "conversation",
                "decision": "answer_only",
                "user_intent": "查询请假政策",
                "execution_mode": "standard",
            },
        ],
    })

    normalized = TurnPlanner()._normalize(plan, "你好", session, available_skills=[])

    assert len(normalized.task_frames) == 3
    # 新帧 task_id 由服务端重新生成，按顺序对应 greet/intro/policy。
    modes = [frame.execution_mode for frame in normalized.task_frames]
    assert modes == ["direct_reply", "capability_intro", "standard"]


def test_turn_plan_model_validate_rejects_unknown_execution_mode() -> None:
    with pytest.raises(ValidationError):
        TurnPlan.model_validate({
            "decision": "answer_only",
            "task_frames": [
                {
                    "task_id": "x",
                    "kind": "conversation",
                    "decision": "answer_only",
                    "execution_mode": "unknown_mode",
                },
            ],
        })


def test_turn_planner_forces_sop_frames_to_standard_execution() -> None:
    plan = TurnPlan(
        decision="start_new_task",
        user_intent="处理退款",
        task_frames=[
            PlannedTaskFrame(
                task_id="refund",
                kind="sop",
                decision="start_new_task",
                target_skill_id="refund",
                execution_mode="direct_reply",
            ),
        ],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "我要走退款流程",
        _chat_session(),
        available_skills=[_refund_skill()],
    )

    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "sop"
    assert frame.execution_mode == "standard"


def test_turn_planner_keeps_capability_intro_mode_on_conversation_frame() -> None:
    plan = TurnPlan(
        decision="answer_only",
        user_intent="询问数字员工能做什么",
        task_frames=[
            PlannedTaskFrame(
                task_id="intro",
                kind="conversation",
                decision="answer_only",
                user_intent="询问能力介绍",
                execution_mode="capability_intro",
            ),
        ],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "你能做什么",
        _chat_session(),
        available_skills=[],
    )

    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "conversation"
    assert frame.execution_mode == "capability_intro"


def test_turn_planner_forces_handoff_frame_to_standard_execution() -> None:
    plan = TurnPlan.model_validate({
        "decision": "handoff_human",
        "user_intent": "用户要求转人工",
        "task_frames": [
            {
                "task_id": "handoff",
                "kind": "conversation",
                "decision": "handoff_human",
                "user_intent": "转人工",
                "execution_mode": "capability_intro",
            },
        ],
    })

    normalized = TurnPlanner()._normalize(
        plan,
        "我要转人工",
        _chat_session(),
        available_skills=[],
    )

    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.execution_mode == "standard"




def test_turn_planner_does_not_merge_normal_conversation_frames() -> None:
    plan = TurnPlan(
        decision="answer_only",
        user_intent="完成两个独立查询",
        task_frames=[
            PlannedTaskFrame(
                kind="conversation",
                decision="answer_only",
                requirements=["查询甲"],
            ),
            PlannedTaskFrame(
                kind="conversation",
                decision="answer_only",
                requirements=["查询乙"],
            ),
        ],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "完成两个独立查询",
        _chat_session(),
        available_skills=[],
    )

    assert [frame.requirements for frame in normalized.task_frames] == [
        ["查询甲"],
        ["查询乙"],
    ]


@pytest.mark.parametrize(
    "status",
    ["completed", "awaiting_user", "handoff", "failed", "blocked", "action_budget"],
)
def test_single_task_reply_uses_harness_finish_reply(status: str) -> None:
    result = TaskExecutionResult(
        task_frame_id="task-1",
        status=status,
        reply_fragment="  Harness 已生成的用户回复。  ",
    )

    assert _single_task_reply([result]) == "Harness 已生成的用户回复。"


def test_single_task_reply_keeps_multi_task_and_empty_reply_on_synthesis_path() -> None:
    completed = TaskExecutionResult(
        task_frame_id="task-1",
        status="completed",
        reply_fragment="第一个任务结果",
    )
    awaiting = TaskExecutionResult(
        task_frame_id="task-2",
        status="awaiting_user",
        reply_fragment="请补充第二个任务的信息",
    )
    empty = TaskExecutionResult(
        task_frame_id="task-3",
        status="completed",
        reply_fragment="  ",
    )

    assert _single_task_reply([completed, awaiting]) is None
    assert _single_task_reply([empty]) is None


def test_single_task_reply_synthesizes_incomplete_structured_projection() -> None:
    structured_result = {
        "requirements": ["需求分析", "FS 草稿", "追踪矩阵"],
        "status": "complete",
    }
    incomplete = TaskExecutionResult(
        task_frame_id="task-incomplete-json",
        status="completed",
        reply_fragment="{",
        structured_result=structured_result,
    )
    matching = incomplete.model_copy(
        update={
            "reply_fragment": json.dumps(
                structured_result,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        }
    )
    markdown = incomplete.model_copy(update={"reply_fragment": "完整结果如下。"})

    assert _single_task_reply([incomplete]) is None
    assert _single_task_reply([matching]) == matching.reply_fragment
    assert _single_task_reply([markdown]) == "完整结果如下。"


def test_response_task_payload_keeps_structured_result_for_synthesis() -> None:
    structured_result = {"fs": {"title": "ClickHouse 分析面板"}}
    result = TaskExecutionResult(
        task_frame_id="task-structured",
        status="completed",
        reply_fragment="{",
        structured_result=structured_result,
    )

    payload = _response_task_payload(
        SimpleNamespace(
            user_intent="生成完整需求结果",
            task_id="task-structured",
            step_id="generate",
            slots_json={},
        ),
        result,
        None,
        harness_v2_engine_module._step_result(result),
    )

    assert payload["structured_result"] == structured_result


def test_harness_finish_prompt_requires_user_visible_markdown_layout() -> None:
    prompt = harness_agent_module.PROMPT_PATH.read_text(encoding="utf-8")

    assert "用户可见回复排版规则（适用于 `finish.reply_fragment`）" in prompt
    assert "必须用 `##` 或 `###` 小标题分组" in prompt
    assert "每一项独立成行" in prompt
    assert "不要添加“结构化完成报告”" in prompt
    assert "不要在 JSON 对象之外输出 Markdown" in prompt


def test_combine_results_exposes_only_terminal_sop_step_reply() -> None:
    collected_name = TaskExecutionResult(
        task_frame_id="task-purchase",
        status="completed",
        reply_fragment="已记录姓名，请确认是否继续进入下单确认环节？",
        task_summary="已记录购买人姓名",
        slot_updates={"user_name": "hm"},
        action_count=1,
    )
    awaiting_confirmation = TaskExecutionResult(
        task_frame_id="task-purchase",
        status="awaiting_user",
        reply_fragment="请确认商品 a1、数量 1 是否正确，以便生成订单。",
        task_summary="等待用户确认订单",
        action_count=1,
    )

    combined = _combine_results(
        "task-purchase",
        [collected_name, awaiting_confirmation],
    )

    assert combined.status == "awaiting_user"
    assert combined.reply_fragment == "请确认商品 a1、数量 1 是否正确，以便生成订单。"
    assert combined.task_summary == "已记录购买人姓名；等待用户确认订单"
    assert combined.slot_updates == {"user_name": "hm"}
    assert combined.action_count == 2


def test_combine_results_keeps_terminal_ui_form() -> None:
    """A2UI：合并结果必须保留终点结果的表单描述（曾在此处丢失导致表单退回文本）。"""

    form = {
        "kind": "slot_form",
        "skill_id": "skill-cert",
        "step_id": "n1_collect",
        "step_name": "收集证明需求信息",
        "title": "请补充以下信息",
        "submit_label": "提交",
        "fields": [
            {"name": "employee_id", "label": "员工工号", "type": "text", "required": True},
        ],
    }
    intermediate = TaskExecutionResult(
        task_frame_id="task-cert",
        status="completed",
        reply_fragment="已记录用途。",
        slot_updates={"purpose": "落户口"},
        action_count=1,
    )
    awaiting = TaskExecutionResult(
        task_frame_id="task-cert",
        status="awaiting_user",
        reply_fragment="为了继续「收集证明需求信息」，请提供：员工工号。",
        slot_updates={"purpose": "落户口"},
        ui_form=form,
        action_count=1,
    )

    combined = _combine_results("task-cert", [intermediate, awaiting])

    assert combined.status == "awaiting_user"
    assert combined.ui_form == form


def test_enforce_required_slots_attaches_slot_form() -> None:
    """A2UI：兜底改写为 awaiting_user 时也要带上表单描述，不能只回纯文本。"""

    requirement = TaskRequirement(
        task_frame_id="task-cert",
        kind="sop",
        goal="开具在职证明",
        required_slots=["employee_id", "include_income"],
        sop_context={
            "skill_id": "skill-cert",
            "step": {"node_id": "n1_collect", "name": "收集证明需求信息"},
            "slot_labels": {
                "employee_id": "员工工号",
                "include_income": "是否含收入项",
            },
        },
    )
    session = SimpleNamespace(slots_json={})
    result = TaskExecutionResult(
        task_frame_id="task-cert",
        status="completed",
        reply_fragment="好的。",
        action_count=1,
    )

    enforced = _enforce_required_slots(result, requirement, session)

    assert enforced.status == "awaiting_user"
    form = enforced.ui_form
    assert form is not None and form["kind"] == "slot_form"
    assert form["step_name"] == "收集证明需求信息"
    assert form["skill_id"] == "skill-cert"
    assert [field["name"] for field in form["fields"]] == [
        "employee_id",
        "include_income",
    ]
    by_name = {field["name"]: field for field in form["fields"]}
    assert by_name["employee_id"]["label"] == "员工工号"
    assert by_name["employee_id"]["type"] == "text"
    assert by_name["include_income"]["type"] == "boolean"


def test_enforce_required_slots_keeps_existing_ui_form() -> None:
    """已有表单描述时原样保留，不重复编译覆盖。"""

    form = {"kind": "slot_form", "fields": []}
    requirement = TaskRequirement(
        task_frame_id="task-cert",
        kind="sop",
        goal="开具在职证明",
        required_slots=["employee_id"],
        sop_context={"step": {"name": "收集证明需求信息"}},
    )
    session = SimpleNamespace(slots_json={})
    result = TaskExecutionResult(
        task_frame_id="task-cert",
        status="completed",
        reply_fragment="好的。",
        ui_form=form,
        action_count=1,
    )

    enforced = _enforce_required_slots(result, requirement, session)

    assert enforced.status == "awaiting_user"
    # 原样保留：若被重新编译，fields 会变成 employee_id 的文本框
    assert enforced.ui_form == form
    assert enforced.ui_form["fields"] == []



def test_turn_planner_routes_handoff_human_to_sop_handoff_node() -> None:
    """When router decides handoff_human and an active SOP has a handoff node,
    the planner should create an SOP frame targeting that node instead of a
    conversation frame. This ensures harness executes the handoff node and
    reads its assignee_user_id for channel notification."""
    skill = Skill(
        id="skill-repair",
        tenant_id="tenant-demo",
        skill_id="repair_sop",
        name="维修流程",
        status="published",
        content_json={
            "start_node_id": "collect_issue",
            "nodes": [
                {
                    "node_id": "collect_issue",
                    "name": "收集故障信息",
                    "instruction": "了解电脑故障详情。",
                    "expected_user_info": ["issue_description"],
                },
                {
                    "node_id": "handoff_to_specialist",
                    "name": "转接维修专家",
                    "type": "handoff",
                    "assignee_user_id": "user_specialist_001",
                    "allowed_actions": ["handoff_human"],
                },
            ],
            "edges": [
                {
                    "source_node_id": "collect_issue",
                    "next_node_id": "handoff_to_specialist",
                    "condition": "slots_complete",
                }
            ],
        },
    )
    session = _chat_session(
        active_skill_id="repair_sop",
        active_step_id="collect_issue",
    )
    plan = TurnPlan(
        decision="handoff_human",
        user_intent="电脑开不了机",
        task_frames=[],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "我的电脑开不了机了",
        session,
        available_skills=[skill],
    )

    assert normalized.decision == "handoff_human"
    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "sop"
    assert frame.decision == "handoff_human"
    assert frame.target_skill_id == "repair_sop"
    assert frame.target_step_id == "handoff_to_specialist"
    assert frame.task_id


def test_turn_planner_handoff_human_falls_back_to_conversation_without_handoff_node() -> None:
    """When router decides handoff_human but the active SOP has no handoff
    node, the planner falls back to a conversation frame so the harness
    conversation-handoff path still fires."""
    skill = Skill(
        id="skill-refund",
        tenant_id="tenant-demo",
        skill_id="refund",
        name="退款流程",
        status="published",
        content_json={
            "start_node_id": "collect",
            "nodes": [
                {
                    "node_id": "collect",
                    "name": "收集退款信息",
                    "instruction": "核对订单号并收集退款原因。",
                    "expected_user_info": ["order_id"],
                }
            ],
            "edges": [],
        },
    )
    session = _chat_session(
        active_skill_id="refund",
        active_step_id="collect",
    )
    plan = TurnPlan(
        decision="handoff_human",
        user_intent="我要找人工客服",
        task_frames=[],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "我要找人工客服",
        session,
        available_skills=[skill],
    )

    assert normalized.decision == "handoff_human"
    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "conversation"
    assert frame.decision == "handoff_human"
    assert frame.target_skill_id is None
    assert frame.target_step_id is None


def test_turn_planner_handoff_human_picks_reachable_handoff_node() -> None:
    """When multiple handoff nodes exist, the planner should pick the one
    reachable from the current node via edges, not the first in array order."""
    skill = Skill(
        id="skill-multi-handoff",
        tenant_id="tenant-demo",
        skill_id="multi_handoff_sop",
        name="多分支转人工",
        status="published",
        content_json={
            "start_node_id": "intake",
            "nodes": [
                {
                    "node_id": "intake",
                    "name": "接待",
                    "instruction": "了解需求。",
                },
                {
                    "node_id": "handoff_sales",
                    "name": "转销售",
                    "type": "handoff",
                    "assignee_user_id": "user_sales",
                    "allowed_actions": ["handoff_human"],
                },
                {
                    "node_id": "handoff_tech",
                    "name": "转技术",
                    "type": "handoff",
                    "assignee_user_id": "user_tech",
                    "allowed_actions": ["handoff_human"],
                },
            ],
            "edges": [
                {"source_node_id": "intake", "next_node_id": "handoff_tech"},
                # handoff_sales is NOT reachable from intake
            ],
        },
    )
    session = _chat_session(
        active_skill_id="multi_handoff_sop",
        active_step_id="intake",
    )
    plan = TurnPlan(
        decision="handoff_human",
        user_intent="技术问题",
        task_frames=[],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "遇到技术问题",
        session,
        available_skills=[skill],
    )

    assert normalized.decision == "handoff_human"
    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "sop"
    assert frame.target_step_id == "handoff_tech"


def test_turn_plan_defaults_null_container_fields() -> None:
    plan = TurnPlan.model_validate(
        {
            "decision": "answer_only",
            "task_frames": [
                {
                    "kind": "conversation",
                    "requirements": None,
                    "slot_hints": None,
                    "depends_on_task_ids": None,
                }
            ],
            "task_updates": None,
        }
    )

    assert plan.task_updates == []
    assert len(plan.task_frames) == 1
    assert plan.task_frames[0].requirements == []
    assert plan.task_frames[0].slot_hints == {}
    assert plan.task_frames[0].depends_on_task_ids == []


def test_turn_planner_retries_schema_invalid_json(monkeypatch) -> None:
    # 本用例测的是 LLM 路径的 schema 重试，需关掉快速路径直通。
    # 快速路径开关已下线（2026-10-26）：本用例测的是 LLM 路径，直接把快速路径
    # 判定打桩成 None，等价于「守卫不命中」。
    monkeypatch.setattr(turn_planner_module, "_fast_path_plan", lambda *args, **kwargs: None)
    monkeypatch.setattr(get_settings(), "planner_followup_shortcircuit_enabled", False)

    payloads: list[dict[str, object]] = []
    outputs = iter(
        [
            {
                "decision": "answer_only",
                "task_frames": [{"kind": "not-a-kind"}],
            },
            {
                "decision": "answer_only",
                "user_intent": "打招呼",
                "task_frames": [
                    {
                        "kind": "conversation",
                        "decision": "answer_only",
                        "requirements": ["友好回复用户问候"],
                        "slot_hints": {},
                        "depends_on_task_ids": [],
                    }
                ],
                "task_updates": [],
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return next(outputs)

    monkeypatch.setattr(turn_planner_module, "LLMClient", FakeLLMClient)

    plan = TurnPlanner().plan(
        "你好",
        _chat_session(),
        available_skills=[],
        model_config=_model_config(),
    )

    assert len(payloads) == 2
    assert "available_sops" in payloads[0]
    assert "available_skills" not in payloads[0]
    repair = payloads[1]["_schema_repair"]
    assert isinstance(repair, dict)
    assert repair["previous_output"] == {
        "decision": "answer_only",
        "task_frames": [{"kind": "not-a-kind"}],
    }
    assert repair["validation_errors"] == [
        {
            "path": "task_frames.0.kind",
            "type": "literal_error",
            "message": "Input should be 'sop' or 'conversation'",
        }
    ]
    assert len(plan.task_frames) == 1
    assert plan.task_frames[0].kind == "conversation"
    assert plan.task_frames[0].slot_hints == {}


def test_turn_planner_compacts_context_to_dedicated_budget(monkeypatch) -> None:
    """Planner 用独立 6K 上下文预算：超预算历史被裁剪，且不污染主上下文。

    线上依据（2026-09-09）：planner 单次 12-62s，同模型 document_route 仅 3-4s；
    意图识别不需要 32K 完整历史，压缩摘要 + 近几轮足够。
    """
    # 本用例测的是 LLM 路径的压缩行为，需关掉快速路径直通。
    # 快速路径开关已下线（2026-10-26）：本用例测的是 LLM 路径，直接把快速路径
    # 判定打桩成 None，等价于「守卫不命中」。
    monkeypatch.setattr(turn_planner_module, "_fast_path_plan", lambda *args, **kwargs: None)
    monkeypatch.setattr(get_settings(), "planner_followup_shortcircuit_enabled", False)

    payloads: list[dict[str, object]] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return {
                "decision": "answer_only",
                "user_intent": "闲聊",
                "task_frames": [
                    {
                        "kind": "conversation",
                        "decision": "answer_only",
                        "requirements": ["回复用户"],
                        "slot_hints": {},
                        "depends_on_task_ids": [],
                    }
                ],
                "task_updates": [],
            }

    monkeypatch.setattr(turn_planner_module, "LLMClient", FakeLLMClient)

    # 构造一个远超 6K 预算的对话上下文（每条 ~2K token，共 10 条）
    big_messages = [
        {
            "role": "user" if index % 2 == 0 else "assistant",
            "content": f"历史消息 {index}：" + "内容" * 900,
            "id": f"m{index}",
        }
        for index in range(10)
    ]
    conversation_context = {
        "messages": big_messages,
        "metadata": {"token_budget": 32_000, "estimated_tokens": 20_000},
    }

    TurnPlanner().plan(
        "电脑如何申领",
        _chat_session(),
        available_skills=[],
        model_config=_model_config(),
        conversation_context=conversation_context,
    )

    assert len(payloads) == 1
    planner_context = payloads[0]["conversation_context"]
    messages = planner_context["messages"]
    # 近 6 轮保留 + 旧消息被裁掉：消息数远小于原始 10 条
    assert len(messages) < 10
    # 上下文 token 估算不超独立预算（6K）
    estimated = planner_context["metadata"]["estimated_tokens"]
    assert estimated <= turn_planner_module.PLANNER_CONTEXT_TOKEN_BUDGET
    # span 属性观测到位
    with_span = payloads[0]
    assert "current_session" in with_span


def test_turn_planner_keeps_small_context_untouched(monkeypatch) -> None:
    """小上下文（< 6K）不做任何裁剪，语义与改造前一致。"""
    # 本用例测的是 LLM 路径行为，需关掉快速路径直通。
    # 快速路径开关已下线（2026-10-26）：本用例测的是 LLM 路径，直接把快速路径
    # 判定打桩成 None，等价于「守卫不命中」。
    monkeypatch.setattr(turn_planner_module, "_fast_path_plan", lambda *args, **kwargs: None)
    monkeypatch.setattr(get_settings(), "planner_followup_shortcircuit_enabled", False)

    payloads: list[dict[str, object]] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return {
                "decision": "answer_only",
                "task_frames": [
                    {
                        "kind": "conversation",
                        "decision": "answer_only",
                        "requirements": ["回复用户"],
                        "slot_hints": {},
                        "depends_on_task_ids": [],
                    }
                ],
                "task_updates": [],
            }

    monkeypatch.setattr(turn_planner_module, "LLMClient", FakeLLMClient)

    small_context = {
        "messages": [
            {"role": "user", "content": "如何申领电脑", "id": "m1"},
            {"role": "assistant", "content": "请提供工号。", "id": "m2"},
        ],
        "metadata": {"token_budget": 32_000, "estimated_tokens": 40},
    }

    TurnPlanner().plan(
        "电脑如何申领",
        _chat_session(),
        available_skills=[],
        model_config=_model_config(),
        conversation_context=small_context,
    )

    planner_context = payloads[0]["conversation_context"]
    # 小上下文原样保留（预算法不触碰未超预算的历史）
    assert len(planner_context["messages"]) == 2


def test_turn_planner_exposes_sops_but_not_runtime_capabilities(monkeypatch) -> None:
    payloads: list[dict[str, object]] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return {
                "decision": "start_new_task",
                "user_intent": "申请退款",
                "reason": "匹配退款 SOP。",
                "task_frames": [
                    {
                        "kind": "sop",
                        "decision": "start_new_task",
                        "target_skill_id": "refund",
                        "requirements": ["完成退款申请"],
                    }
                ],
            }

    monkeypatch.setattr(turn_planner_module, "LLMClient", FakeLLMClient)

    plan = TurnPlanner().plan(
        "我要退款",
        _chat_session(),
        available_skills=[_refund_skill()],
        model_config=_model_config(),
    )

    assert payloads[0]["available_sops"] == [
        {
            "skill_id": "refund",
            "name": "退款流程",
        }
    ]
    assert "available_skills" not in payloads[0]
    assert plan.task_frames[0].target_skill_id == "refund"


def test_turn_planner_discards_an_unknown_sop_target() -> None:
    session = _chat_session()
    plan = TurnPlan(
        decision="start_new_task",
        user_intent="处理未知流程",
        task_frames=[
            PlannedTaskFrame(
                task_id="invalid-sop",
                kind="sop",
                decision="start_new_task",
                target_skill_id="missing-skill",
                target_step_id="missing-step",
                requirements=["执行不存在的 SOP"],
            )
        ],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "处理未知流程",
        session,
        available_skills=[_refund_skill()],
    )

    assert normalized.decision == "answer_only"
    assert len(normalized.task_frames) == 1
    frame = normalized.task_frames[0]
    assert frame.kind == "conversation"
    assert frame.task_id != "invalid-sop"
    assert frame.target_skill_id is None
    assert frame.requirements == ["处理未知流程"]


def test_turn_planner_and_store_bound_task_frames_per_turn() -> None:
    session = _chat_session()
    plan = TurnPlan(
        decision="answer_only",
        user_intent="批量处理任务",
        task_frames=[
            PlannedTaskFrame(
                task_id=f"model-task-{index}",
                kind="conversation",
                decision="answer_only",
                user_intent=f"任务 {index}",
                requirements=[f"完成任务 {index}"],
            )
            for index in range(MAX_TASK_FRAMES_PER_TURN + 4)
        ],
    )

    normalized = TurnPlanner()._normalize(
        plan,
        "批量处理任务",
        session,
        available_skills=[],
    )

    assert len(normalized.task_frames) == MAX_TASK_FRAMES_PER_TURN

    engine = _test_engine()
    with Session(engine) as db:
        db.add(session)
        db.commit()
        raw_records = TaskFrameStore(db).persist_plan(
            session,
            "turn-bounded",
            plan,
        )
        db.commit()

        assert len(raw_records) == MAX_TASK_FRAMES_PER_TURN


def test_task_request_compiler_builds_a_composite_requirement_without_outer_context() -> None:
    session = _chat_session(
        active_skill_id="refund",
        active_step_id="collect",
        slots_json={"order_id": "ORDER-1", "empty_value": ""},
    )
    frame = PlannedTaskFrame(
        task_id="task-refund",
        kind="sop",
        decision="continue_active",
        target_skill_id="refund",
        target_step_id="collect",
        user_intent="申请退款并查询物流",
        requirements=["同时查询当前物流状态", "以短信发送处理结果"],
        source_message="OUTER_CONTEXT_MUST_NOT_LEAK",
    )
    manifest = CapabilityManifest(
        available=[
            CapabilityDescriptor(
                capability_id="tool-logistics",
                name="logistics.lookup",
                kind="tool",
            )
        ],
        snapshot_revision="snapshot-1",
    )

    requirement = TaskRequestCompiler().compile(
        frame,
        session,
        _refund_skill(),
        manifest,
        memory_context=[
            {"kind": "preference", "content": " 用户偏好短信通知。 "},
            {"kind": "preference", "content": "用户偏好短信通知。"},
            {"kind": "empty", "content": "   "},
        ],
        prior_task_results=[{"task_frame_id": "task-prior", "task_summary": "身份已核验"}],
        attachments=[
            {
                "attachment_id": "attachment-1",
                "filename": "evidence.txt",
                "workspace_path": "attachments/attachment-1-evidence.txt",
                "materialized": True,
            }
        ],
        published_deliverables=[
            {
                "task_frame_id": "task-prior",
                "path": "results/开发排期文档.md",
                "display_name": "开发排期文档.md",
            }
        ],
        out_of_scope_task_intents=["查询北京天气", "查询北京天气"],
    )

    assert requirement.task_frame_id == "task-refund"
    assert requirement.goal == "完成 退款流程 的收集退款信息。"
    assert requirement.known_slots == {"order_id": "ORDER-1"}
    assert requirement.required_slots == ["refund_reason"]
    assert requirement.requirements == [
        "核对订单号并收集退款原因。",
        "补齐以下字段：refund_reason",
        "同时查询当前物流状态",
        "以短信发送处理结果",
    ]
    assert requirement.memory_projection == [
        {"kind": "preference", "content": "用户偏好短信通知。"}
    ]
    assert requirement.prior_task_results == [
        {"task_frame_id": "task-prior", "task_summary": "身份已核验"}
    ]
    assert requirement.attachments == [
        {
            "attachment_id": "attachment-1",
            "filename": "evidence.txt",
            "workspace_path": "attachments/attachment-1-evidence.txt",
            "materialized": True,
        }
    ]
    assert requirement.published_deliverables == [
        {
            "task_frame_id": "task-prior",
            "path": "results/开发排期文档.md",
            "display_name": "开发排期文档.md",
        }
    ]
    assert requirement.out_of_scope_task_intents == ["查询北京天气"]
    dumped = requirement.model_dump(mode="json")
    assert "source_message" not in dumped
    assert "conversation_context" not in dumped
    assert "OUTER_CONTEXT_MUST_NOT_LEAK" not in json.dumps(dumped, ensure_ascii=False)


def test_sibling_task_intents_only_returns_other_frames_from_same_turn() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        current = HarnessTaskFrameRecord(
            id="htask-purchase",
            tenant_id="tenant-demo",
            session_id="session-shared-turn",
            source_turn_id="message-compound",
            task_id="task-purchase",
            kind="sop",
            user_intent="购买商品 a1",
        )
        weather = HarnessTaskFrameRecord(
            id="htask-weather",
            tenant_id="tenant-demo",
            session_id="session-shared-turn",
            source_turn_id="message-compound",
            task_id="task-weather",
            kind="conversation",
            user_intent="查询北京天气",
        )
        older = HarnessTaskFrameRecord(
            id="htask-older",
            tenant_id="tenant-demo",
            session_id="session-shared-turn",
            source_turn_id="message-older",
            task_id="task-older",
            kind="conversation",
            user_intent="查询上海天气",
        )
        db.add_all([current, weather, older])
        db.commit()

        assert _sibling_task_intents(db, current) == ["查询北京天气"]


def test_task_requirement_only_marks_explicitly_required_node_capabilities() -> None:
    skill = Skill(
        id="skill-http-chain",
        tenant_id="tenant-demo",
        skill_id="http-chain",
        name="HTTP 串行流程",
        status="published",
        content_json={
            "start_node_id": "ocr",
            "nodes": [
                {
                    "node_id": "ocr",
                    "type": "tool_call",
                    "name": "调用 OCR",
                    "allowed_actions": ["call_tool:OCR解析", "continue_flow"],
                    "capability_refs": {
                        "tool_ids": ["tool-ocr", "tool-final"],
                        "required_tool_ids": ["tool-ocr"],
                    },
                }
            ],
        },
    )
    frame = PlannedTaskFrame(
        task_id="task-http-chain",
        kind="sop",
        target_skill_id="http-chain",
        target_step_id="ocr",
    )
    manifest = CapabilityManifest(
        available=[
            CapabilityDescriptor(
                capability_id="tool-ocr",
                name="ocr_parse",
                kind="tool",
            ),
            CapabilityDescriptor(
                capability_id="tool-final",
                name="expense_rule_execute",
                kind="tool",
            ),
        ]
    )

    requirement = TaskRequestCompiler().compile(
        frame,
        _chat_session(active_skill_id="http-chain", active_step_id="ocr"),
        skill,
        manifest,
    )

    assert requirement.required_capability_names == ["ocr_parse"]
    assert any("ocr_parse" in item for item in requirement.completion_criteria)


def test_required_capability_refs_must_also_be_selected() -> None:
    with pytest.raises(ValueError, match="required_tool_ids"):
        SkillCapabilityRefs(required_tool_ids=["tool-ocr"])


def test_sop_step_result_keeps_capability_output_for_the_next_step() -> None:
    projected = _prior_result(
        TaskExecutionResult(
            task_frame_id="task-http-chain",
            status="completed",
            task_summary="OCR 完成",
            capability_results=[
                {
                    "tool_name": "ocr_parse",
                    "success": True,
                    "data": {"text": "merchant=M1"},
                }
            ],
        )
    )

    assert projected["capability_results"] == [
        {
            "tool_name": "ocr_parse",
            "success": True,
            "data": {"text": "merchant=M1"},
        }
    ]


def test_attachments_are_materialized_inside_only_the_task_workspace(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    descriptors = materialize_task_attachments(
        [
            ChatAttachmentRead(
                id="attachment/../../text",
                filename="../../evidence.txt",
                content_type="text/plain",
                size=8,
                kind="text",
                text="evidence",
            ),
            ChatAttachmentRead(
                id="binary",
                filename="image.png",
                content_type="image/png",
                size=4,
                kind="image",
            ),
        ],
        tenant_id="tenant-demo",
        session_id="session/unsafe",
        task_frame_id="task/unsafe",
    )
    workspace = harness_task_workspace_path(
        tenant_id="tenant-demo",
        session_id="session/unsafe",
        task_frame_id="task/unsafe",
    )

    assert descriptors[0]["materialized"] is True
    sandbox_path = str(descriptors[0]["workspace_path"])
    assert sandbox_path.startswith("/workspace/attachments/")
    assert ".." not in sandbox_path
    relative_path = sandbox_path.removeprefix("/workspace/")
    assert (workspace / relative_path).read_text(encoding="utf-8") == "evidence"
    assert descriptors[1]["materialized"] is False
    assert not (workspace / "image.png").exists()


def test_staged_image_is_both_a_sandbox_file_and_vision_payload(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    raw = b"\x89PNG\r\n\x1a\n"
    parsed = ChatAttachmentRead(
        id="image-staged",
        filename="screen.png",
        content_type="image/png",
        size=len(raw),
        kind="image",
        data_url="data:image/png;base64,iVBORw0KGgo=",
    )
    attachment = stage_chat_attachment(
        parsed,
        raw,
        tenant_id="tenant-demo",
        user_id="user-demo",
    )
    descriptors = materialize_task_attachments(
        [attachment],
        tenant_id="tenant-demo",
        user_id="user-demo",
        session_id="session-demo",
        task_frame_id="task-staged-image",
    )
    payloads = validated_task_image_payloads([attachment])
    workspace = harness_task_workspace_path(
        tenant_id="tenant-demo",
        session_id="session-demo",
        task_frame_id="task-staged-image",
    )

    assert descriptors[0]["materialized"] is True
    assert descriptors[0]["vision_available"] is True
    sandbox_path = str(descriptors[0]["workspace_path"])
    assert sandbox_path.startswith("/workspace/attachments/")
    assert (workspace / sandbox_path.removeprefix("/workspace/")).read_bytes() == raw
    assert len(payloads) == 1
    assert payloads[0].data_url == attachment.data_url


def test_capability_manifest_scopes_sop_resources_but_exposes_http_tools_globally() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        db.add(Tenant(id="tenant-demo", name="Demo"))
        db.add(
            AgentProfile(
                id="agent-overall",
                tenant_id="tenant-demo",
                name="整体智能体",
                is_overall=True,
            )
        )
        resources: list[tuple[str, object]] = [
            (
                "general_skill",
                GeneralSkill(
                    id="general-shared",
                    tenant_id="tenant-demo",
                    slug="shared",
                    name="通用技能",
                    skill_markdown="# Shared",
                    status="published",
                    capability_scope="general",
                ),
            ),
            (
                "general_skill",
                GeneralSkill(
                    id="specific-first",
                    tenant_id="tenant-demo",
                    slug="first-only",
                    name="步骤一技能",
                    skill_markdown="# First",
                    status="published",
                    capability_scope="sop_specific",
                ),
            ),
            (
                "general_skill",
                GeneralSkill(
                    id="specific-second",
                    tenant_id="tenant-demo",
                    slug="second-only",
                    name="步骤二技能",
                    skill_markdown="# Second",
                    status="published",
                    capability_scope="sop_specific",
                ),
            ),
            (
                "tool",
                Tool(
                    id="tool-first",
                    tenant_id="tenant-demo",
                    name="refund.lookup",
                    method="POST",
                    url="https://example.test/refund",
                    capability_scope="sop_specific",
                ),
            ),
        ]
        for _, resource in resources:
            db.add(resource)
        db.flush()
        for resource_type, resource in resources:
            ensure_open_gallery_binding(
                db,
                "tenant-demo",
                resource_type,
                resource.id,  # type: ignore[attr-defined]
            )
        db.commit()

        skill = _scope_skill()
        first = CapabilityManifestBuilder(db).build(
            "tenant-demo",
            "agent-overall",
            skill,
            "first",
        )
        second = CapabilityManifestBuilder(db).build(
            "tenant-demo",
            "agent-overall",
            skill,
            "second",
        )
        conversation = CapabilityManifestBuilder(db).build(
            "tenant-demo",
            "agent-overall",
            None,
            None,
        )

    assert "general_skill.shared" in first.allowed_names()
    assert "general_skill.first-only" in first.allowed_names()
    assert "refund.lookup" in first.allowed_names()
    assert "general_skill.second-only" not in first.allowed_names()

    assert "general_skill.shared" in second.allowed_names()
    assert "general_skill.second-only" in second.allowed_names()
    assert "general_skill.first-only" not in second.allowed_names()
    # HTTP tools are directly callable by the employee and are no longer
    # restricted by SOP capability scope.
    assert "refund.lookup" in second.allowed_names()

    assert "general_skill.shared" in conversation.allowed_names()
    assert "general_skill.first-only" not in conversation.allowed_names()
    assert "general_skill.second-only" not in conversation.allowed_names()
    assert "refund.lookup" in conversation.allowed_names()
    shared_descriptor = next(
        item for item in first.available if item.name == "general_skill.shared"
    )
    operation_schema = shared_descriptor.input_schema["properties"]["operation"]
    assert operation_schema["type"] == "string"
    assert operation_schema["enum"] == ["read"]
    assert "default" not in operation_schema
    assert shared_descriptor.input_schema["required"] == ["query", "operation"]
    assert shared_descriptor.metadata["execution_policy"] == "instructions_only"
    assert shared_descriptor.metadata["script_execution"] == "use_harness_tools"


def test_general_tools_remain_discoverable_across_sop_steps() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        db.add(Tenant(id="tenant-demo", name="Demo"))
        db.add(
            AgentProfile(
                id="agent-overall",
                tenant_id="tenant-demo",
                name="整体智能体",
                is_overall=True,
            )
        )
        tools = [
            Tool(
                id="tool-ocr",
                tenant_id="tenant-demo",
                name="ocr_parse",
                method="POST",
                url="https://example.test/ocr",
                capability_scope="general",
            ),
            Tool(
                id="tool-final",
                tenant_id="tenant-demo",
                name="expense_rule_execute",
                method="POST",
                url="https://example.test/final",
                capability_scope="general",
            ),
            Tool(
                id="tool-unrelated",
                tenant_id="tenant-demo",
                name="send_notice",
                method="POST",
                url="https://example.test/notice",
                capability_scope="general",
            ),
        ]
        db.add_all(tools)
        db.flush()
        for tool in tools:
            ensure_open_gallery_binding(db, "tenant-demo", "tool", tool.id)
        db.commit()
        skill = Skill(
            id="skill-chain",
            tenant_id="tenant-demo",
            skill_id="chain",
            name="串行工具流程",
            status="published",
            content_json={
                "start_node_id": "ocr",
                "nodes": [
                    {
                        "node_id": "ocr",
                        "type": "tool_call",
                        "name": "OCR",
                        "capability_refs": {"tool_ids": ["tool-ocr"]},
                    },
                    {
                        "node_id": "final",
                        "type": "tool_call",
                        "name": "规则执行",
                        "capability_refs": {"tool_ids": ["tool-final"]},
                    },
                ],
            },
        )

        first = CapabilityManifestBuilder(db).build("tenant-demo", "agent-overall", skill, "ocr")
        final = CapabilityManifestBuilder(db).build("tenant-demo", "agent-overall", skill, "final")
        conversation = CapabilityManifestBuilder(db).build(
            "tenant-demo", "agent-overall", None, None
        )

    assert "ocr_parse" in first.allowed_names()
    assert "expense_rule_execute" in first.allowed_names()
    assert "send_notice" in first.allowed_names()
    assert "expense_rule_execute" in final.allowed_names()
    assert "ocr_parse" in final.allowed_names()
    assert "send_notice" in final.allowed_names()
    assert {"ocr_parse", "expense_rule_execute", "send_notice"}.issubset(
        conversation.allowed_names()
    )


def test_windows_manifest_exposes_platform_shell_exec_command(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    engine = _test_engine()
    with Session(engine) as db:
        db.add(Tenant(id="tenant-demo", name="Demo"))
        db.commit()
        manifest = CapabilityManifestBuilder(db).build("tenant-demo", None, None, None)

    assert "exec_command" in manifest.allowed_names()


def test_scheduled_harness_outcome_uses_taskframes_and_records_sop_scope() -> None:
    engine = _test_engine()
    now = utc_now()
    with Session(engine) as db:
        scheduled_run = ScheduledTaskRun(
            id="schedrun-1",
            tenant_id="tenant-demo",
            scheduled_task_id="scheduled-1",
            agent_id="agent-1",
            user_id="user-1",
            session_id="session-scheduled",
            scheduled_for=now,
            status="running",
        )
        receipt = HarnessTurnRecord(
            id="hturn-scheduled",
            tenant_id="tenant-demo",
            session_id="session-scheduled",
            client_turn_id=scheduled_run.id,
            request_digest="sha256:test",
            status="completed",
            lease_owner="turn-owner",
            lease_expires_at=now + timedelta(minutes=5),
            user_message_id="message-scheduled",
        )
        frame = HarnessTaskFrameRecord(
            id="htask-scheduled",
            tenant_id="tenant-demo",
            session_id="session-scheduled",
            source_turn_id="message-scheduled",
            task_id="task-refund",
            kind="sop",
            skill_id="refund",
            status="completed",
            result_json={"status": "completed"},
        )
        harness_run = HarnessRunRecord(
            id="hrun-scheduled",
            tenant_id="tenant-demo",
            session_id="session-scheduled",
            task_frame_record_id=frame.id,
            task_id=frame.task_id,
            source_turn_id="message-scheduled",
            status="completed",
            capability_snapshot_json={
                "available": [
                    {
                        "capability_id": "specific-refund",
                        "name": "general_skill.refund-policy",
                        "kind": "general_skill",
                        "capability_scope": "sop_specific",
                    },
                    {
                        "capability_id": "knowledge.search",
                        "name": "knowledge_search",
                        "kind": "knowledge",
                        "capability_scope": "general",
                        "metadata": {
                            "knowledge_scope_by_base_id": {
                                "kb-general": "general",
                                "kb-refund": "sop_specific",
                            }
                        },
                    },
                ]
            },
        )
        invocation = HarnessInvocationRecord(
            tenant_id="tenant-demo",
            session_id="session-scheduled",
            task_id=frame.task_id,
            run_id=harness_run.id,
            call_id="call-1",
            tool_name="general_skill.refund-policy",
            request_digest="sha256:call",
            status="completed",
        )
        db.add(scheduled_run)
        db.add(receipt)
        db.add(frame)
        db.add(harness_run)
        db.add(invocation)
        db.commit()

        response = ChatTurnResponse(
            reply="退款完成",
            session_id="session-scheduled",
            session_state=SessionPublic(
                session_id="session-scheduled",
                tenant_id="tenant-demo",
            ),
        )
        completed = _scheduled_harness_outcome(db, scheduled_run, response)

        assert completed["status"] == "succeeded"
        assert completed["trace"]["execution_engine"] == "harness_v2"
        assert completed["trace"]["sop_scope"] == {
            "includes_sop": True,
            "skill_ids": ["refund"],
            "sop_specific_authorized": [
                {
                    "capability_id": "kb-refund",
                    "name": "knowledge_search:kb-refund",
                    "kind": "knowledge",
                },
                {
                    "capability_id": "specific-refund",
                    "name": "general_skill.refund-policy",
                    "kind": "general_skill",
                },
            ],
            "sop_specific_invoked": ["general_skill.refund-policy"],
        }

        frame.status = "awaiting_user"
        frame.result_json = {"status": "awaiting_user"}
        db.add(frame)
        db.commit()
        waiting = _scheduled_harness_outcome(db, scheduled_run, response)

        assert waiting["status"] == "needs_input"
        assert waiting["error"] == "自动任务需要补充输入后才能继续。"


def test_one_shot_scheduled_task_stays_retryable_when_harness_needs_input() -> None:
    engine = _test_engine()
    now = utc_now()
    with Session(engine) as db:
        task = ScheduledTask(
            id="scheduled-once",
            tenant_id="tenant-demo",
            agent_id="agent-1",
            created_by_user_id="user-1",
            title="执行一次退款",
            prompt="退款订单 ORDER-1",
            schedule_type="once",
            schedule_json={"run_at": now.isoformat()},
            timezone="UTC",
            status="active",
        )
        db.add(task)
        db.commit()

        _finish_task_schedule(
            db,
            task,
            scheduled_for=now,
            status="needs_input",
            manual=False,
        )
        db.commit()

        assert task.status == "paused"
        assert task.last_status == "needs_input"
        assert task.next_run_at is None


def test_due_scheduled_tasks_completes_expired_task_without_claiming_it() -> None:
    engine = _test_engine()
    now = utc_now()
    with Session(engine) as db:
        task = ScheduledTask(
            id="scheduled-expired",
            tenant_id="tenant-demo",
            agent_id="agent-1",
            created_by_user_id="user-1",
            title="已过期任务",
            prompt="不应执行",
            schedule_type="daily",
            schedule_json={"time": "09:00"},
            timezone="UTC",
            status="active",
            next_run_at=now - timedelta(minutes=2),
            end_at=now - timedelta(minutes=1),
        )
        db.add(task)
        db.commit()

        assert due_scheduled_tasks(db, now=now) == []
        db.refresh(task)
        assert task.status == "completed"
        assert task.next_run_at is None
        assert task.lease_owner is None


def test_skip_misfire_records_skip_and_advances_past_backlog() -> None:
    engine = _test_engine()
    now = utc_now()
    scheduled_for = now - timedelta(days=3)
    with Session(engine) as db:
        task = ScheduledTask(
            id="scheduled-misfire-skip",
            tenant_id="tenant-demo",
            agent_id="agent-1",
            created_by_user_id="user-1",
            title="跳过积压任务",
            prompt="不应补跑",
            schedule_type="daily",
            schedule_json={"time": "09:00"},
            timezone="UTC",
            status="active",
            misfire_policy="skip",
            next_run_at=scheduled_for,
        )
        db.add(task)
        db.commit()

        run = _skip_misfired_run(db, task, scheduled_for, manual=False)

        assert run is not None
        assert run.status == "skipped"
        assert task.run_count == 1
        assert task.next_run_at is not None
        assert task.next_run_at > now


def test_retrying_scheduled_run_reuses_same_run_and_session() -> None:
    engine = _test_engine()
    now = utc_now()
    with Session(engine) as db:
        task = ScheduledTask(
            id="scheduled-retry",
            tenant_id="tenant-demo",
            agent_id="agent-1",
            created_by_user_id="user-1",
            title="冲突后重试",
            prompt="继续执行",
            schedule_type="daily",
            schedule_json={"time": "09:00"},
            timezone="UTC",
            status="active",
            next_run_at=now,
        )
        run = ScheduledTaskRun(
            id="scheduled-run-retry",
            tenant_id=task.tenant_id,
            scheduled_task_id=task.id,
            agent_id=task.agent_id,
            user_id=task.created_by_user_id,
            session_id="scheduled-session-retry",
            scheduled_for=now,
            status="retrying",
            error="HARNESS_TURN_CONFLICT",
        )
        db.add(task)
        db.add(run)
        db.commit()

        claimed = _prepare_scheduled_task_run(db, task, now, manual=False)

        assert claimed.id == run.id
        assert claimed.session_id == run.session_id
        assert claimed.status == "running"
        assert claimed.error is None


def test_external_tool_names_cannot_shadow_later_builtin_capabilities() -> None:
    available = [
        CapabilityDescriptor(
            capability_id="builtin.fs.read_file",
            name="read_file",
            kind="file",
        ),
        CapabilityDescriptor(
            capability_id="tool-existing",
            name="external_tool.tool-collision",
            kind="tool",
        ),
    ]

    assert (
        _available_invocation_name("knowledge_search", "tool-kb", available)
        == "external_tool.tool-kb"
    )
    assert (
        _available_invocation_name("read_file", "tool-collision", available)
        == "external_tool.tool-collision.2"
    )
    assert (
        _available_invocation_name("capability_search", "tool-search", available)
        == "external_tool.tool-search"
    )
    assert (
        _available_invocation_name("exec_command", "tool-command", available)
        == "external_tool.tool-command"
    )


def test_external_failure_claim_is_released_only_when_request_was_not_sent() -> None:
    assert _failure_was_not_sent(
        {"success": False, "error": {"code": "CAPABILITY_SNAPSHOT_CHANGED"}}
    )
    assert not _failure_was_not_sent({"success": False, "error": {"code": "TIMEOUT"}})
    assert not _failure_was_not_sent({"success": False, "error": {"code": "HTTP_ERROR"}})


def test_invoker_requires_run_local_activation_before_hidden_capability_call(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    with Session(engine) as db:
        manifest = CapabilityManifestBuilder(db).build(
            "tenant-demo",
            None,
            None,
            None,
        )
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-discovery",
            model_config=_model_config(),
            manifest=manifest,
            active_skill=None,
            active_step_id=None,
            agent_id=None,
            initially_activated_names={
                "capability_search",
                "capability_describe",
            },
        )

        blocked = invoker.invoke("list_directory", {"path": "."})
        described = invoker.invoke(
            "capability_describe",
            {"capabilities": ["list_directory"]},
        )
        executed = invoker.invoke("list_directory", {"path": "."})

    assert blocked["success"] is False
    assert blocked["error"]["code"] == "CAPABILITY_NOT_ACTIVATED"
    assert described["success"] is True
    assert described["data"]["snapshot_revision"] == manifest.snapshot_revision
    assert [item["name"] for item in described["data"]["activated_capabilities"]] == [
        "list_directory"
    ]
    assert executed["success"] is True


def test_invoker_accepts_capability_id_alias_without_misrouting(
    tmp_path,
    monkeypatch,
) -> None:
    """别名调用必须命中同一能力，且分发器收到的是规范名。

    现场故障（2026-12-01）：``capability_search`` 的目录条目同时给
    ``capability_id``（``builtin.deliverables.list``）与 ``name``
    （``list_published_deliverables``），模型照前者调 → ``_descriptors``
    命中、激活校验通过，但 ``_invoke_internal`` / ``_invoke_file`` 只认
    规范名，于是回落成 ``UNSUPPORTED_INTERNAL_CAPABILITY: 内部能力
    「builtin.web.fetch_page」未注册``。这一轮动作纯白烧。
    """

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    with Session(engine) as db:
        manifest = CapabilityManifestBuilder(db).build("tenant-demo", None, None, None)
        by_capability_id = {
            item.capability_id: item
            for item in manifest.available
            if item.available and str(item.capability_id or "").startswith("builtin.")
        }
        assert by_capability_id, "内置能力清单为空，用例失去意义"
        descriptor = next(
            item
            for item in by_capability_id.values()
            if item.name != item.capability_id
        )
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-alias",
            model_config=_model_config(),
            manifest=manifest,
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )

        # 别名只参与解析：不进模型可见的能力名清单。
        assert descriptor.capability_id not in invoker.available_capability_names
        assert descriptor.name in invoker.available_capability_names

        # 但直接拿别名调用必须能走通，且不能报 UNSUPPORTED_*_CAPABILITY。
        aliased = invoker.invoke(descriptor.capability_id, {})

    error = aliased.get("error") or {}
    assert str(error.get("code") or "") not in {
        "UNSUPPORTED_INTERNAL_CAPABILITY",
        "UNSUPPORTED_CAPABILITY",
        "UNSUPPORTED_FILE_CAPABILITY",
        "TOOL_NOT_AVAILABLE",
        "CAPABILITY_NOT_ACTIVATED",
    }, aliased


def test_file_mutation_is_private_until_publish_artifact_succeeds(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    with Session(engine) as db:
        manifest = CapabilityManifestBuilder(db).build("tenant-demo", None, None, None)
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-artifact",
            model_config=_model_config(),
            manifest=manifest,
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )

        written = invoker.invoke(
            "write_file",
            {"path": "reports/result.txt", "content": "ready", "create_parents": True},
        )
        published = invoker.invoke(
            "publish_artifact",
            {"path": "reports/result.txt", "display_name": "结果.txt"},
        )

    assert written["success"] is True
    assert written["artifacts"] == []
    assert written["data"]["published"] is False
    assert published["success"] is True
    assert published["artifacts"] == [
        {
            "type": "workspace_file",
            "task_frame_id": "task-artifact",
            "path": "reports/result.txt",
            "sandbox_path": "/workspace/reports/result.txt",
            "sha256": published["data"]["sha256"],
            "size": 5,
            "display_name": "结果.txt",
            "description": None,
            "content_type": "text/plain",
            "operation": "publish_artifact",
            "source": "harness",
        }
    ]


def test_harness_reads_published_deliverable_from_an_earlier_task_frame(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    content = "# 开发排期\n\n第一阶段完成接口设计。\n"
    encoded = content.encode("utf-8")
    with Session(engine) as db:
        session = _chat_session()
        db.add(session)
        db.add(
            HarnessTaskFrameRecord(
                tenant_id="tenant-demo",
                session_id=session.id,
                source_turn_id="turn-previous",
                task_id="task-previous",
            )
        )
        db.add(
            HarnessTaskFrameRecord(
                tenant_id="tenant-demo",
                session_id="session-other",
                source_turn_id="turn-other",
                task_id="task-other",
            )
        )
        workspace = harness_task_workspace_path(
            tenant_id="tenant-demo",
            session_id=session.id,
            task_frame_id="task-previous",
            db=db,
        )
        (workspace / "results").mkdir(parents=True)
        (workspace / "results" / "schedule.md").write_text(content, encoding="utf-8")
        db.add(
            Message(
                tenant_id="tenant-demo",
                session_id=session.id,
                role="assistant",
                content="已生成开发排期文档。",
                metadata_json={
                    "harness_artifacts": [
                        {
                            "type": "workspace_file",
                            "task_frame_id": "task-previous",
                            "path": "results/schedule.md",
                            "display_name": "开发排期文档.md",
                            "description": "项目排期",
                            "size": len(encoded),
                            "sha256": hashlib.sha256(encoded).hexdigest(),
                        }
                    ]
                },
            )
        )
        db.commit()

        manifest = CapabilityManifestBuilder(db).build("tenant-demo", None, None, None)
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=session,
            task_frame_id="task-current",
            model_config=_model_config(),
            manifest=manifest,
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        listed = invoker.invoke(
            "list_published_deliverables",
            {"query": "开发排期"},
        )
        read = invoker.invoke(
            "read_published_deliverable",
            {
                "task_frame_id": "task-previous",
                "path": "results/schedule.md",
            },
        )

        assert listed["success"] is True
        assert listed["data"]["deliverables"][0]["display_name"] == "开发排期文档.md"
        assert read["success"] is True
        assert read["data"]["content"] == content
        assert read["data"]["task_frame_id"] == "task-previous"

        denied = invoker.invoke(
            "read_published_deliverable",
            {
                "task_frame_id": "task-other",
                "path": "results/schedule.md",
            },
        )
        assert denied["success"] is False
        assert denied["error"]["code"] == "PUBLISHED_DELIVERABLE_NOT_FOUND"

        (workspace / "results" / "schedule.md").write_text("tampered", encoding="utf-8")
        changed = invoker.invoke(
            "read_published_deliverable",
            {
                "task_frame_id": "task-previous",
                "path": "results/schedule.md",
            },
        )

    assert changed["success"] is False
    assert changed["error"]["code"] == "PUBLISHED_DELIVERABLE_CHANGED"


def test_workspace_discovery_returns_source_and_generated_image(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    with Session(engine) as db:
        manifest = CapabilityManifestBuilder(db).build("tenant-demo", None, None, None)
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-multi-artifact",
            model_config=_model_config(),
            manifest=manifest,
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        written = invoker.invoke(
            "write_file",
            {
                "path": "/workspace/generate_chart.py",
                "content": "print('chart')\n",
            },
        )
        (invoker.workspace_root / "chart.png").write_bytes(b"png")
        artifacts = invoker.discover_artifacts()

    assert written["data"]["path"] == "/workspace/generate_chart.py"
    assert {item["path"] for item in artifacts} == {
        "chart.png",
        "generate_chart.py",
    }
    assert {item["sandbox_path"] for item in artifacts} == {
        "/workspace/chart.png",
        "/workspace/generate_chart.py",
    }


def test_large_external_json_result_uses_sandbox_reference_and_auto_resolves(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    large_tool = Tool(
        id="tool-large-json",
        tenant_id="tenant-demo",
        name="large_json",
        method="GET",
        url="https://example.test/large",
    )
    small_tool = Tool(
        id="tool-small-json",
        tenant_id="tenant-demo",
        name="small_json",
        method="GET",
        url="https://example.test/small",
    )
    sink_tool = Tool(
        id="tool-json-sink",
        tenant_id="tenant-demo",
        name="json_sink",
        method="POST",
        url="https://example.test/sink",
        input_schema={
            "type": "object",
            "properties": {"results_02": {"type": "string"}},
            "required": ["results_02"],
        },
    )
    large_data = {
        "rows": [
            {"id": index, "value": f"row-{index}-" + ("x" * 40)}
            for index in range(100)
        ]
    }
    sink_arguments: list[dict[str, object]] = []

    def fake_execute(_self, _tenant_id, tool_call, **_kwargs):  # noqa: ANN001
        if tool_call.name == large_tool.name:
            return ToolResult(tool_name=tool_call.name, success=True, data=large_data)
        if tool_call.name == small_tool.name:
            return ToolResult(
                tool_name=tool_call.name,
                success=True,
                data={"ok": True},
            )
        sink_arguments.append(tool_call.arguments)
        return ToolResult(
            tool_name=tool_call.name,
            success=True,
            data={"accepted": True},
        )

    monkeypatch.setattr(
        "app.core.engine.invoke.ToolExecutor.execute",
        fake_execute,
    )
    engine = _test_engine()
    with Session(engine) as db:
        db.add(large_tool)
        db.add(small_tool)
        db.add(sink_tool)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-json-result",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )

        def metadata(tool: Tool) -> dict[str, str]:
            return {
                "source_tool_name": tool.name,
                "content_digest": tool_snapshot_digest(db, tool),
            }

        large_result = invoker._invoke_external_tool(
            large_tool.id,
            metadata(large_tool),
            large_tool.name,
            {},
            call_id="hcall-large",
        )
        small_result = invoker._invoke_external_tool(
            small_tool.id,
            metadata(small_tool),
            small_tool.name,
            {},
            call_id="hcall-small",
        )
        reference = large_result["data"]
        read_result = invoker._invoke_file(
            "read_file",
            {"path": reference["sandbox_path"]},
            call_id="hcall-read",
        )
        sink_result = invoker._invoke_external_tool(
            sink_tool.id,
            metadata(sink_tool),
            sink_tool.name,
            {"results_02": reference},
            call_id="hcall-sink",
        )
        artifacts = invoker.discover_artifacts()

    assert large_result["success"] is True
    assert reference["kind"] == "sandbox_json_file"
    assert reference["sandbox_path"] == (
        "/workspace/.harness/tool-results/hcall-large.json"
    )
    assert set(reference) == {"kind", "sandbox_path", "size", "sha256"}
    assert json.loads(read_result["data"]["content"]) == large_data
    assert small_result["data"] == {"ok": True}
    assert sink_result["data"] == {"accepted": True}
    assert len(sink_arguments) == 1
    assert json.loads(str(sink_arguments[0]["results_02"])) == large_data
    assert artifacts == []


def test_mcp_app_descriptor_is_host_only_and_emitted_as_trace(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    app_tool = Tool(
        id="tool-mcp-app",
        tenant_id="tenant-demo",
        name="apps.render",
        method="POST",
        url="mcp://apps/render",
    )
    app_descriptor = {
        "server_id": "server-apps",
        "resource_uri": "ui://staffdeck/card",
        "tool_name": app_tool.name,
        "visibility": ["model", "app"],
        "mime_type": "text/html;profile=mcp-app",
        "initial_result": {"old": True},
        "initial_meta": {"ui": {"render": True}},
    }

    def fake_execute(_self, _tenant_id, tool_call, **_kwargs):  # noqa: ANN001
        return ToolResult(
            tool_name=tool_call.name,
            success=True,
            data={"message": "hello"},
            mcp_app=app_descriptor,
            mcp_metadata={"ui": {"hidden": True}},
        )

    monkeypatch.setattr(
        "app.core.engine.invoke.ToolExecutor.execute",
        fake_execute,
    )
    trace_events: list[tuple[str, dict[str, object]]] = []
    engine = _test_engine()
    with Session(engine) as db:
        db.add(app_tool)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-mcp-app",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
            trace_sink=lambda event_type, payload: trace_events.append((event_type, payload)),
        )
        result = invoker._invoke_external_tool(
            app_tool.id,
            {
                "source_tool_name": app_tool.name,
                "content_digest": tool_snapshot_digest(db, app_tool),
            },
            app_tool.name,
            {},
            call_id="hcall-mcp-app",
        )

    assert result == {
        "tool_name": app_tool.name,
        "success": True,
        "data": {"message": "hello"},
        "error": None,
    }
    assert trace_events[0][0] == "harness_mcp_app_view"
    trace_descriptor = trace_events[0][1]["mcp_app"]
    assert isinstance(trace_descriptor, dict)
    assert trace_descriptor["initial_result"] == {"message": "hello"}
    assert trace_descriptor["initial_meta"] == {"ui": {"render": True}}


def test_knowledge_search_small_result_is_inlined_without_sandbox_reference(
    tmp_path,
    monkeypatch,
) -> None:
    """知识检索结果直接内联进 tool result，不再落沙箱文件。

    旧实现把整包 JSON（实测 80–160KB）落成文件、只给模型一个指针，模型读不全就换词
    重搜。现在载荷在 app/knowledge/search_payload 里压到 24KB 以内直接内联。
    """

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    inline_payload = [
        {"concept_id": f"concept-{index}", "content": "policy-" + ("x" * 80)}
        for index in range(50)
    ]
    monkeypatch.setattr(
        "app.core.engine.invoke.KnowledgeService.search",
        lambda *_args, **_kwargs: KnowledgeSearchResponse(
            selected_concepts=inline_payload,
        ),
    )
    engine = _test_engine()
    with Session(engine) as db:
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-inline-knowledge",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        result = invoker._search_knowledge(
            {"allowed_knowledge_base_ids": ["kb-policy"]},
            {"query": "报销制度"},
            call_id="hcall-knowledge-inline",
        )
        artifacts = invoker.discover_artifacts()
        tool_result_dir = invoker.workspace_root / ".harness" / "tool-results"

    assert result["success"] is True
    data = result["data"]
    assert isinstance(data, dict)
    assert data.get("kind") != "sandbox_json_file"
    assert serialized_chars(data) <= KNOWLEDGE_PAYLOAD_MAX_CHARS
    assert len(data["selected_concepts"]) == 50
    # 没落文件 → 不产生任何产物
    assert artifacts == []
    assert not tool_result_dir.exists()


def test_knowledge_search_oversized_result_is_trimmed_inline_not_sandboxed(
    tmp_path,
    monkeypatch,
) -> None:
    """超大知识结果必须压成内联载荷，**不再**落沙箱文件。

    旧行为是「精简后仍超预算就换成 ``sandbox_json_file`` 指针」：模型只能
    ``read_file`` 盲读（单次 25KB，截断在半截 JSON 处）→ 读不全 → 换词重搜。
    线上「打印机怎么用」就是这样烧掉 6 次 ``task_action`` 的。
    现在 ``compact_knowledge_search_payload`` 保证不超预算：削导航区块、必要时
    按条数截断正文载体，模型拿到的始终是**能直接读的结构化证据**。
    """

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    # 400 条概念：只靠 OKF 概念作答的库（无 evidence_pack），概念正文就是答案
    huge_payload = [
        {"concept_id": f"concept-{index}", "content": "policy-" + ("x" * 400)}
        for index in range(400)
    ]
    monkeypatch.setattr(
        "app.core.engine.invoke.KnowledgeService.search",
        lambda *_args, **_kwargs: KnowledgeSearchResponse(
            selected_concepts=huge_payload,
        ),
    )
    engine = _test_engine()
    with Session(engine) as db:
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-huge-knowledge",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        result = invoker._search_knowledge(
            {"allowed_knowledge_base_ids": ["kb-policy"]},
            {"query": "报销制度"},
            call_id="hcall-knowledge-huge",
        )
        artifacts = invoker.discover_artifacts()

    assert result["success"] is True
    data = result["data"]
    # 内联结构化载荷，不是文件指针
    assert data.get("kind") != "sandbox_json_file"
    assert "sandbox_path" not in data
    assert isinstance(data.get("selected_concepts"), list)
    # 按条数截断到内联预算内，但不清空（全清等于「没检索到」）
    assert 0 < len(data["selected_concepts"]) <= 6
    assert all("policy-" in item.get("content", "") for item in data["selected_concepts"])
    assert artifacts == []


def test_read_knowledge_chunk_returns_full_text_within_authorized_bases(
    tmp_path,
    monkeypatch,
) -> None:
    """按 chunk_id 取原文：完整正文 + 授权边界。"""

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    with Session(engine) as db:
        db.add(
            KnowledgeChunk(
                id="kchunk-authorized",
                tenant_id="tenant-demo",
                knowledge_base_id="kb-policy",
                document_id="kdoc-1",
                bucket_id="kbucket-1",
                chunk_index=1,
                content="报销上限为 5000 元。" + ("补充条款。" * 80),
                summary="报销上限",
                source_ref="制度.pdf / 第 3 页",
                metadata_json={
                    "section_path": "制度.pdf / 第 3 页",
                    "section_title": "第 3 页",
                    "bucket_title": "制度",
                },
            )
        )
        db.add(
            KnowledgeChunk(
                id="kchunk-other-base",
                tenant_id="tenant-demo",
                knowledge_base_id="kb-other",
                document_id="kdoc-2",
                bucket_id="kbucket-2",
                chunk_index=1,
                content="不该被读到的内容",
                metadata_json={},
            )
        )
        db.add(
            KnowledgeConcept(
                id="kconcept-authorized",
                tenant_id="tenant-demo",
                knowledge_base_id="kb-policy",
                concept_id="concept-reimburse",
                concept_type="Policy",
                title="报销制度",
                content_md="---\nowner: hr\n---\n差旅报销按职级分档。",
                status="active",
            )
        )
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-read-knowledge",
            model_config=_model_config(),
            manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="knowledge.search",
                        name="knowledge_search",
                        kind="knowledge",
                        metadata={"allowed_knowledge_base_ids": ["kb-policy"]},
                    )
                ]
            ),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        read = invoker._invoke_internal(
            "read_knowledge_chunk",
            {
                "chunk_ids": ["kchunk-authorized", "kchunk-other-base", "kchunk-missing"],
                "concept_ids": ["concept-reimburse"],
            },
        )
        denied = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-read-knowledge-denied",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )._invoke_internal("read_knowledge_chunk", {"chunk_ids": ["kchunk-authorized"]})

    assert read["success"] is True
    sources = read["data"]["sources"]
    assert [item["kind"] for item in sources] == ["chunk", "concept"]
    chunk_source = sources[0]
    assert chunk_source["chunk_id"] == "kchunk-authorized"
    assert chunk_source["content"].startswith("报销上限为 5000 元。")
    assert chunk_source["truncated"] is False
    assert chunk_source["section_path"] == "制度.pdf / 第 3 页"
    assert sources[1]["concept_id"] == "concept-reimburse"
    assert sources[1]["content"].startswith("---")
    # 未授权知识库 / 不存在的 id 都只是 missing，不泄漏内容
    assert read["data"]["missing"] == ["kchunk-other-base", "kchunk-missing"]
    # 没有知识授权的 TaskFrame 拿不到该内部能力
    assert denied["success"] is False
    assert denied["error"]["code"] == "KNOWLEDGE_NOT_AVAILABLE"


def test_external_idempotency_key_is_stable_per_task_not_entire_session(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    tool = Tool(
        id="tool-write",
        tenant_id="tenant-demo",
        name="orders.create",
        method="POST",
        url="https://example.test/orders",
    )
    descriptor = CapabilityDescriptor(
        capability_id=tool.id,
        name=tool.name,
        kind="tool",
    )
    engine = _test_engine()
    with Session(engine) as db:
        db.add(tool)
        db.commit()
        first = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-1",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        retry = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-1",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        later_task = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(),
            task_frame_id="task-2",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        arguments = {"order_id": "ORDER-1"}

        first_key = first._logical_action_key(descriptor, arguments)
        retry_key = retry._logical_action_key(descriptor, arguments)
        later_key = later_task._logical_action_key(descriptor, arguments)

    assert first_key == retry_key
    assert first_key != later_key


def test_general_skill_harness_tool_reads_full_package_when_requested(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    skill = GeneralSkill(
        id="general-runner",
        tenant_id="tenant-demo",
        slug="runner",
        name="Runner",
        skill_markdown="# Runner",
        skill_files_json=[
            {"path": "SKILL.md", "content": "# Runner"},
            {"path": "scripts/run.sh", "content": "echo ok"},
        ],
        status="published",
    )
    descriptor = CapabilityDescriptor(
        capability_id=skill.id,
        name="general_skill.runner",
        kind="general_skill",
        metadata={
            "slug": skill.slug,
            "content_digest": general_skill_snapshot_digest(skill),
        },
    )
    engine = _test_engine()
    with Session(engine) as db:
        db.add(skill)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-skill",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        read_result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "inspect", "operation": "read"},
        )

    assert read_result["success"] is True
    assert [item["path"] for item in read_result["data"]["package"]["files"]] == [
        "SKILL.md",
        "scripts/run.sh",
    ]
    assert read_result["data"]["operation"] == "read"
    assert read_result["data"]["package_root"].startswith(
        ".harness/skill-packages/runner-"
    )
    assert read_result["data"]["entrypoint_path"].endswith("/SKILL.md")
    assert read_result["data"]["file_paths"] == [
        f'{read_result["data"]["package_root"]}/SKILL.md',
        f'{read_result["data"]["package_root"]}/scripts/run.sh',
    ]
    assert (
        invoker.workspace_root / read_result["data"]["file_paths"][1]
    ).read_text(encoding="utf-8") == "echo ok"
    assert "不会生成临时代码" in read_result["data"]["notice"]


def test_exec_command_nonzero_exit_is_a_failed_capability_result(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    descriptor = CapabilityDescriptor(
        capability_id="builtin.exec-command",
        name="exec_command",
        kind="file",
    )
    engine = _test_engine()
    with Session(engine) as db:
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-command-failed",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        invoker._file_executor = SimpleNamespace(
            execute=lambda _context, _call: SimpleNamespace(
                success=True,
                data={
                    "status": "failed",
                    "ok": False,
                    "exit_code": 2,
                    "timed_out": False,
                    "stdout": "",
                    "stderr": "missing script",
                },
                error=None,
                duration_ms=4,
            )
        )

        result = invoker._invoke_file(
            "exec_command",
            {"command": "python3 missing.py"},
            call_id="call-command-failed",
        )

    assert result["success"] is False
    assert result["error"]["code"] == "COMMAND_EXIT_NONZERO"
    assert result["error"]["retryable"] is False
    assert result["data"]["exit_code"] == 2
    assert result["data"]["stderr"] == "missing script"
    # 非零退出码必须自带可操作解释，否则模型会把「命令探测失败」当成能力故障重跑。
    assert result["error"]["exit_code"] == 2
    assert "exit 2" in result["error"]["message"]
    assert "非零退出码只表示进程自己报告了失败" in result["error"]["hint"]


def test_general_skill_harness_tool_defaults_to_read_instead_of_generating_code(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    skill = GeneralSkill(
        id="instruction-only",
        tenant_id="tenant-demo",
        slug="policy-guide",
        name="Policy Guide",
        skill_markdown="# Policy Guide\nAnswer using the supplied policy knowledge.",
        status="published",
    )
    descriptor = CapabilityDescriptor(
        capability_id=skill.id,
        name="general_skill.policy-guide",
        kind="general_skill",
        metadata={
            "slug": skill.slug,
            "content_digest": general_skill_snapshot_digest(skill),
        },
    )

    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("instruction loading must not generate a runner")

    monkeypatch.setattr(
        "app.general_skills.runner.GeneralSkillRunner.run",
        unexpected_run,
    )
    engine = _test_engine()
    with Session(engine) as db:
        db.add(skill)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-policy",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "差旅费怎么报"},
        )

    assert result["success"] is True
    assert result["data"]["operation"] == "read"
    skill_file = next(
        item for item in result["data"]["package"]["files"] if item["path"] == "SKILL.md"
    )
    assert skill_file["content_preview"].startswith("# Policy Guide")


def test_harness_task_agent_stops_when_sop_step_deadline_is_exhausted() -> None:
    trace_events: list[tuple[str, dict[str, object]]] = []

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-timeout",
            kind="sop",
            goal="执行受限步骤",
            requirements=["在时间上限内完成"],
            capability_manifest=CapabilityManifest(),
        ),
        _model_config(),
        lambda _name, _arguments: {"success": True},
        max_actions=3,
        step_deadline_monotonic=0,
        step_timeout_seconds=12,
        trace_sink=lambda event_type, payload: trace_events.append(
            (event_type, payload)
        ),
    )

    assert result.status == "failed"
    assert result.action_count == 0
    assert result.error == {
        "code": "SOP_STEP_TIMEOUT",
        "message": "当前 SOP 单步运行超过 12 秒，已停止继续执行。",
        "timeout_seconds": 12,
    }
    assert trace_events[0][0] == "harness_step_timeout"


def test_general_skill_harness_tool_treats_legacy_execute_as_instruction_load(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    skill = GeneralSkill(
        id="guarded-runner",
        tenant_id="tenant-demo",
        slug="guarded-runner",
        name="Guarded Runner",
        skill_markdown="# Guarded Runner",
        status="published",
    )
    descriptor = CapabilityDescriptor(
        capability_id=skill.id,
        name="general_skill.guarded-runner",
        kind="general_skill",
        metadata={
            "slug": skill.slug,
            "content_digest": general_skill_snapshot_digest(skill),
        },
    )

    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("business Harness must not generate a skill runner")

    monkeypatch.setattr(
        "app.general_skills.runner.GeneralSkillRunner.run",
        unexpected_run,
    )
    engine = _test_engine()
    with Session(engine) as db:
        db.add(skill)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-guarded",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "run it", "operation": "execute"},
        )

    assert result["success"] is True
    assert result["data"]["operation"] == "read"
    assert result["data"]["requested_operation"] == "execute"
    assert "已弃用" in result["data"]["compatibility_notice"]


def test_general_skill_harness_tool_never_executes_generated_runner(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    captured: dict[str, object] = {}
    trace_events: list[tuple[str, dict[str, object]]] = []

    def fake_run(
        _runner,
        skill_snapshot,
        query,
        model_config,
        user_id,
        max_attempts=10,
        event_sink=None,
        conversation_context=None,
        memory_context=None,
        workspace_root=None,
        is_cancelled=None,
    ) -> GeneralSkillRunResponse:
        artifact_path = workspace_root / "general_skill_fake" / "outputs" / "weather.txt"
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text("30 C", encoding="utf-8")
        captured.update(
            {
                "skill": skill_snapshot,
                "query": query,
                "model_config": model_config,
                "user_id": user_id,
                "max_attempts": max_attempts,
                "workspace_root": workspace_root,
                "is_cancelled": is_cancelled,
            }
        )
        if event_sink:
            event_sink(
                {
                    "phase": "plan_created",
                    "message": "已生成 Python runner",
                    "runtime": "python",
                    "code": "print('ok')",
                }
            )
        return GeneralSkillRunResponse(
            skill_slug=skill_snapshot.slug,
            operation="execute",
            execution_trace=[{"phase": "code_finished"}],
            generated_code="print('ok')",
            stdout='{"success": true, "temperature": 30}',
            structured_result={"success": True, "temperature": 30},
            artifacts=[
                {
                    "path": "general_skill_fake/outputs/weather.txt",
                    "display_name": "北京天气.txt",
                    "description": "天气查询结果",
                }
            ],
            reply="北京当前 30 度。",
        )

    monkeypatch.setattr(
        "app.general_skills.runner.GeneralSkillRunner.run",
        fake_run,
    )
    skill = GeneralSkill(
        id="general-weather",
        tenant_id="tenant-demo",
        slug="weather",
        name="Weather",
        skill_markdown="# Weather",
        skill_files_json=[
            {"path": "SKILL.md", "content": "# Weather"},
            {"path": "scripts/weather.py", "content": "print('ok')"},
        ],
        status="published",
        runtime_config_json={"runtime": "python", "max_attempts": 2},
    )
    descriptor = CapabilityDescriptor(
        capability_id=skill.id,
        name="general_skill.weather",
        kind="general_skill",
        metadata={
            "slug": skill.slug,
            "content_digest": general_skill_snapshot_digest(skill),
        },
    )
    engine = _test_engine()

    def cancelled() -> bool:
        return False

    with Session(engine) as db:
        db.add(skill)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-weather",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
            is_cancelled=cancelled,
            trace_sink=lambda event_type, payload: trace_events.append((event_type, payload)),
        )
        result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "北京天气如何", "operation": "read"},
        )
        assert result["success"] is True
        result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "北京天气如何", "operation": "execute"},
        )

    assert result["success"] is True
    assert result["data"]["operation"] == "read"
    assert result["data"]["requested_operation"] == "execute"
    assert "不会生成" in result["data"]["notice"]
    assert captured == {}
    assert [event_type for event_type, _ in trace_events] == [
        "general_skill_trace",
        "general_skill_trace",
    ]
    assert trace_events[0][1]["phase"] == "instructions_loaded"
    assert trace_events[1][1]["phase"] == "instructions_loaded"
    assert trace_events[1][1]["skill_slug"] == "weather"


def test_general_skill_harness_tool_does_not_enter_legacy_sandbox_runner(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))

    def fail_run(*_args, **_kwargs):
        raise HarnessExecutionError(
            "SANDBOX_POLICY_UNSUPPORTED",
            "当前沙盒不支持域名白名单。",
        )

    monkeypatch.setattr(
        "app.general_skills.runner.GeneralSkillRunner.run",
        fail_run,
    )
    skill = GeneralSkill(
        id="general-sandbox-failure",
        tenant_id="tenant-demo",
        slug="sandbox-failure",
        name="Sandbox Failure",
        skill_markdown="# Sandbox Failure",
        status="published",
    )
    descriptor = CapabilityDescriptor(
        capability_id=skill.id,
        name="general_skill.sandbox-failure",
        kind="general_skill",
        metadata={
            "slug": skill.slug,
            "content_digest": general_skill_snapshot_digest(skill),
        },
    )
    engine = _test_engine()
    with Session(engine) as db:
        db.add(skill)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-sandbox-failure",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        assert (
            invoker._invoke_general_skill(
                skill.id,
                descriptor.metadata,
                {"query": "run", "operation": "read"},
            )["success"]
            is True
        )
        result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "run", "operation": "execute"},
        )

    assert result["success"] is True
    assert result["data"]["operation"] == "read"
    assert result["data"]["requested_operation"] == "execute"


def test_general_skill_harness_tool_does_not_publish_legacy_runner_artifacts(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))

    def fake_run(
        _runner,
        skill_snapshot,
        _query,
        _model_config,
        _user_id,
        *,
        workspace_root,
        **_kwargs,
    ):
        artifact_dir = workspace_root / "general_skill_mixed" / "artifacts"
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "valid.txt").write_text("valid", encoding="utf-8")
        source = workspace_root / "hardlink-source.txt"
        source.write_text("private", encoding="utf-8")
        try:
            (artifact_dir / "hardlink.txt").hardlink_to(source)
        except OSError:
            pytest.skip("hard links are unavailable on this filesystem")
        return GeneralSkillRunResponse(
            skill_slug=skill_snapshot.slug,
            operation="execute",
            structured_result={
                "success": True,
                "artifacts": [
                    {"path": "general_skill_mixed/artifacts/valid.txt"},
                    {"path": "general_skill_mixed/artifacts/missing.txt"},
                    {"path": "general_skill_mixed/artifacts/hardlink.txt"},
                ],
                "artifact_errors": [
                    {
                        "path": "/workspace/invalid.txt",
                        "code": "artifact_declaration_invalid",
                        "message": "invalid declaration",
                    }
                ],
            },
            reply="done",
        )

    monkeypatch.setattr(
        "app.general_skills.runner.GeneralSkillRunner.run",
        fake_run,
    )
    skill = GeneralSkill(
        id="general-mixed-artifacts",
        tenant_id="tenant-demo",
        slug="mixed-artifacts",
        name="Mixed Artifacts",
        skill_markdown="# Mixed Artifacts",
        status="published",
    )
    descriptor = CapabilityDescriptor(
        capability_id=skill.id,
        name="general_skill.mixed-artifacts",
        kind="general_skill",
        metadata={
            "slug": skill.slug,
            "content_digest": general_skill_snapshot_digest(skill),
        },
    )
    with Session(_test_engine()) as db:
        db.add(skill)
        db.commit()
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=_chat_session(user_id="user-1"),
            task_frame_id="task-mixed-artifacts",
            model_config=_model_config(),
            manifest=CapabilityManifest(available=[descriptor]),
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        assert (
            invoker._invoke_general_skill(
                skill.id,
                descriptor.metadata,
                {"query": "run", "operation": "read"},
            )["success"]
            is True
        )
        result = invoker._invoke_general_skill(
            skill.id,
            descriptor.metadata,
            {"query": "run", "operation": "execute"},
        )

    assert result["success"] is True
    assert result["data"]["operation"] == "read"
    assert result["data"]["requested_operation"] == "execute"
    assert "artifacts" not in result


def test_harness_agent_enforces_tool_allowlist_and_keeps_an_isolated_transcript(
    monkeypatch,
) -> None:
    payloads: list[dict[str, object]] = []
    system_prompts: list[str] = []
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "forbidden.tool",
                "arguments": {"secret": True},
            },
            {
                "action": "tool",
                "tool_name": "allowed.tool",
                "arguments": {"query": "ORDER-1"},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已完成查询。",
                "task_summary": "物流查询完成。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            system_prompts.append(system_prompt)
            payloads.append(deepcopy(payload))
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[tuple[str, dict[str, object]]] = []
    trace_events: list[tuple[str, dict[str, object]]] = []

    def invoke_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
        invoked.append((name, arguments))
        return {
            "success": True,
            "data": {"status": "in_transit"},
            "citations": [{"source": "logistics"}],
        }

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-1",
            kind="conversation",
            goal="查询物流",
            requirements=["查询 ORDER-1 的物流"],
            memory_projection=[{"kind": "preference", "content": "使用中文回复"}],
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="allowed",
                        name="allowed.tool",
                        kind="tool",
                    )
                ]
            ),
        ),
        _model_config(),
        invoke_tool,
        max_actions=3,
        trace_sink=lambda event_type, payload: trace_events.append((event_type, payload)),
    )

    assert result.status == "completed"
    assert result.action_count == 3
    assert result.reply_fragment == "已完成查询。"
    assert result.citations == [{"source": "logistics"}]
    assert invoked == [("allowed.tool", {"query": "ORDER-1"})]
    # 白名单拒绝现在也会发 harness_tool_completed（success=False + 可用清单），
    # 取实际执行的那一条，而不是第一个。
    completed = next(
        payload
        for event_type, payload in trace_events
        if event_type == "harness_tool_completed"
        and (payload.get("result") or {}).get("success") is True
    )
    assert completed["result"] == {
        "tool_name": "allowed.tool",
        "success": True,
        "data": {"status": "in_transit"},
        "error": None,
    }

    assert set(payloads[0]) == {
        "task_requirement",
        "harness_transcript",
        "iteration",
        "remaining_actions",
        "knowledge_search_budget",
        "web_search_budget",
    }
    assert payloads[0]["knowledge_search_budget"] == {
        "maximum_successful_calls": 2,
        "successful_calls": 0,
        "remaining_successful_calls": 2,
    }
    assert payloads[0]["web_search_budget"] == {
        # 引用常量而不是写死数字：这个上限会随耗时调优调整，
        # 写死的话每次改预算都要回来改一遍断言。
        "maximum_successful_calls": MAX_SUCCESSFUL_WEB_SEARCHES_PER_TASK,
        "successful_calls": 0,
        "remaining_successful_calls": MAX_SUCCESSFUL_WEB_SEARCHES_PER_TASK,
    }
    assert payloads[0]["harness_transcript"] == []
    second_transcript = payloads[1]["harness_transcript"]
    assert isinstance(second_transcript, list)
    # 被拒工具现在成对写入 transcript：先 assistant 动作，再 tool 回错。
    assert second_transcript[0]["action"] == "tool"
    assert second_transcript[0]["tool_name"] == "forbidden.tool"
    assert second_transcript[1]["tool_name"] == "forbidden.tool"
    assert second_transcript[1]["result"]["error"]["code"] == "TOOL_NOT_AVAILABLE"
    assert "allowed.tool" in second_transcript[1]["result"]["error"]["message"]
    assert "OUTER_CONTEXT_MUST_NOT_LEAK" not in json.dumps(payloads, ensure_ascii=False)
    assert "不得为了“更精准”而在零检索、零工具结果时提前结束" in system_prompts[0]
    assert "GeneralSkill 是工作流说明包" in system_prompts[0]
    assert "不会启动第二套 runner" in system_prompts[0]
    assert "Skill 负责提供工作流程" in system_prompts[0]


def test_harness_agent_adapts_bare_json_after_loading_general_skill(
    monkeypatch,
) -> None:
    business_result = {
        "function": "ZRFC_HR_GET_PERNR_INFO",
        "params": '{"I_ENAME":"张三","I_BS":"1"}',
    }
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "general_skill.rfc-params",
                "arguments": {
                    "operation": "read",
                    "query": "查询已入职员工张三的信息",
                },
            },
            business_result,
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, _payload):
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[tuple[str, dict[str, object]]] = []
    trace_events: list[tuple[str, dict[str, object]]] = []

    def invoke_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
        invoked.append((name, arguments))
        return {
            "success": True,
            "data": {
                "kind": "general_skill",
                "slug": "rfc-params",
                "operation": "read",
                "package": {
                    "files": [
                        {
                            "path": "SKILL.md",
                            "content_preview": "只返回固定业务 JSON，不执行函数。",
                        }
                    ]
                },
            },
        }

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-rfc-params",
            kind="conversation",
            goal="把自然语言转换为 SAP RFC 参数",
            required_capability_names=["general_skill.rfc-params"],
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="skill-rfc-params",
                        name="general_skill.rfc-params",
                        kind="general_skill",
                    )
                ]
            ),
        ),
        _model_config(),
        invoke_tool,
        max_actions=2,
        trace_sink=lambda event_type, payload: trace_events.append(
            (event_type, payload)
        ),
    )

    assert result.status == "completed"
    assert result.action_count == 2
    assert result.structured_result == business_result
    assert result.reply_fragment == (
        '{"function":"ZRFC_HR_GET_PERNR_INFO",'
        '"params":"{\\"I_ENAME\\":\\"张三\\",\\"I_BS\\":\\"1\\"}"}'
    )
    assert invoked == [
        (
            "general_skill.rfc-params",
            {
                "operation": "read",
                "query": "查询已入职员工张三的信息",
            },
        )
    ]
    assert any(
        event_type == "harness_structured_result_adapted"
        and payload["source"] == "general_skill.rfc-params"
        for event_type, payload in trace_events
    )
    assert not any(
        event_type == "harness_action_failed"
        for event_type, _payload in trace_events
    )


def test_harness_agent_does_not_adapt_bare_json_without_loaded_general_skill(
    monkeypatch,
) -> None:
    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, _payload):
            return {
                "function": "ZRFC_HR_GET_PERNR_INFO",
                "params": '{"I_ENAME":"张三","I_BS":"1"}',
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-invalid-bare-json",
            kind="conversation",
            goal="普通任务",
            capability_manifest=CapabilityManifest(),
        ),
        _model_config(),
        lambda _name, _arguments: {
            "success": True,
        },
        max_actions=1,
    )

    assert result.status == "failed"
    assert result.error is not None
    assert result.error["code"] == "HARNESS_ACTION_INVALID"
    assert result.structured_result is None


class _TransientFailingLLMClient:
    """上游超时/限流：每次调用都失败，用于验证有界重试与收尾文案。"""

    calls = 0

    def __init__(self, _model_config: ModelConfig):
        pass

    def generate_json(self, _system_prompt, _payload):
        type(self).calls += 1
        raise LLMError(
            "LLM provider request failed (MODEL_TIMEOUT); message=Request timed out.",
            code="MODEL_TIMEOUT",
            retryable=True,
        )


def test_harness_agent_retries_transient_model_failure_then_reports_readable_reason(
    monkeypatch,
) -> None:
    _TransientFailingLLMClient.calls = 0
    monkeypatch.setattr(
        harness_agent_module, "LLMClient", _TransientFailingLLMClient
    )
    trace_events: list[tuple[str, dict]] = []

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-model-timeout",
            kind="conversation",
            goal="整理一份文档",
            capability_manifest=CapabilityManifest(),
        ),
        _model_config(),
        lambda _name, _arguments: {"success": True},
        max_actions=3,
        trace_sink=lambda event_type, payload: trace_events.append(
            (event_type, payload)
        ),
    )

    # 一次有界重试：两次尝试都在同一迭代内完成，且发出了可见的重试事件。
    assert _TransientFailingLLMClient.calls == 2
    assert [name for name, _payload in trace_events].count(
        "harness_action_model_retry"
    ) == 1
    retry_payload = next(
        payload
        for name, payload in trace_events
        if name == "harness_action_model_retry"
    )
    assert retry_payload["attempt"] == 2
    assert retry_payload["code"] == "MODEL_TIMEOUT"
    assert result.status == "failed"
    assert result.error is not None
    assert result.error["code"] == "HARNESS_MODEL_UNAVAILABLE"
    # 用户看到的是可操作的说明，而不是「没有返回有效动作」。
    assert "模型调用超时" in result.reply_fragment
    assert "重新发送" in result.reply_fragment
    assert "没有返回有效动作" not in result.reply_fragment


def test_harness_agent_does_not_retry_credential_failures_and_points_to_model_settings(
    monkeypatch,
) -> None:
    class _CredentialFailingLLMClient:
        calls = 0

        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, _payload):
            type(self).calls += 1
            raise LLMError(
                "LLM provider request failed (MODEL_AUTHENTICATION_FAILED); status_code=401",
                code="MODEL_AUTHENTICATION_FAILED",
                status_code=401,
                retryable=False,
            )

    monkeypatch.setattr(
        harness_agent_module, "LLMClient", _CredentialFailingLLMClient
    )
    trace_events: list[tuple[str, dict]] = []

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-model-auth",
            kind="conversation",
            goal="整理一份文档",
            capability_manifest=CapabilityManifest(),
        ),
        _model_config(),
        lambda _name, _arguments: {"success": True},
        max_actions=3,
        trace_sink=lambda event_type, payload: trace_events.append(
            (event_type, payload)
        ),
    )

    # 凭证类错误重发无用：不重试，且直接指向「模型配置」。
    assert _CredentialFailingLLMClient.calls == 1
    assert not any(
        name == "harness_action_model_retry" for name, _payload in trace_events
    )
    assert result.error is not None
    assert result.error["code"] == "HARNESS_MODEL_UNAVAILABLE"
    assert "模型凭证无效" in result.reply_fragment
    assert "模型配置" in result.reply_fragment


def test_sop_loop_keeps_model_unavailable_step_recoverable() -> None:
    failure = TaskExecutionResult(
        task_frame_id="task-purchase",
        status="failed",
        reply_fragment="本步模型调用超时（已重试 2 次），任务没有完成。",
        error={"code": "HARNESS_MODEL_UNAVAILABLE", "message": "MODEL_TIMEOUT"},
    )
    business_failure = failure.model_copy(
        update={"error": {"code": "TOOL_EXECUTION_FAILED"}}
    )

    assert _is_recoverable_action_protocol_failure(failure) is True
    assert _is_recoverable_action_protocol_failure(business_failure) is False


def test_harness_agent_repairs_invalid_tool_action_envelope_once(
    monkeypatch,
) -> None:
    payloads: list[dict[str, object]] = []
    actions = iter(
        [
            {
                "action": "capability_describe",
                "arguments": {"capabilities": ["orders.lookup"]},
            },
            {
                "action": "tool",
                "tool_name": "capability_describe",
                "arguments": {"capabilities": ["orders.lookup"]},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已完成。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, payload):
            payloads.append(deepcopy(payload))
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[str] = []
    trace_events: list[tuple[str, dict[str, object]]] = []

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-repair-action-envelope",
            kind="conversation",
            goal="查询订单",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="builtin.capability-describe",
                        name="capability_describe",
                        kind="internal",
                    )
                ]
            ),
        ),
        _model_config(),
        lambda name, _arguments: (
            invoked.append(name) or {"success": True, "data": {}}
        ),
        max_actions=2,
        trace_sink=lambda event_type, payload: trace_events.append(
            (event_type, payload)
        ),
    )

    assert result.status == "completed"
    assert result.action_count == 2
    assert invoked == ["capability_describe"]
    assert "protocol_repair" not in payloads[0]
    assert payloads[1]["protocol_repair"]["invalid_output"]["action"] == (
        "capability_describe"
    )
    assert sum(
        event_type == "harness_action_repair_requested"
        for event_type, _payload in trace_events
    ) == 1


def test_harness_agent_executes_consecutive_json_actions_in_order(
    monkeypatch,
) -> None:
    outputs = iter(
        [
            [
                {
                    "action": "tool",
                    "tool_name": "skill.first",
                    "arguments": {"query": "first"},
                },
                {
                    "action": "tool",
                    "tool_name": "skill.second",
                    "arguments": {"query": "second"},
                },
            ],
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "两个能力均已执行。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json_sequence(self, _system_prompt, _payload):
            return next(outputs)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[tuple[str, dict[str, object]]] = []
    trace_events: list[tuple[str, dict[str, object]]] = []

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-consecutive-actions",
            kind="conversation",
            goal="依次执行两个能力",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="skill-first",
                        name="skill.first",
                        kind="tool",
                    ),
                    CapabilityDescriptor(
                        capability_id="skill-second",
                        name="skill.second",
                        kind="tool",
                    ),
                ]
            ),
        ),
        _model_config(),
        lambda name, arguments: (
            invoked.append((name, arguments))
            or {"success": True, "data": {"tool": name}}
        ),
        max_actions=3,
        trace_sink=lambda event_type, payload: trace_events.append(
            (event_type, payload)
        ),
    )

    assert result.status == "completed"
    assert result.action_count == 3
    assert invoked == [
        ("skill.first", {"query": "first"}),
        ("skill.second", {"query": "second"}),
    ]
    assert sum(
        event_type == "harness_action_created"
        for event_type, _payload in trace_events
    ) == 3
    assert any(
        event_type == "harness_action_sequence_accepted"
        and payload["action_count"] == 2
        for event_type, payload in trace_events
    )


def test_invalid_action_protocol_failure_keeps_sop_loop_recoverable() -> None:
    failure = TaskExecutionResult(
        task_frame_id="task-purchase",
        status="failed",
        reply_fragment="当前任务的执行模型没有返回有效动作。",
        error={"code": "HARNESS_ACTION_INVALID"},
    )
    business_failure = failure.model_copy(
        update={"error": {"code": "TOOL_EXECUTION_FAILED"}}
    )

    assert _is_recoverable_action_protocol_failure(failure) is True
    assert _is_recoverable_action_protocol_failure(business_failure) is False


def test_failed_following_sop_step_keeps_completed_checkpoint_reply() -> None:
    completed = TaskExecutionResult(
        task_frame_id="task-price-compare",
        status="completed",
        reply_fragment="A1 为 129 CNY，A3 为 239 CNY，差价 110 CNY。",
        task_summary="已查询两件商品并计算差价。",
        next_step_id="query_prices",
    )
    failed = TaskExecutionResult(
        task_frame_id="task-price-compare",
        status="failed",
        reply_fragment="当前任务的执行模型没有返回有效动作。",
        task_summary="Harness 动作解析失败。",
        error={"code": "HARNESS_ACTION_INVALID", "message": "Connection error"},
        action_count=1,
    )

    deferred = harness_v2_engine_module._defer_failed_step_after_completed_checkpoint(
        failed,
        [completed],
    )

    assert deferred.status == "action_budget"
    assert deferred.reply_fragment == completed.reply_fragment
    assert deferred.next_step_id is None
    assert deferred.error == failed.error
    assert deferred.action_count == 1


def test_harness_agent_blocks_repeated_non_retryable_action(
    monkeypatch,
) -> None:
    repeated_action = {
        "action": "tool",
        "tool_name": "exec_command",
        "arguments": {"command": "sleep 1 &"},
    }
    actions = iter(
        [
            repeated_action,
            repeated_action,
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已停止重复执行并说明限制。",
                "task_summary": "重复的不可重试动作未再次执行。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, _payload):
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[tuple[str, dict[str, object]]] = []

    def invoke_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
        invoked.append((name, arguments))
        return {
            "success": False,
            "error": {
                "code": "COMMAND_DENIED",
                "message": "Dangerous or nested shell command is not allowed.",
                "retryable": False,
            },
        }

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-no-command-retry",
            kind="conversation",
            goal="读取附件",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="builtin.exec-command",
                        name="exec_command",
                        kind="internal",
                    )
                ]
            ),
        ),
        _model_config(),
        invoke_tool,
        max_actions=3,
    )

    assert result.status == "completed"
    assert result.error is None
    assert invoked == [
        (
            "exec_command",
            {"command": "sleep 1 &"},
        )
    ]


def test_harness_agent_does_not_restore_non_retryable_failures_from_checkpoint(
    monkeypatch,
) -> None:
    action = {
        "action": "tool",
        "tool_name": "read_file",
        "arguments": {"path": "results/current.json"},
    }
    actions = iter(
        [
            action,
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "读取完成。",
                "task_summary": "已在新一轮重新读取。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, _payload):
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[tuple[str, dict[str, object]]] = []

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-restored-command-retry",
            kind="conversation",
            goal="读取更新后的结果",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="harness.read-file",
                        name="read_file",
                        kind="internal",
                    )
                ]
            ),
        ),
        _model_config(),
        lambda name, arguments: (
            invoked.append((name, arguments))
            or {"success": True, "data": {"content": "updated"}}
        ),
        max_actions=2,
        checkpoint={
            "task_frame_id": "task-restored-command-retry",
            "step_id": "",
            "non_retryable_action_signatures": [
                harness_agent_module._action_signature(
                    "read_file", {"path": "results/current.json"}
                )
            ],
        },
    )

    assert result.status == "completed"
    assert invoked == [("read_file", {"path": "results/current.json"})]


def test_harness_agent_activates_described_capability_for_current_revision(
    monkeypatch,
) -> None:
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "capability_describe",
                "arguments": {"capabilities": ["orders.lookup"]},
            },
            {
                "action": "tool",
                "tool_name": "orders.lookup",
                "arguments": {"order_id": "ORDER-1"},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "订单已查询。",
                "task_summary": "查询完成。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(self, _system_prompt, _payload):
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[str] = []

    def invoke_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        invoked.append(name)
        if name == "capability_describe":
            return {
                "success": True,
                "data": {
                    "snapshot_revision": "revision-1",
                    "activated_capabilities": [
                        {
                            "capability_id": "tool-orders",
                            "name": "orders.lookup",
                            "kind": "tool",
                            "description": "查询订单",
                            "input_schema": {"type": "object"},
                        }
                    ],
                },
            }
        return {"success": True, "data": {"status": "paid"}}

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-discovery",
            kind="conversation",
            goal="查询订单",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="builtin.discovery.describe",
                        name="capability_describe",
                        kind="internal",
                    )
                ],
                snapshot_revision="revision-1",
            ),
        ),
        _model_config(),
        invoke_tool,
        max_actions=3,
    )

    assert result.status == "completed"
    assert invoked == ["capability_describe", "orders.lookup"]
    assert [item["tool_name"] for item in result.capability_results] == ["orders.lookup"]


def test_harness_agent_rejects_describe_result_from_another_snapshot() -> None:
    requirement = TaskRequirement(
        task_frame_id="task-discovery",
        kind="conversation",
        goal="查询订单",
        capability_manifest=CapabilityManifest(snapshot_revision="revision-current"),
    )

    activated = harness_agent_module._activate_described_capabilities(
        requirement,
        "capability_describe",
        {
            "success": True,
            "data": {
                "snapshot_revision": "revision-stale",
                "activated_capabilities": [
                    {
                        "capability_id": "tool-orders",
                        "name": "orders.lookup",
                        "kind": "tool",
                    }
                ],
            },
        },
    )

    assert activated == set()
    assert requirement.capability_manifest.available == []


def test_harness_agent_keeps_knowledge_results_and_citations_linked(
    monkeypatch,
) -> None:
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "knowledge_search",
                "arguments": {"query": "差旅费报销制度"},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "差旅费制度已查询。[1]",
                "task_summary": "已基于制度知识库答复。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, object]
        ) -> dict[str, object]:
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    evidence = {
        "evidence_pack": [
            {
                "chunk_id": "chunk-travel",
                "source_path": "差旅费管理制度.pdf",
                "section_path": "住宿标准",
                "content": "住宿标准按职级和城市分类执行。",
            }
        ]
    }
    citation = {
        "id": "kref_1",
        "label": "[1]",
        "kind": "evidence",
        "chunk_id": "chunk-travel",
        "source_path": "差旅费管理制度.pdf",
        "title": "住宿标准",
        "excerpt": "住宿标准按职级和城市分类执行。",
    }

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-travel-policy",
            kind="sop",
            goal="查询差旅费报销制度",
            requirements=["先检索通用制度，再确认个性化字段"],
            required_slots=["employee_level", "city"],
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="knowledge.search",
                        name="knowledge_search",
                        kind="knowledge",
                    )
                ]
            ),
        ),
        _model_config(),
        lambda name, arguments: {
            "success": name == "knowledge_search",
            "data": evidence,
            "citations": [citation],
        },
        max_actions=2,
    )

    assert result.status == "completed"
    assert result.evidence_results == [evidence]
    assert result.citations == [citation]
    assert result.capability_results[0]["tool_name"] == "knowledge_search"

    second = TaskExecutionResult(
        task_frame_id="task-followup",
        status="completed",
        citations=[dict(citation)],
    )
    globalized = _globalize_citations([result, second])
    assert globalized == [citation]
    assert result.citations[0]["label"] == "[1]"
    assert second.citations[0]["label"] == "[1]"


def test_harness_agent_limits_successful_knowledge_searches_to_two(
    monkeypatch,
) -> None:
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "knowledge_search",
                "arguments": {"query": "旧制度"},
            },
            {
                "action": "tool",
                "tool_name": "knowledge_search",
                "arguments": {"query": "最新制度"},
            },
            {
                "action": "tool",
                "tool_name": "knowledge_search",
                "arguments": {"query": "制度全文"},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已查询最新制度。[1]",
                "task_summary": "使用最新一次检索结果答复。",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, object]
        ) -> dict[str, object]:
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    def invoke_tool(_name: str, arguments: dict[str, object]) -> dict[str, object]:
        query = str(arguments["query"])
        slug = "latest" if query == "最新制度" else "old"
        return {
            "success": True,
            "data": {
                "query": {"query": query},
                "evidence_pack": [
                    {
                        "chunk_id": f"chunk-{slug}",
                        "source_path": f"{slug}.pdf",
                        "content": f"{query}内容",
                    }
                ],
            },
            "citations": [
                {
                    "id": "kref_1",
                    "label": "[1]",
                    "kind": "evidence",
                    "chunk_id": f"chunk-{slug}",
                    "source_path": f"{slug}.pdf",
                    "title": query,
                    "excerpt": f"{query}内容",
                }
            ],
        }

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-latest-policy",
            kind="conversation",
            goal="查询最新制度",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="knowledge.search",
                        name="knowledge_search",
                        kind="knowledge",
                    )
                ]
            ),
        ),
        _model_config(),
        invoke_tool,
        max_actions=4,
    )

    assert [item["query"] for item in result.evidence_results] == [
        {"query": "旧制度"},
        {"query": "最新制度"},
    ]
    assert {item["source_path"] for item in result.citations} == {
        "old.pdf",
        "latest.pdf",
    }
    assert len(result.capability_results) == 3
    assert result.capability_results[-1]["success"] is False
    assert result.capability_results[-1]["error"]["code"] == (
        "KNOWLEDGE_SEARCH_BUDGET_EXHAUSTED"
    )


def test_harness_agent_projects_only_validated_current_turn_images(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    data_url = "data:image/png;base64,iVBORw0KGgo="
    descriptors = materialize_task_attachments(
        [
            ChatAttachmentRead(
                id="image-current-turn",
                filename="screen.png",
                content_type="image/png",
                size=8,
                kind="image",
                data_url=data_url,
            )
        ],
        tenant_id="tenant-demo",
        session_id="session-demo",
        task_frame_id="task-image",
    )
    payloads: list[dict[str, object]] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已读取图片。",
                "task_summary": "图片分析完成。",
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    assert descriptors[0]["vision_available"] is True
    assert data_url not in json.dumps(descriptors, ensure_ascii=False)
    image_payloads = validated_task_image_payloads(
        [
            ChatAttachmentRead(
                id="image-current-turn",
                filename="screen.png",
                content_type="image/png",
                size=8,
                kind="image",
                data_url=data_url,
            )
        ]
    )
    requirement = TaskRequirement(
        task_frame_id="task-image",
        kind="conversation",
        goal="分析本轮图片",
        requirements=["说明图片内容"],
        attachments=descriptors,
    )
    requirement_dump = requirement.model_dump(mode="json")
    assert data_url not in json.dumps(requirement_dump, ensure_ascii=False)

    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        row = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-image",
            task_id="task-image",
            kind="conversation",
            status="queued",
        )
        db.add_all([session, row])
        db.commit()
        store = TaskFrameStore(db)
        store.mark_running(row)
        store.save_requirement(row, requirement_dump)
        run = store.start_run(
            row,
            requirement=requirement_dump,
            capability_snapshot={"available": []},
        )
        db.commit()
        db.refresh(row)
        db.refresh(run)
        assert data_url not in json.dumps(
            row.task_requirement_json,
            ensure_ascii=False,
        )
        assert data_url not in json.dumps(
            run.task_requirement_json,
            ensure_ascii=False,
        )

    result = HarnessTaskAgent().run(
        requirement,
        _model_config(),
        lambda _name, _arguments: {"success": True},
        image_payloads=image_payloads,
    )

    assert result.status == "completed"
    assert payloads[0]["conversation_context"] == {
        "messages": [
            {
                "role": "user",
                "content": "当前 TaskRequirement 本轮上传的图片附件。",
                "images": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": data_url,
                            "detail": "auto",
                        },
                    }
                ],
            }
        ]
    }
    task_requirement = payloads[0]["task_requirement"]
    assert isinstance(task_requirement, dict)
    serialized_requirement = json.dumps(
        task_requirement,
        ensure_ascii=False,
    )
    assert data_url not in serialized_requirement
    assert "conversation_context" not in task_requirement


def test_harness_agent_drops_tampered_image_data_url(
    monkeypatch,
) -> None:
    payloads: list[dict[str, object]] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "无法读取图片。",
                "task_summary": "图片校验失败。",
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-image",
            kind="conversation",
            goal="分析本轮图片",
            requirements=["说明图片内容"],
            attachments=[
                {
                    "attachment_id": "image-current-turn",
                    "filename": "screen.png",
                    "content_type": "image/png",
                    "size": 3,
                    "kind": "image",
                    "vision_available": True,
                }
            ],
        ),
        _model_config(),
        lambda _name, _arguments: {"success": True},
        image_payloads=[
            ValidatedTaskImagePayload(
                attachment_id="image-current-turn",
                filename="screen.png",
                content_type="image/png",
                size=3,
                data_url="https://example.test/image.png",
            )
        ],
    )

    assert "conversation_context" not in payloads[0]
    task_requirement = payloads[0]["task_requirement"]
    assert isinstance(task_requirement, dict)
    assert task_requirement["attachments"][0]["vision_available"] is False
    assert "https://example.test/image.png" not in json.dumps(task_requirement)


def test_harness_agent_cannot_skip_required_sop_tool(
    monkeypatch,
) -> None:
    actions = iter(
        [
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "直接完成",
                "task_summary": "试图跳过 OCR",
            },
            {
                "action": "tool",
                "tool_name": "ocr_parse",
                "arguments": {"merchant_code": "M1", "project_code": "P1"},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "OCR 已完成",
                "task_summary": "当前节点完成",
            },
        ]
    )
    payloads: list[dict[str, object]] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(deepcopy(payload))
            return next(actions)

    calls: list[tuple[str, dict[str, object]]] = []

    def invoke_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
        calls.append((name, arguments))
        return {"success": True, "data": {"text": "OCR result"}}

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    requirement = TaskRequirement(
        task_frame_id="task-required-tool",
        kind="sop",
        goal="完成 OCR 节点",
        required_capability_names=["ocr_parse"],
        capability_manifest=CapabilityManifest(
            available=[
                CapabilityDescriptor(
                    capability_id="tool-ocr",
                    name="ocr_parse",
                    kind="tool",
                )
            ]
        ),
    )

    result = HarnessTaskAgent().run(
        requirement,
        _model_config(),
        invoke_tool,
        max_actions=4,
    )

    assert result.status == "completed"
    assert result.action_count == 3
    assert calls == [
        (
            "ocr_parse",
            {"merchant_code": "M1", "project_code": "P1"},
        )
    ]
    transcript = payloads[1]["harness_transcript"]
    assert isinstance(transcript, list)
    assert transcript[-1]["result"]["error"]["code"] == ("REQUIRED_CAPABILITY_NOT_INVOKED")


def test_harness_agent_requires_the_configured_knowledge_base(monkeypatch) -> None:
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "knowledge_search",
                "arguments": {"query": "报销规则", "knowledge_base_ids": ["kb-other"]},
            },
            {
                "action": "finish",
                "status": "completed",
                "task_summary": "检索了错误知识库",
            },
            {
                "action": "tool",
                "tool_name": "knowledge_search",
                "arguments": {"query": "报销规则", "knowledge_base_ids": ["kb-policy"]},
            },
            {
                "action": "finish",
                "status": "completed",
                "task_summary": "已检索指定知识库",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, object]
        ) -> dict[str, object]:
            return next(actions)

    calls: list[dict[str, object]] = []

    def invoke_tool(_name: str, arguments: dict[str, object]) -> dict[str, object]:
        calls.append(arguments)
        return {"success": True, "data": {"chunks": []}}

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    requirement = TaskRequirement(
        task_frame_id="task-required-knowledge",
        kind="sop",
        goal="查询报销制度",
        required_capability_names=["knowledge_search"],
        required_knowledge_base_ids=["kb-policy"],
        capability_manifest=CapabilityManifest(
            available=[
                CapabilityDescriptor(
                    capability_id="knowledge.search",
                    name="knowledge_search",
                    kind="knowledge",
                )
            ]
        ),
    )

    result = HarnessTaskAgent().run(
        requirement,
        _model_config(),
        invoke_tool,
        max_actions=4,
    )

    assert result.status == "completed"
    assert result.action_count == 4
    assert calls == [
        {"query": "报销规则", "knowledge_base_ids": ["kb-other"]},
        {"query": "报销规则", "knowledge_base_ids": ["kb-policy"]},
    ]


def test_task_frame_store_persists_frames_and_projects_only_active_sop_work() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session(
            active_skill_id="refund",
            active_step_id="collect",
            slots_json={"order_id": "ORDER-1"},
            pending_tasks_json=[
                {
                    "task_id": "legacy-task",
                    "status": "pending",
                    "target_skill_id": "legacy-skill",
                }
            ],
        )
        db.add(session)
        db.commit()

        records = TaskFrameStore(db).persist_plan(
            session,
            "turn-1",
            TurnPlan(
                decision="continue_active",
                user_intent="退款并查询物流",
                task_frames=[
                    PlannedTaskFrame(
                        task_id="task-sop",
                        kind="sop",
                        decision="continue_active",
                        target_skill_id="refund",
                        target_step_id="ignored-for-active-frame",
                        user_intent="申请退款",
                        requirements=["完成退款申请"],
                        slot_hints={"refund_reason": "商品破损"},
                    ),
                    PlannedTaskFrame(
                        task_id="task-conversation",
                        kind="conversation",
                        decision="answer_only",
                        user_intent="查询物流",
                        requirements=["查询物流"],
                    ),
                ],
            ),
        )
        db.commit()

        assert [row.task_id for row in records] == [
            "task-sop",
            "task-conversation",
        ]
        assert records[0].step_id == "collect"
        assert records[0].slots_json == {
            "order_id": "ORDER-1",
            "refund_reason": "商品破损",
        }
        assert [item["task_id"] for item in session.pending_tasks_json] == [
            "legacy-task",
            "task-sop",
        ]

    with Session(engine) as db:
        persisted = db.exec(
            select(HarnessTaskFrameRecord).order_by(HarnessTaskFrameRecord.sequence)
        ).all()
        reloaded_session = db.get(ChatSession, "session-1")

        assert [row.task_id for row in persisted] == [
            "task-sop",
            "task-conversation",
        ]
        assert persisted[0].source_turn_id == "turn-1"
        assert persisted[0].requirements_json == ["完成退款申请"]
        assert persisted[1].kind == "conversation"
        assert reloaded_session is not None
        assert [item["task_id"] for item in reloaded_session.pending_tasks_json] == [
            "legacy-task",
            "task-sop",
        ]

        restored = planned_frame_from_record(persisted[0])
        assert restored.kind == "sop"
        assert restored.target_skill_id == "refund"
        assert restored.target_step_id == "collect"
        assert restored.slot_hints == {
            "order_id": "ORDER-1",
            "refund_reason": "商品破损",
        }

        store = TaskFrameStore(db)
        store.finish_frame(
            persisted[0],
            status="completed",
            step_id="done",
            slots=persisted[0].slots_json,
            result={"status": "completed", "task_summary": "退款已完成"},
        )
        store.project_session(reloaded_session)
        db.commit()

        assert reloaded_session.pending_tasks_json == [
            {
                "task_id": "legacy-task",
                "status": "pending",
                "target_skill_id": "legacy-skill",
            }
        ]


def test_agent_loop_identity_is_durable_per_general_session_and_sop_frame() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        general_one = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-one",
            task_id="general-one",
            kind="conversation",
        )
        general_two = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-two",
            task_id="general-two",
            kind="conversation",
        )
        sop_one = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-one",
            task_id="sop-one",
            kind="sop",
            skill_id="purchase",
        )
        sop_two = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-two",
            task_id="sop-two",
            kind="sop",
            skill_id="refund",
        )
        db.add_all([session, general_one, general_two, sop_one, sop_two])
        db.commit()
        store = TaskFrameStore(db)

        general_loop_one = store.ensure_agent_loop(general_one)
        general_loop_two = store.ensure_agent_loop(general_two)
        sop_loop_one = store.ensure_agent_loop(sop_one)
        sop_loop_two = store.ensure_agent_loop(sop_two)
        db.commit()

        assert general_loop_one.id == general_loop_two.id
        assert sop_loop_one.id != sop_loop_two.id
        assert sop_loop_one.id != general_loop_one.id
        assert db.exec(select(HarnessAgentLoopRecord)).all()

        sop_one.status = "queued"
        db.add(sop_one)
        db.commit()
        store.mark_running(sop_one)
        run = store.start_run(
            sop_one,
            requirement={"goal": "购买"},
            capability_snapshot={"available": []},
        )
        store.update_run_context(
            run,
            requirement={"goal": "继续购买", "step_id": "confirm"},
            capability_snapshot={"available": [{"name": "confirm_order"}]},
        )
        db.commit()
        assert run.agent_loop_id == sop_loop_one.id
        assert run.task_requirement_json["step_id"] == "confirm"
        assert len(db.exec(select(HarnessRunRecord)).all()) == 1

        store.finish_agent_loop_for_frame(
            sop_one,
            result_status="awaiting_user",
            checkpoint={"task_frame_id": sop_one.task_id},
            last_run_id=run.id,
        )
        db.commit()
        db.refresh(sop_loop_one)
        assert sop_loop_one.status == "suspended"

        store.finish_agent_loop_for_frame(
            sop_one,
            result_status="completed",
            checkpoint={"task_frame_id": sop_one.task_id},
            last_run_id=run.id,
        )
        db.commit()
        db.refresh(sop_loop_one)
        assert sop_loop_one.status == "completed"


def test_harness_agent_checkpoint_restores_transcript_across_activation(
    monkeypatch,
) -> None:
    payloads: list[dict[str, object]] = []
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "read_file",
                "arguments": {"path": "result.json"},
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已完成",
            },
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "新任务已完成",
            },
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            payloads.append(payload)
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    requirement = TaskRequirement(
        task_frame_id="task-checkpoint",
        kind="conversation",
        goal="读取结果",
        capability_manifest=CapabilityManifest(
            available=[
                CapabilityDescriptor(
                    capability_id="harness.read_file",
                    name="read_file",
                    kind="internal",
                )
            ]
        ),
    )
    agent = HarnessTaskAgent()
    first = agent.run(
        requirement,
        _model_config(),
        lambda _name, _arguments: {"success": True, "data": {"value": 1}},
        max_actions=1,
    )
    second = agent.run(
        requirement,
        _model_config(),
        lambda _name, _arguments: {"success": True},
        max_actions=1,
        checkpoint=first.loop_checkpoint,
    )
    next_requirement = requirement.model_copy(
        update={"task_frame_id": "task-checkpoint-next", "goal": "新任务"}
    )
    third = agent.run(
        next_requirement,
        _model_config(),
        lambda _name, _arguments: {"success": True},
        max_actions=1,
        checkpoint=second.loop_checkpoint,
    )

    assert first.status == "action_budget"
    assert second.status == "completed"
    assert third.status == "completed"
    assert len(payloads[1]["harness_transcript"]) == 2
    assert payloads[1]["harness_transcript"][1]["tool_name"] == "read_file"
    assert payloads[2]["harness_transcript"] == []
    assert payloads[2]["agent_loop_memory"]["recent_task_summaries"] == ["已完成"]


def test_turn_action_budget_defers_unstarted_frames_as_queued() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        db.add(session)
        db.commit()
        store = TaskFrameStore(db)
        rows = store.persist_plan(
            session,
            "turn-budget",
            TurnPlan(
                decision="answer_only",
                user_intent="处理两个任务",
                task_frames=[
                    PlannedTaskFrame(
                        task_id=f"task-{index}",
                        kind="conversation",
                        decision="answer_only",
                        requirements=[f"任务 {index}"],
                    )
                    for index in range(2)
                ],
            ),
        )

        store.defer_for_action_budget(rows[1:])
        db.commit()

        assert rows[0].status == "queued"
        assert rows[1].status == "queued"
        assert rows[1].result_json["status"] == "action_budget"
        assert rows[1].error_json["code"] == "TURN_ACTION_BUDGET_DEFERRED"


def test_dependent_followup_stays_queued_then_releases_with_parent_result() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        db.add(session)
        db.commit()
        store = TaskFrameStore(db)
        rows = store.persist_plan(
            session,
            "turn-refund-then-purchase",
            TurnPlan(
                decision="continue_active",
                user_intent="退款完成后购买 A3",
                task_frames=[
                    PlannedTaskFrame(
                        task_id="task-refund",
                        kind="sop",
                        decision="continue_active",
                        target_skill_id="refund",
                        requirements=["完成退款"],
                    ),
                    PlannedTaskFrame(
                        task_id="task-purchase-a3",
                        kind="sop",
                        decision="start_new_task",
                        target_skill_id="purchase",
                        requirements=["购买一个 A3"],
                        slot_hints={"product_id": "A3", "quantity": 1},
                        depends_on_task_ids=["task-refund"],
                    ),
                ],
            ),
        )
        refund, purchase = rows

        store.finish_frame(
            refund,
            status="awaiting_user",
            step_id="confirm",
            slots={"order_id": "ORDER-1"},
            result={
                "task_frame_id": refund.task_id,
                "status": "awaiting_user",
                "task_summary": "等待用户确认退款",
            },
        )
        store.defer_for_dependencies(purchase)
        store.project_session(session)
        db.commit()

        assert purchase.status == "queued"
        assert purchase.error_json == {"code": "DEPENDENCY_WAITING"}
        assert store.ready_dependency_frames(session) == []
        assert any(
            item["task_id"] == "task-purchase-a3" and item["status"] == "pending"
            for item in session.pending_tasks_json
        )

        store.finish_frame(
            refund,
            status="completed",
            step_id=None,
            slots={"order_id": "ORDER-1"},
            result={
                "task_frame_id": refund.task_id,
                "status": "completed",
                "task_summary": "订单 ORDER-1 退款完成",
                "slot_updates": {"refund_id": "REFUND-1"},
                "capability_results": [
                    {
                        "tool_name": "refund.submit",
                        "success": True,
                        "data": {"refund_id": "REFUND-1"},
                    }
                ],
            },
        )
        db.commit()

        released = store.ready_dependency_frames(session)

        assert [row.task_id for row in released] == ["task-purchase-a3"]
        assert store.dependencies_satisfied(purchase, [purchase]) is True
        assert store.dependency_results(purchase) == [
            {
                "task_frame_id": "task-refund",
                "status": "completed",
                "task_summary": "订单 ORDER-1 退款完成",
                "slot_updates": {"refund_id": "REFUND-1"},
                "capability_results": [
                    {
                        "tool_name": "refund.submit",
                        "success": True,
                        "data": {"refund_id": "REFUND-1"},
                    }
                ],
                "artifacts": [],
            }
        ]

        source_message = Message(
            id="turn-refund-then-purchase",
            tenant_id=session.tenant_id,
            session_id=session.id,
            role="user",
            content="退完帮我买一个 A3",
        )
        db.add(source_message)
        db.commit()
        restored = planned_frame_from_record(purchase)
        requirement = TaskRequestCompiler().compile(
            restored,
            session,
            None,
            CapabilityManifest(),
            prior_task_results=store.dependency_results(purchase),
            source_user_message=source_message.content,
        )

        assert requirement.source_user_message == "退完帮我买一个 A3"
        assert requirement.prior_task_results[0]["task_frame_id"] == ("task-refund")


def test_referenced_session_results_resolve_prior_capability_by_exact_slot_value() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        db.add(session)
        db.commit()
        purchase_invocation = HarnessInvocationRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            task_id="task-purchase-a1",
            run_id="run-purchase-a1",
            call_id="call-purchase-a1",
            tool_name="product.purchase",
            request_digest="digest-purchase-a1",
            status="completed",
            arguments_json={"product_id": "a1", "quantity": 1},
            result_json={"success": True, "data": {"order_id": "MOCK02063280C6"}},
            response_cache_json={
                "success": True,
                "data": {
                    "order_id": "MOCK02063280C6",
                    "product_id": "A1",
                    "display_name": "A1 标准商品",
                    "unit_price": 129,
                    "currency": "CNY",
                },
            },
            finished_at=utc_now(),
        )
        current = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-compare",
            task_id="task-compare-a3",
            kind="sop",
            status="queued",
            slots_json={
                "order_id": "MOCK02063280C6",
                "compare_product": "a3",
                "preferred_name": "hm",
            },
        )
        unrelated = HarnessInvocationRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            task_id="task-unrelated",
            run_id="run-unrelated",
            call_id="call-unrelated",
            tool_name="weather.lookup",
            request_digest="digest-unrelated",
            status="completed",
            response_cache_json={"success": True, "data": {"city": "Beijing"}},
            finished_at=utc_now(),
        )
        db.add(purchase_invocation)
        db.add(unrelated)
        db.add(current)
        db.commit()

        projected = TaskFrameStore(db).referenced_session_results(current)

        assert len(projected) == 1
        assert projected[0]["task_frame_id"] == "task-purchase-a1"
        assert projected[0]["reference_matches"] == ["MOCK02063280C6"]
        assert projected[0]["reference_source"] == "session_invocation"
        capability_result = projected[0]["capability_results"][0]
        assert capability_result["tool_name"] == "product.purchase"
        assert capability_result["result"]["data"]["product_id"] == "A1"
        assert capability_result["result"]["data"]["unit_price"] == 129


def test_ready_dependency_frames_repairs_legacy_dependency_block() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        parent = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-old",
            task_id="task-refund",
            kind="sop",
            status="completed",
            result_json={"status": "completed"},
        )
        child = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-old",
            task_id="task-purchase-a3",
            kind="sop",
            status="blocked",
            depends_on_json=[parent.task_id],
            error_json={"code": "DEPENDENCY_BLOCKED"},
        )
        db.add_all([session, parent, child])
        db.commit()

        released = TaskFrameStore(db).ready_dependency_frames(session)
        db.commit()

        assert [row.task_id for row in released] == [child.task_id]
        assert child.status == "queued"
        assert child.error_json == {}
        assert child.result_json == {}


def test_replanning_existing_followup_preserves_its_dependency() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        parent = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-original",
            task_id="task-refund",
            kind="sop",
            status="awaiting_user",
        )
        child = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-original",
            task_id="task-purchase-a3",
            kind="sop",
            status="queued",
            skill_id="purchase",
            depends_on_json=[parent.task_id],
        )
        db.add_all([session, parent, child])
        db.commit()

        records = TaskFrameStore(db).persist_plan(
            session,
            "turn-replanned",
            TurnPlan(
                decision="switch_to_pending",
                selected_task_id=child.task_id,
                task_frames=[
                    PlannedTaskFrame(
                        task_id=child.task_id,
                        kind="sop",
                        decision="switch_to_pending",
                        target_skill_id="purchase",
                        requirements=["购买一个 A3"],
                    )
                ],
            ),
        )

        assert [row.task_id for row in records] == [child.task_id]
        assert child.depends_on_json == [parent.task_id]
        assert TaskFrameStore(db).dependencies_satisfied(child, records) is False


def test_cancellation_closes_every_frame_and_running_run_from_source_turn() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        db.add(session)
        db.commit()
        store = TaskFrameStore(db)
        current_rows = store.persist_plan(
            session,
            "turn-current",
            TurnPlan(
                decision="answer_only",
                user_intent="本轮复合任务",
                task_frames=[
                    PlannedTaskFrame(
                        task_id="current-running",
                        kind="conversation",
                        decision="answer_only",
                        requirements=["运行中的任务"],
                    ),
                    PlannedTaskFrame(
                        task_id="current-queued",
                        kind="conversation",
                        decision="answer_only",
                        requirements=["尚未运行的任务"],
                    ),
                ],
            ),
        )
        store.mark_running(current_rows[0])
        running_run = store.start_run(
            current_rows[0],
            requirement={"goal": "运行中的任务"},
            capability_snapshot={"available": []},
        )
        other_row = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-other",
            task_id="other-queued",
            kind="conversation",
            status="queued",
        )
        db.add(other_row)
        db.commit()

        harness_engine = object.__new__(HarnessV2Engine)
        harness_engine.db = db
        harness_engine.store = store
        harness_engine.session = session
        harness_engine.current_source_turn_id = "turn-current"
        harness_engine.active_run_id = None
        harness_engine.active_frame_id = None
        harness_engine.active_frame_lease_owner = None
        harness_engine.active_frame_attempt_no = None
        harness_engine.mark_cancelled()

        db.refresh(running_run)
        db.refresh(other_row)
        assert [row.status for row in current_rows] == [
            "cancelled",
            "cancelled",
        ]
        assert running_run.status == "cancelled"
        assert other_row.status == "queued"


def test_latest_awaiting_conversation_takes_focus_without_losing_sop() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session(
            active_skill_id="refund",
            active_step_id="collect",
            slots_json={"order_id": "ORDER-1"},
        )
        now = utc_now()
        sop = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-focus",
            task_id="sop-task",
            kind="sop",
            status="queued",
            skill_id="refund",
            step_id="collect",
            slots_json={"order_id": "ORDER-1"},
            updated_at=now,
        )
        older = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-focus",
            task_id="conversation-old",
            kind="conversation",
            status="awaiting_user",
            requirements_json=["补充旧问题"],
            result_json={"reply_fragment": "旧问题"},
            updated_at=now - timedelta(seconds=1),
        )
        latest = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-focus",
            task_id="conversation-latest",
            kind="conversation",
            status="awaiting_user",
            requirements_json=["补充新问题"],
            task_requirement_json={"required_slots": ["answer"]},
            result_json={"reply_fragment": "请补充新问题"},
            updated_at=now,
        )
        db.add_all([session, sop, older, latest])
        db.commit()

        harness_engine = object.__new__(HarnessV2Engine)
        harness_engine.db = db
        harness_engine.store = TaskFrameStore(db)
        harness_engine.owner = object()
        harness_engine._restore_visible_active_frame(
            session,
            [sop, older, latest],
            {
                "active_skill_id": "refund",
                "active_step_id": "collect",
                "slots_json": {"order_id": "ORDER-1"},
            },
        )
        harness_engine.store.project_session(session)
        db.commit()

        assert session.active_skill_id is None
        assert session.awaiting_input_json["task_id"] == "conversation-latest"
        assert session.awaiting_input_json["expected_fields"] == ["answer"]
        assert (
            session.context_state_json["harness_v2"]["active_task_frame_id"]
            == "conversation-latest"
        )
        assert [item["task_id"] for item in session.pending_tasks_json] == ["sop-task"]


def test_frame_and_run_completion_are_fenced_by_current_lease() -> None:
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        row = HarnessTaskFrameRecord(
            tenant_id=session.tenant_id,
            session_id=session.id,
            source_turn_id="turn-fence",
            task_id="task-fence",
            kind="conversation",
            status="queued",
        )
        db.add_all([session, row])
        db.commit()
        store = TaskFrameStore(db)
        store.mark_running(row)
        run = store.start_run(
            row,
            requirement={"goal": "测试 fencing"},
            capability_snapshot={"available": []},
        )
        db.commit()
        db.refresh(row)
        db.refresh(run)
        stale_frame = HarnessTaskFrameRecord(**row.model_dump())
        stale_run = HarnessRunRecord(**run.model_dump())

        row.lease_owner = "new-frame-owner"
        row.attempt_no += 1
        row.state_version += 1
        run.lease_owner = "new-run-owner"
        run.attempt_no += 1
        db.add_all([row, run])
        db.commit()

        with pytest.raises(TaskFrameClaimConflict):
            store.save_requirement(stale_frame, {"goal": "stale"})
        with pytest.raises(TaskFrameClaimConflict):
            store.finish_frame(
                stale_frame,
                status="completed",
                step_id=None,
                slots={},
                result={"status": "completed"},
            )
        with pytest.raises(TaskFrameClaimConflict):
            store.finish_run(
                stale_run,
                status="completed",
                action_count=1,
                result={"status": "completed"},
            )

        db.refresh(row)
        db.refresh(run)
        assert row.status == "running"
        assert row.lease_owner == "new-frame-owner"
        assert run.status == "running"
        assert run.lease_owner == "new-run-owner"

        interrupted_engine = object.__new__(HarnessV2Engine)
        interrupted_engine.db = db
        interrupted_engine.store = store
        interrupted_engine.session = session
        interrupted_engine.current_source_turn_id = "turn-fence"
        interrupted_engine.active_run_id = run.id
        interrupted_engine.active_frame_id = row.id
        interrupted_engine.active_frame_lease_owner = stale_frame.lease_owner
        interrupted_engine.active_frame_attempt_no = stale_frame.attempt_no
        interrupted_engine.mark_interrupted("WORKER_CRASHED", "stale worker")

        db.refresh(row)
        db.refresh(run)
        assert row.status == "running"
        assert row.lease_owner == "new-frame-owner"
        assert run.status == "running"
        assert run.lease_owner == "new-run-owner"


def _test_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def test_activate_frame_records_skill_call_events_for_stats() -> None:
    """新发起/恢复的 SOP TaskFrame 要落 skill_started/skill_resumed 事件。

    SOP 调用次数统计只认这两个事件(legacy 运行时移除后一度不再产生,
    管理端调用次数永远是 0)。continue_active 继续执行不计新调用。
    """

    class _StubRuntime:
        def __init__(self) -> None:
            self.restored: list[dict[str, object]] = []

        def restore_task_frame(self, session: ChatSession, frame: dict[str, object]) -> None:
            self.restored.append(frame)

    engine = _test_engine()
    with Session(engine) as db:
        db.add(Tenant(id="tenant-demo", name="Demo"))
        db.add(_chat_session())
        db.commit()

        stub_runtime = _StubRuntime()
        harness_engine = HarnessV2Engine.__new__(HarnessV2Engine)
        harness_engine.events = EventLog(db)
        harness_engine.owner = SimpleNamespace(runtime=stub_runtime)

        skill = _refund_skill()
        db.add(skill)
        db.commit()

        def _frame_record(decision: str) -> HarnessTaskFrameRecord:
            return HarnessTaskFrameRecord(
                tenant_id="tenant-demo",
                session_id="session-1",
                source_turn_id="turn-1",
                task_id=f"task-{decision}",
                kind="sop",
                decision=decision,
                status="queued",
                skill_id="refund",
                step_id="collect",
                sequence=1,
            )

        session = db.get(ChatSession, "session-1")

        # 新任务 → skill_started
        assert harness_engine._activate_frame(session, _frame_record("start_new_task"), [skill])
        # 恢复挂起任务 → skill_resumed
        assert harness_engine._activate_frame(session, _frame_record("switch_to_pending"), [skill])
        # 继续当前任务 → 不落事件
        assert harness_engine._activate_frame(session, _frame_record("continue_active"), [skill])
        # 非 SOP 帧 → 不落事件
        conversation = _frame_record("answer_only")
        conversation.kind = "conversation"
        assert harness_engine._activate_frame(session, conversation, [skill]) is None
        db.commit()

        events = db.exec(
            select(AgentEvent).where(
                AgentEvent.event_type.in_(["skill_started", "skill_resumed"])  # type: ignore[attr-defined]
            )
        ).all()
        by_task = {str(event.payload_json.get("task_frame_id")): event for event in events}
        assert set(by_task) == {"task-start_new_task", "task-switch_to_pending"}
        assert [(by_task[task].event_type, by_task[task].payload_json["to_skill_id"], by_task[task].payload_json["to_skill_version"]) for task in ("task-start_new_task", "task-switch_to_pending")] == [
            ("skill_started", "refund", "1.0.0"),
            ("skill_resumed", "refund", "1.0.0"),
        ]
        # 事件 payload 保持旧结构,统计读取方按 to_skill_id 计数
        assert by_task["task-start_new_task"].payload_json["from_skill_id"] is None
        # 每次激活都恢复了任务帧
        assert len(stub_runtime.restored) == 3


def _chat_session(**updates: object) -> ChatSession:
    values: dict[str, object] = {
        "id": "session-1",
        "tenant_id": "tenant-demo",
    }
    values.update(updates)
    return ChatSession(**values)


def _refund_skill() -> Skill:
    return Skill(
        id="skill-refund",
        tenant_id="tenant-demo",
        skill_id="refund",
        name="退款流程",
        status="published",
        content_json={
            "start_node_id": "collect",
            "goal": ["完成退款审核"],
            "nodes": [
                {
                    "node_id": "collect",
                    "name": "收集退款信息",
                    "instruction": "核对订单号并收集退款原因。",
                    "expected_user_info": ["order_id", "refund_reason"],
                }
            ],
            "edges": [
                {
                    "source_node_id": "collect",
                    "next_node_id": "review",
                    "condition": "slots_complete",
                }
            ],
        },
    )


def _scope_skill() -> Skill:
    return Skill(
        id="skill-scope",
        tenant_id="tenant-demo",
        skill_id="scope-demo",
        name="能力范围流程",
        status="published",
        content_json={
            "start_node_id": "first",
            "nodes": [
                {
                    "node_id": "first",
                    "name": "步骤一",
                    "capability_refs": {
                        "general_skill_ids": ["specific-first"],
                        "tool_ids": ["tool-first"],
                    },
                },
                {
                    "node_id": "second",
                    "name": "步骤二",
                    "capability_refs": {
                        "general_skill_ids": ["specific-second"],
                    },
                },
            ],
        },
    )


def _model_config() -> ModelConfig:
    return ModelConfig(
        id="model-test",
        tenant_id="tenant-demo",
        name="测试模型",
        api_key_encrypted="test",
        model="test-model",
    )


def test_agent_loop_transcript_compacts_old_tool_payloads_but_keeps_skill_instructions() -> None:
    transcript = [
        {
            "role": "tool",
            "tool_name": "general_skill.weather",
            "result": {"success": True, "data": {"package": "stale" * 600}},
        },
        {
            "role": "tool",
            "tool_name": "general_skill.weather",
            "result": {"success": True, "data": {"package": "rules" * 600}},
        },
        {
            "role": "assistant",
            "action": "tool",
            "tool_name": "read_file",
            "arguments": {"path": "large.txt"},
        },
        {
            "role": "tool",
            "tool_name": "read_file",
            "result": {
                "success": True,
                "data": {
                    "path": "large.txt",
                    "content": "x" * 20_000,
                    "sha256": "abc",
                    "next_offset": 20_000,
                    "continuation_token": "next",
                },
            },
        },
        *(
            {
                "role": "assistant",
                "action": "tool",
                "tool_name": "file_info",
                "arguments": {"path": f"file-{index}.txt"},
            }
            for index in range(7)
        ),
    ]

    projected = _transcript_for_model(transcript, keep_recent_entries=3)

    skill_entries = [
        item
        for item in projected
        if item.get("tool_name") == "general_skill.weather"
    ]
    assert len(skill_entries) == 1
    assert skill_entries[0]["result"]["data"]["package"].startswith("rules")
    old_read = next(item for item in projected if item.get("tool_name") == "read_file" and item.get("role") == "tool")
    assert "content" not in old_read["result"]["data"]
    assert old_read["result"]["data"]["continuation_token"] == "next"
    assert old_read["result"]["history_receipt"]["omitted_chars"] > 20_000


def test_direct_reply_answer_uses_module_prompt_path(monkeypatch) -> None:
    """防回归：_direct_reply_answer 必须读模块级 PROMPT_PATH。

    线上事故（2026-09-08）：误写成 ResponseGenerator.PROMPT_PATH（类上无此
    属性），直通每次 AttributeError 静默降级到标准路径，问候语耗时翻倍。
    """
    from app.core.engine import turn as harness_v2_engine
    from app.core.converse.response import PROMPT_PATH

    captured: dict[str, object] = {}

    class _FakeClient:
        def __init__(self, _config):
            pass

        def generate_text(self, system_prompt: str, payload: dict) -> str:
            captured["payload"] = payload
            return "  你好！很高兴见到你。  "

        def generate_text_stream(self, system_prompt: str, payload: dict):
            # _direct_reply_answer 现在与流式版本同源，替身需要提供流式入口。
            captured["payload"] = payload
            yield "  你好！很高兴见到你。  "

    monkeypatch.setattr("app.llm.LLMClient", _FakeClient)

    reply = harness_v2_engine._direct_reply_answer(
        "你好",
        persona_prompt=None,
        memory_context=[],
        conversation_context=None,
        answer_model_config=object(),
    )

    assert reply == "你好！很高兴见到你。"
    payload = captured["payload"]
    stage = payload["_agent_stage"]
    instructions = stage["instructions"]
    # 真实读到了 response_generator_prompt.md 的内容（而非异常占位）
    assert isinstance(instructions, str) and len(instructions) > 100
    # stage_data 平铺在 payload 顶层（stage_protocol.stage_payload 的约定）
    assert "execution_directive" in payload
    assert PROMPT_PATH.name in ("response_generator_prompt.md",)


def test_capability_intro_direct_answer_injects_summary(monkeypatch) -> None:
    from app.core.engine import turn as harness_v2_engine

    captured: dict[str, object] = {}

    class _FakeClient:
        def __init__(self, _config):
            pass

        def generate_text(self, system_prompt: str, payload: dict) -> str:
            captured["payload"] = payload
            return "我可以帮您处理请假、报销等事务。"

        def generate_text_stream(self, system_prompt: str, payload: dict):
            # _direct_reply_answer 现在与流式版本同源，替身需要提供流式入口。
            captured["payload"] = payload
            yield "我可以帮您处理请假、报销等事务。"

    monkeypatch.setattr("app.llm.LLMClient", _FakeClient)

    reply = harness_v2_engine._direct_reply_answer(
        "你能做什么",
        persona_prompt="你是 IT 服务台员工小福。",
        memory_context=[],
        conversation_context=None,
        answer_model_config=object(),
        capability_summary="- [技能] leave_skill：处理请假申请",
    )

    assert reply == "我可以帮您处理请假、报销等事务。"
    payload = captured["payload"]
    # stage_data 平铺在 payload 顶层（stage_protocol.stage_payload 的约定）
    assert payload["capability_summary"] == "- [技能] leave_skill：处理请假申请"
    assert "能力介绍" in payload["execution_directive"]
    assert payload["employee_identity"] == "你是 IT 服务台员工小福。"


def test_harness_agent_limits_web_searches_per_task(monkeypatch) -> None:
    """互联网检索有每任务上限，超出的调用不再真正执行。

    现场故障（2026-11-30）：一次法规核查里 `web_search` 被连续调用 16 次，把
    `agent_loop_max_actions` 耗尽，最后只能回一句「未检索到可逐字引用的原文」。
    单次 `web_search` 内部已跨引擎降级，反复换词只会在原地打转。
    """
    from app.core.engine.step_defs import MAX_SUCCESSFUL_WEB_SEARCHES_PER_TASK

    limit = MAX_SUCCESSFUL_WEB_SEARCHES_PER_TASK
    # 故意多要 1 次：第 limit+1 次必须被拦下，且不能真的打到检索函数。
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "web_search",
                "arguments": {"query": f"单用途商业预付卡管理办法 第{n}版"},
            }
            for n in range(limit + 1)
        ]
        + [
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "未检索到可逐字引用的原文。",
                "task_summary": "检索预算用尽，如实说明。",
            }
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, object]
        ) -> dict[str, object]:
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    executed: list[str] = []

    def invoke_tool(_name: str, arguments: dict[str, object]) -> dict[str, object]:
        executed.append(str(arguments["query"]))
        return {
            "success": True,
            "data": {"query": str(arguments["query"]), "results": []},
        }

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-web-search-budget",
            kind="conversation",
            goal="核查储值卡业务风险",
            capability_manifest=CapabilityManifest(
                available=[
                    CapabilityDescriptor(
                        capability_id="web.search",
                        name="web_search",
                        kind="tool",
                    )
                ]
            ),
        ),
        _model_config(),
        invoke_tool,
        max_actions=limit + 3,
    )

    # 真正执行的次数不超过上限：被拦下的那次不应该打到 invoke_tool。
    assert len(executed) == limit
    # 第 limit+1 次调用在能力结果里留下明确的预算耗尽错误。
    budget_errors = [
        item
        for item in result.capability_results
        if isinstance(item.get("error"), dict)
        and item["error"].get("code") == "WEB_SEARCH_BUDGET_EXHAUSTED"
    ]
    assert len(budget_errors) == 1
    assert budget_errors[0]["success"] is False
    # 拦截后模型仍能正常收尾，不会卡在死循环里。
    assert result.status == "completed"


def test_web_search_budget_exhaustion_injects_deliver_now_guidance(monkeypatch) -> None:
    """检索额度用尽后必须立刻给出「去交付」的指令。

    现场故障（2026-11-30 18:09）：开着互联网检索的那次运行，6 次 web_search
    只拿到 50~140 字的摘要，模型于是**跳过了全部产出步骤**——既没写
    risk_report.json，也没跑 generate_report.py，更没有 publish_artifact，
    却在正文里写「已生成《风险描述核查报告.docx》」。harness_artifacts 为空，
    用户侧看到的界面就是「没有产物可下载」。

    同一段描述、关掉检索的那次则一步不落地产出了 4163 字节的 docx。
    差别只在「检索结果不理想」——模型把「查证不完美」误解成了「不配交付」。
    这条断言锁住语义：检索质量与是否交付是两件事。
    """

    limit = MAX_SUCCESSFUL_WEB_SEARCHES_PER_TASK
    actions = iter(
        [
            {
                "action": "tool",
                "tool_name": "web_search",
                "arguments": {"query": f"单用途商业预付卡管理办法 第{n}版"},
            }
            for n in range(limit)
        ]
        + [
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "已基于检索结果产出报告。",
                "task_summary": "检索完毕并交付。",
            }
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    requirement = TaskRequirement(
        task_frame_id="task-web-search-deliver",
        kind="conversation",
        goal="核查储值卡业务风险并产出报告",
        capability_manifest=CapabilityManifest(
            available=[
                CapabilityDescriptor(
                    capability_id="web.search",
                    name="web_search",
                    kind="tool",
                )
            ]
        ),
    )

    HarnessTaskAgent().run(
        requirement,
        _model_config(),
        lambda _name, arguments: {
            "success": True,
            "data": {"query": str(arguments["query"]), "chunks": []},
        },
        max_actions=limit + 2,
    )

    # 额度用尽后，requirement 上必须挂上「立刻交付」的指令。
    assert WEB_SEARCH_DELIVER_NOW_GUIDANCE in requirement.requirements


def test_web_search_deliver_guidance_absent_before_budget_exhausted(monkeypatch) -> None:
    """没检索过就不该塞「检索用完了」的提示。

    这条防止一个低级但致命的错误：把提示无条件写进 requirements，模型在
    根本没检索的任务上也会看到「检索已使用完毕」，从而被误导跳过常规流程。
    """

    actions = iter(
        [
            {
                "action": "finish",
                "status": "completed",
                "reply_fragment": "直接回答，未检索。",
                "task_summary": "未使用检索。",
            }
        ]
    )

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig):
            pass

        def generate_json(
            self, _system_prompt: str, payload: dict[str, object]
        ) -> dict[str, object]:
            return next(actions)

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    requirement = TaskRequirement(
        task_frame_id="task-no-web-search",
        kind="conversation",
        goal="随便聊聊",
        capability_manifest=CapabilityManifest(
            available=[
                CapabilityDescriptor(
                    capability_id="web.search",
                    name="web_search",
                    kind="tool",
                )
            ]
        ),
    )

    HarnessTaskAgent().run(
        requirement,
        _model_config(),
        lambda _name, _arguments: {"success": True, "data": {}},
        max_actions=4,
    )

    assert WEB_SEARCH_DELIVER_NOW_GUIDANCE not in requirement.requirements


def test_read_published_deliverable_extracts_docx_text(
    tmp_path,
    monkeypatch,
) -> None:
    """历史交付物是 .docx 时必须直接抽正文，不能报 UNSUPPORTED_ENCODING。

    现场故障（2026-12-01）：模型对历史 .docx 调 read_published_deliverable，
    内部按 UTF-8 读 → ``UNSUPPORTED_ENCODING``；再调 extract_document_text
    → ``NOT_FOUND``（那个工具只认当前 TaskFrame 的工作区）。两次失败、
    两个决策轮，最后仍然没读到内容。
    """

    from docx import Document

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    engine = _test_engine()
    with Session(engine) as db:
        session = _chat_session()
        db.add(session)
        db.add(
            HarnessTaskFrameRecord(
                tenant_id="tenant-demo",
                session_id=session.id,
                source_turn_id="turn-previous",
                task_id="task-previous",
            )
        )
        workspace = harness_task_workspace_path(
            tenant_id="tenant-demo",
            session_id=session.id,
            task_frame_id="task-previous",
            db=db,
        )
        workspace.mkdir(parents=True, exist_ok=True)
        document = Document()
        document.add_heading("风险描述核查报告", level=1)
        document.add_paragraph("原文描述：储值金额人民币 30,000 元。")
        document.add_paragraph("风险说明：单用途预付卡余额不得超过 5,000 元。")
        target = workspace / "风险描述核查报告.docx"
        document.save(target)
        raw = target.read_bytes()
        db.add(
            Message(
                tenant_id="tenant-demo",
                session_id=session.id,
                role="assistant",
                content="已生成核查报告。",
                metadata_json={
                    "harness_artifacts": [
                        {
                            "type": "workspace_file",
                            "task_frame_id": "task-previous",
                            "path": "风险描述核查报告.docx",
                            "display_name": "风险描述核查报告.docx",
                            "size": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    ]
                },
            )
        )
        db.commit()

        manifest = CapabilityManifestBuilder(db).build("tenant-demo", None, None, None)
        invoker = HarnessCapabilityInvoker(
            db,
            tenant_id="tenant-demo",
            session=session,
            task_frame_id="task-current",
            model_config=_model_config(),
            manifest=manifest,
            active_skill=None,
            active_step_id=None,
            agent_id=None,
        )
        read = invoker.invoke(
            "read_published_deliverable",
            {
                "task_frame_id": "task-previous",
                "path": "风险描述核查报告.docx",
            },
        )
        metadata = invoker.invoke(
            "read_published_deliverable",
            {"task_frame_id": "task-previous"},
        )

    assert read["success"] is True, read
    assert read["data"]["format"] == "docx"
    assert "单用途预付卡余额不得超过 5,000 元" in read["data"]["content"]
    assert read["data"]["truncated"] is False
    # 只给 task_frame_id 时回元信息，并说明该怎么读
    assert metadata["success"] is True, metadata
    assert metadata["data"]["is_binary_document"] is True
    assert metadata["data"]["path"] == "风险描述核查报告.docx"
    assert "read_published_deliverable" in metadata["data"]["read_hint"]


def test_extract_document_text_points_at_published_deliverable_on_miss(
    tmp_path,
    monkeypatch,
) -> None:
    """extract_document_text 找不到文件时要指向 read_published_deliverable。

    裸 ``NOT_FOUND`` 会让模型以为文件丢了，转去换别的工具重试；错误信息里
    直接给出正确入口可以省掉那一轮。
    """

    from app.harness import (
        HarnessExecutor,
        HarnessLimits,
        HarnessToolCall,
        HarnessToolContext,
        build_file_tool_registry,
    )

    monkeypatch.setenv("ULTRARAG_DATA_DIR", str(tmp_path / "data"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    context = HarnessToolContext(
        run_id="hrun-test",
        task_frame_id="task-current",
        tenant_id="tenant-demo",
        workspace_root=workspace.resolve(),
        limits=HarnessLimits(),
    )
    executor = HarnessExecutor(build_file_tool_registry())
    result = executor.execute(
        context,
        HarnessToolCall(
            call_id="hcall-test",
            name="extract_document_text",
            arguments={"path": "风险描述核查报告.docx"},
        ),
    )

    assert result.success is False
    assert result.error is not None
    assert result.error.code == "NOT_FOUND"
    assert "read_published_deliverable" in result.error.message


def test_harness_own_error_is_retryable_not_locked_as_model_mistake() -> None:
    """Harness 自身的未预期异常不能被记成「模型动作不可重试」。

    现场故障（2026-12-01）：一次 ``NameError``（我自己写的代码漏了 import）被
    记成 ``retryable=False``，agent loop 据此把「工具+参数」拉黑；模型再提交
    同一命令时直接吃 ``NON_RETRYABLE_ACTION_REPEATED``、完全不执行，只能反复
    撞墙到轮次耗尽。平台缺陷必须可重试，否则一次 bug 会把整轮任务钉死。
    """

    from app.core.engine.step_support import _is_non_retryable_failure
    from app.core.engine.invoke_support import _failure_was_not_sent

    harness_error = {
        "success": False,
        "error": {
            "code": "HARNESS_TOOL_ERROR",
            "message": "name 'shlex' is not defined",
            "retryable": True,
        },
    }
    assert _is_non_retryable_failure(harness_error) is False
    # 进程内异常没有产生外部副作用，不应占住 logical_action_key
    assert _failure_was_not_sent(harness_error) is True


class _CapabilityHost:
    """最小宿主：只提供 ``_fetch_page`` / ``_persist_skill_input`` 用到的属性。"""

    def __init__(self, workspace) -> None:
        self.workspace_root = workspace
        self._page_cache: dict[str, dict] = {}
        self.traces: list[tuple[str, dict]] = []

    def _emit_trace(self, event: str, payload: dict) -> None:
        self.traces.append((event, payload))

    def _accumulate_fetched_source(self, *, url: str, title: str, text: str):
        """原文池由真实宿主写；这里只关心 fetch 缓存，不落盘。"""
        return None


def test_fetch_page_reuses_identical_call_within_one_run(monkeypatch, tmp_path) -> None:
    """同一 run 内完全相同的抓取不再发第二次请求。

    现场记录（2026-12-03）：模型连着两次用**逐字节相同**的参数抓同一个
    gov.cn 页面，第二次出现在 1.5s 之后。多花的不是那 46ms 的网络时间，
    而是一个模型决策轮次，外加把 5000 字正文又塞进 transcript 一遍——
    此后每一次决策都要重读它。
    """

    from app.core.engine import invoke_introspect as module
    from app.web_search.page import PageContent

    calls: list[tuple[str, int]] = []

    def fake_fetch(url: str, *, max_chars: int) -> PageContent:
        calls.append((url, max_chars))
        return PageContent(
            url=url,
            final_url=url,
            title="单用途商业预付卡管理办法（试行）",
            text="第一条 为加强管理……\n第七条 发卡企业应在开展业务之日起30日内办理备案。",
            truncated=False,
            total_chars=64,
            content_type="text/html",
            elapsed_ms=12,
        )

    monkeypatch.setattr(module, "fetch_page", fake_fetch)
    host = _CapabilityHost(tmp_path)

    first = module._CapabilityInfoMixin._fetch_page(host, {"url": "https://a.gov.cn/x", "max_chars": 5000})
    second = module._CapabilityInfoMixin._fetch_page(host, {"url": "https://a.gov.cn/x", "max_chars": 5000})

    assert first["success"] is True and second["success"] is True
    # 只真正请求了一次
    assert calls == [("https://a.gov.cn/x", 5000)]
    assert second["data"]["cache_hit"] is True
    assert "不要再抓第二遍" in second["data"]["notice"]
    assert second["data"]["text"] == first["data"]["text"]
    # 复用的是副本：改返回值不能污染缓存
    second["data"]["text"] = "被调用方改掉"
    third = module._CapabilityInfoMixin._fetch_page(host, {"url": "https://a.gov.cn/x", "max_chars": 5000})
    assert third["data"]["text"].startswith("第一条")
    assert len(calls) == 1

    # 换了 max_chars 就是另一次抓取，不能命中缓存
    module._CapabilityInfoMixin._fetch_page(host, {"url": "https://a.gov.cn/x", "max_chars": 8000})
    assert calls == [("https://a.gov.cn/x", 5000), ("https://a.gov.cn/x", 8000)]


def test_fetch_page_failures_are_not_cached(monkeypatch, tmp_path) -> None:
    """抓取失败是瞬时的，缓存下来等于替模型放弃重试机会。"""

    from app.core.engine import invoke_introspect as module
    from app.web_search.page import PageFetchError

    calls: list[str] = []

    def flaky_fetch(url: str, *, max_chars: int):
        calls.append(url)
        raise PageFetchError("PAGE_HTTP_ERROR", "页面已迁移", retryable=True)

    monkeypatch.setattr(module, "fetch_page", flaky_fetch)
    host = _CapabilityHost(tmp_path)

    first = module._CapabilityInfoMixin._fetch_page(host, {"url": "https://a.gov.cn/x", "max_chars": 5000})
    second = module._CapabilityInfoMixin._fetch_page(host, {"url": "https://a.gov.cn/x", "max_chars": 5000})

    assert first["success"] is False and second["success"] is False
    assert calls == ["https://a.gov.cn/x", "https://a.gov.cn/x"]


def test_skill_input_is_persisted_for_the_report_script(tmp_path) -> None:
    """平台把技能入参原文落盘，模型的 ``write_file`` 就不必再复述一遍。

    现场记录（2026-12-03）：一份 2190 字的呈批件，光是让模型把原文逐字
    抄进 JSON 的 ``source_text``，``write_file`` 的决策间隙就从 8s 涨到
    24s，整轮 37.6s 里 64% 花在重抄平台已有的文本上。
    """

    from app.core.engine.invoke_support import _SKILL_INPUT_RELATIVE_PATH
    from app.core.engine.invoke_tools import _ToolPackageMixin

    host = _CapabilityHost(tmp_path)
    query = "尊敬的领导：\n为迎接三周年庆，现申请上线臻享会员储值卡政策。\n以上妥否，请批示。"

    relative = _ToolPackageMixin._persist_skill_input(host, query)

    assert relative == _SKILL_INPUT_RELATIVE_PATH
    written = (tmp_path / _SKILL_INPUT_RELATIVE_PATH).read_text(encoding="utf-8")
    # 逐字落盘，不做 strip / 合并段落：报告要原样呈现给用户核对
    assert written == query
    # 再写一次覆盖旧内容，不会追加出两份
    _ToolPackageMixin._persist_skill_input(host, "第二次的原文")
    assert (tmp_path / _SKILL_INPUT_RELATIVE_PATH).read_text(encoding="utf-8") == "第二次的原文"
