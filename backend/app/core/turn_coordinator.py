from __future__ import annotations

from staffdeck_harness.sop.results import (
    step_result as _step_result,
    enforce_required_slots as _enforce_required_slots,  # noqa: F401 compatibility export
    append_session_handoff_artifact as _append_session_handoff_artifact,  # noqa: F401
)

import hashlib
import json
import logging
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.core.cancellation import is_chat_turn_cancelled
from app.core.capability_discovery import project_capability_manifest
from app.core.capability_manifest import CapabilityManifestBuilder
from app.core.harness_agent import (
    HarnessExecutionCancelled,
    HarnessExecutionFenced,
)
from app.core.harness_attachments import (
    materialize_task_attachments,
    validated_task_image_payloads,
)
from app.core.published_deliverables import list_published_deliverables
from app.core.harness_session_lease import (
    HarnessSessionLeaseLost,
    HarnessSessionLeaseStore,
    HarnessSessionLeaseToken,
)
from app.core.harness_session_lock import (
    acquire_harness_session,
    release_harness_session,
)
from app.core.harness_turn_store import HarnessTurnConflict, HarnessTurnStore
from app.core.slash_commands import (
    SlashCommandError,
    SlashCommandSelection,
    build_slash_turn_plan,
    force_capability_for_requirement,
    parse_slash_command,
    resolve_capability,
    slash_command_message,
)
from app.core.slot_hydration_policy import SlotHydrationPolicy
from app.core.task_frame_store import (
    TaskFrameClaimConflict,
    TaskFrameStore,
    planned_frame_from_record,
)
from app.core.task_request_compiler import (
    TaskExecutionResult,
    TaskRequestCompiler,
)
from app.core.turn_planner import turn_plan_router_decision
from app.db.models import (
    ChatSession,
    ExternalBusinessTask,
    HarnessRunRecord,
    HarnessTaskFrameRecord,
    HarnessTurnRecord,
    Message,
    Skill,
    Team,
)
from app.knowledge.citations import compact_knowledge_citation_labels, normalize_knowledge_citations, knowledge_citation_identity
from app.memory.service import memory_read
from app.session.helpers import public_session
from app.session.session_schema import (
    ChatTurnRequest,
    ChatTurnResponse,
    StepAgentResult,
    TurnPlan,
)
from app.skills.nesting import discoverable_sops, expand_visible_sops
from staffdeck_harness.public_output import assistant_output, execution_failure

logger = logging.getLogger(__name__)

# Session, turn and TaskFrame leases last 900 s. A single engine step can block
# far longer than that (for example an A2A Codex call), so the execution renews
# them from the engine thread's cancellation poll well inside the lease window.
EXECUTION_LEASE_HEARTBEAT_SECONDS = 60.0


class _ExecutionLeaseHeartbeat:
    """Cancellation check that also keeps the execution's leases alive.

    The Harness engine polls ``is_cancelled`` on the coordinator's own thread
    (about every 0.25 s) while a step runs, including while it waits on a tool.
    Renewing here reuses the coordinator's DB session safely without a second
    thread. Once another worker has fenced the leases, the check keeps
    returning True so the engine stops and no further tools are called.
    """

    def __init__(
        self,
        renew: Callable[[], None],
        is_cancelled: Callable[[], bool],
        *,
        interval_seconds: float = EXECUTION_LEASE_HEARTBEAT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._renew = renew
        self._is_cancelled = is_cancelled
        self._interval_seconds = interval_seconds
        self._clock = clock
        self._last_renewed = clock()
        self.fenced: HarnessExecutionFenced | None = None

    def __call__(self) -> bool:
        if self.fenced is not None:
            return True
        now = self._clock()
        if now - self._last_renewed >= self._interval_seconds:
            self._last_renewed = now
            try:
                self._renew()
            except HarnessExecutionFenced as exc:
                self.fenced = exc
                logger.warning("Harness 执行租约已被接管，停止执行: %s", exc)
                return True
            except Exception:
                # A transient DB error (for example SQLite busy) retries next interval.
                logger.exception("Harness 执行租约续期失败，将在下个周期重试")
        return self._is_cancelled()

    def raise_if_fenced(self) -> None:
        if self.fenced is not None:
            raise HarnessExecutionFenced(str(self.fenced)) from self.fenced


def _turn_skill_projection(
    source_skills: list[Skill],
    *,
    interaction_mode: str,
) -> tuple[list[Skill], list[Skill]]:
    """Project executable and routable SOPs for every supported turn mode.

    Team TL conversations already own a dedicated session, so hiding the
    leader's SOPs here would only disable valid work; it is not required for
    state isolation.
    """

    _ = interaction_mode
    skills = expand_visible_sops(source_skills)
    return skills, discoverable_sops(skills)


def _turn_planner_message(
    request: ChatTurnRequest,
) -> str:
    """Keep server-only execution context out of Planner task requirements."""

    return request.message


def _apply_forced_sop_snapshot(
    source_skills: list[Skill],
    forced_sop_id: str | None,
    snapshot: dict[str, Any] | None,
) -> list[Skill]:
    """Replace one currently accessible SOP with its immutable scheduled snapshot."""

    target = str(forced_sop_id or "").strip()
    if not target or not snapshot:
        return source_skills
    if str(snapshot.get("skill_id") or "").strip() != target:
        raise SlashCommandError(
            "FORCED_SOP_SNAPSHOT_INVALID",
            "定时任务保存的 SOP 快照与指定 SOP 不一致。",
        )
    content = snapshot.get("content_json")
    if not isinstance(content, dict):
        raise SlashCommandError(
            "FORCED_SOP_SNAPSHOT_INVALID",
            "定时任务保存的 SOP 快照内容无效。",
        )
    current = next((skill for skill in source_skills if skill.skill_id == target), None)
    if current is None:
        # Keep the normal capability-access error from resolve_sop. A historical
        # snapshot must never resurrect an SOP that is no longer bound/visible.
        return source_skills
    pinned = Skill(
        id=current.id,
        tenant_id=current.tenant_id,
        skill_id=current.skill_id,
        version=str(snapshot.get("version") or current.version),
        name=str(snapshot.get("name") or current.name),
        business_domain=(
            str(snapshot.get("business_domain"))
            if snapshot.get("business_domain") is not None
            else current.business_domain
        ),
        description=(
            str(snapshot.get("description"))
            if snapshot.get("description") is not None
            else current.description
        ),
        content_json=deepcopy(content),
        status="published",
        created_at=current.created_at,
        updated_at=current.updated_at,
    )
    if hasattr(current, "agent_branch_meta"):
        object.__setattr__(pinned, "agent_branch_meta", getattr(current, "agent_branch_meta"))
    return [pinned if skill.skill_id == target else skill for skill in source_skills]


def _turn_slash_selection(request: ChatTurnRequest) -> SlashCommandSelection | None:
    """Resolve user slash commands and server-pinned scheduled SOPs uniformly."""

    selection = parse_slash_command(request.message)
    forced_sop_id = str(request.forced_sop_id or "").strip()
    if forced_sop_id:
        if selection is not None:
            raise SlashCommandError(
                "FORCED_SOP_COMMAND_CONFLICT",
                "内部指定的 SOP 不能与用户斜杠指令同时使用。",
            )
        return SlashCommandSelection(
            kind="sop",
            target=forced_sop_id,
            prompt=request.message,
            raw=f"/sop {forced_sop_id}",
        )
    if selection and request.interaction_mode == "scheduled_task":
        raise SlashCommandError(
            "SLASH_COMMAND_MODE_CONFLICT",
            "定时任务执行不能从任务文本解析斜杠指令，请使用结构化 SOP 选择。",
        )
    return selection


class TurnCoordinator:
    """Engine-neutral outer orchestration. Model phases are injected collaborators.

    The AgentLoop compatibility owner supplies existing domain services, but model/memory
    collaborators are owned by this coordinator and never monkey-patched onto that owner.
    """

    def __init__(self, owner: Any, *, services: Any = None) -> None:
        from app.core.turn_services import TurnServices

        self.services = services or TurnServices.from_agent_loop(owner)
        self.owner = owner
        self.db = owner.db
        self.events = owner.events
        self.memory = getattr(owner, "memory", None)
        self.capture_memory = getattr(owner, "_enqueue_memory_capture", None)
        self._legacy_capture = self.capture_memory
        self.response_generator = getattr(owner, "response_generator", None)
        from staffdeck_harness.modules.registry import peek_registry

        self.registry = peek_registry()
        from staffdeck_harness.sop.contracts import SopDependencies
        from staffdeck_harness.sop.host import SopHost

        self.sop = SopHost(SopDependencies(
            self.events, self.services.create_human_handoff_request,
        ), self.registry)
        self.planner = None  # the runtime supplies model execution; policies remain reusable
        self.compiler = TaskRequestCompiler()
        self.manifests = CapabilityManifestBuilder(self.db)
        self.task_agent = None  # supplied by the selected runtime engine, never a legacy default
        self.store = TaskFrameStore(self.db)
        self.turn_store = HarnessTurnStore(self.db)
        self.session_leases = HarnessSessionLeaseStore(self.db)
        self.turn_record: HarnessTurnRecord | None = None
        self.session_lease: HarnessSessionLeaseToken | None = None
        self.user_message_id: str | None = None
        self.current_source_turn_id: str | None = None
        self.session: ChatSession | None = None
        self.active_frame_id: str | None = None
        self.active_frame_lease_owner: str | None = None
        self.active_frame_attempt_no: int | None = None
        self.active_run_id: str | None = None
        self.slash_command: SlashCommandSelection | None = None
        self._session_lock: Any | None = None
        self._session_lock_id: str | None = None

    def _prepare_modules(self, request: ChatTurnRequest, session: ChatSession) -> None:
        if self.registry is None:
            return
        from staffdeck_harness.memory import (
            ProviderMemoryFacade,
            resolve_memory_provider,
            memory_config,
        )
        from staffdeck_harness.composition.compiler import CompositionCompiler
        from staffdeck_harness.composition.sources import resolve_staff, source_context
        from staffdeck_harness.security.profile import get_profile, Guard

        profile = getattr(self, "profile", None) or get_profile()
        snapshot = getattr(self, "snapshot", None)
        context = getattr(self, "security_context", None)
        if snapshot is None or context is None:
            staff, context = resolve_staff(self.registry, self.db,
                source_context(request, session_id=session.id, staff_id=session.agent_id), profile)
            snapshot = CompositionCompiler().compile(staff, generation=self.registry.generation, strict=False)
            self.snapshot, self.security_context = snapshot, context
            self.staff_composition = staff
        self.sop.bind_security(Guard("sop.runtime", profile), context)
        from staffdeck_harness.composition.sources import resolve_source
        from staffdeck_harness.contracts.manifest import SlotName
        sop_source = resolve_source(self.registry, SlotName.SOP_SOURCE, self.db)
        source_ctx = source_context(request, session_id=session.id, staff_id=session.agent_id)
        self.sop.bind_definitions(tuple(s for s in self.staff_composition.sops if snapshot.sop(s.skill_id)), request.tenant_id,
                                 reference_resolver=lambda sop_id: sop_source.reference(source_ctx, sop_id))
        provider = resolve_memory_provider(
            registry=self.registry, snapshot=snapshot, sop_id=session.active_skill_id
        )
        facade = ProviderMemoryFacade(
            self.db,
            provider,
            profile=profile,
            config=memory_config(self.registry, snapshot, session.active_skill_id),
            registry=self.registry,
            source_context=source_ctx,
        )
        self.memory = facade
        if callable(self.capture_memory):
            self.capture_memory = facade.bind_capture(self.events, self._legacy_capture)

    def _team_provider(self):
        from staffdeck_harness.contracts.manifest import SlotName
        from staffdeck_harness.modules.kernel import TeamProviderModule

        if self.registry is None:
            return TeamProviderModule()
        candidates = self.registry.selected(SlotName.STAFF_TEAM, getattr(self, "snapshot", None))
        if len(candidates) != 1:
            raise RuntimeError("团队协作模块未启用或存在多个未明确绑定的实现")
        from staffdeck_harness.runtime.team_host import TeamHost

        return TeamHost(candidates[0].provider)

    def run(self, request: ChatTurnRequest) -> ChatTurnResponse:
        if self.registry is None:
            return self._run(request)
        from staffdeck_harness.runtime.ingress import accept

        with self.registry.turn_lease():
            try:
                return self._run(accept(self.registry, request))
            finally:
                from staffdeck_harness.runtime.execution import end
                end(self)

    # Built-in turn_stopping handlers that are no-ops without an active SOP execution slice.
    _SOP_ONLY_SUPERVISORS = frozenset({"sop.output_supervisor", "handoff.detect"})

    def supervision_required(self, skill) -> bool:
        """Must the final reply be buffered until output supervision has seen it?

        Only when a turn_stopping hook exists that can actually refuse or rewrite it: any hook
        while an SOP is active, or a non-built-in hook in ordinary conversation. Otherwise the
        reply streams to the client as it is generated, exactly as before the module runtime
        existed. ``supervise_reply`` still runs afterwards (it is a passthrough in that case).
        """

        if self.registry is None or getattr(self, "snapshot", None) is None:
            return False
        from staffdeck_harness.composition.compiler import compile_hooks

        sop_id = skill.skill_id if skill else None
        plan = compile_hooks(self.registry.hooks(self.snapshot, sop_id=sop_id))
        handlers = [c.handler for c in plan.order.get("turn_stopping", ())]
        if not handlers:
            return False
        if sop_id:
            return True
        return any(h not in self._SOP_ONLY_SUPERVISORS for h in handlers)

    def supervise_reply(self, request, session, reply: str, skill, step_result) -> str:
        if self.registry is None or getattr(self, "snapshot", None) is None:
            return reply
        from staffdeck_harness.composition.compiler import compile_hooks
        from staffdeck_harness.contracts.hooks import HookContext
        from staffdeck_harness.contracts.errors import ModuleSdkError
        from staffdeck_harness.interactions.pipeline_host import (
            InteractionPipelineHost,
            PipelineState,
        )

        sop_id = skill.skill_id if skill else None
        pipeline = InteractionPipelineHost(
            compile_hooks(self.registry.hooks(self.snapshot, sop_id=sop_id)),
            self.registry.hook_handlers(self.snapshot, sop_id=sop_id),
        )
        state = PipelineState(
            self.snapshot, session_slots=dict(session.slots_json or {}), active_sop_id=sop_id
        )
        ctx = HookContext(
            "turn_stopping",
            request.tenant_id,
            self.snapshot.staff_id,
            session.id,
            self.user_message_id or session.id,
            1,
            self.snapshot.snapshot_id,
            {"final_text": reply, "phase": "response"},
            generation=self.snapshot.generation,
        )
        decision = pipeline.run("turn_stopping", ctx, state)
        if decision.kind in {"deny", "steer"}:
            raise ModuleSdkError(
                decision.reason or "final output was refused by supervision", code="OUTPUT_DENIED"
            )
        if decision.replacement is not None:
            replacement = decision.replacement
            if not replacement.success or not isinstance(replacement.data, str):
                raise ModuleSdkError("invalid final output projection", code="OUTPUT_DENIED")
            reply = replacement.data
        if decision.handoff:
            self.services.create_human_handoff_request(
                request.tenant_id,
                session,
                skill,
                step_result.model_copy(
                    update={"handoff": True, "action": "handoff", "reply": reply}
                ),
            )
            return "已为你提交人工处理请求，请稍候，工作人员会尽快回复。"
        return reply

    def _run(self, request: ChatTurnRequest) -> ChatTurnResponse:
        if not str(request.client_turn_id or "").strip():
            # A server-issued turn still uses the same durable Store and recovery lifecycle.
            # Only caller-supplied ids provide cross-request replay semantics.
            from app.db.models import new_id
            request.client_turn_id = new_id("serverturn")
        session_request = _with_recoverable_first_session(request)
        if session_request.session_id:
            self._session_lock_id = session_request.session_id
            self._session_lock = acquire_harness_session(session_request.session_id)
        session = self._get_or_create_session(session_request)
        self.session = session
        self._prepare_modules(request, session)
        if self._session_lock is None:
            self._session_lock_id = session.id
            self._session_lock = acquire_harness_session(session.id)
        self.session_lease = self.session_leases.acquire(session)
        turn_claim = self.turn_store.claim(session, request)
        self.turn_record = turn_claim.record
        if turn_claim.replay is not None:
            return turn_claim.replay
        from staffdeck_harness.runtime.execution import begin
        begin(self, request, session, turn_claim.record)
        self.services.mark_session_running(session)
        user_message = self.services.append_message(
            request.tenant_id,
            session.id,
            "user",
            request.message,
            metadata=self.services.user_message_metadata(request),
        )
        self.user_message_id = user_message.id
        self.current_source_turn_id = user_message.id
        self.turn_store.bind_user_message(
            self.turn_record,
            user_message.id,
        )
        bind_turn = getattr(self.events, "bind_turn", None)
        if callable(bind_turn):
            bind_turn(user_message.id, request.client_turn_id)
        self.events.record(
            request.tenant_id,
            session.id,
            "user_message_received",
            {
                "message_id": user_message.id,
                "turn_id": user_message.id,
                "client_turn_id": request.client_turn_id,
                "message": request.message,
                "channel": request.channel,
                "user_id": request.user_id,
                "execution_engine": "harness_v3",
                **(
                    {"message_visibility": request.message_visibility}
                    if request.message_visibility != "visible"
                    else {}
                ),
            },
        )

        self.slash_command = _turn_slash_selection(request)
        execution_message = (
            slash_command_message(self.slash_command) if self.slash_command else request.message
        )
        if request.context_injection:
            execution_message = f"{request.context_injection.rstrip()}\n\n{execution_message}"
        execution_request = request.model_copy(
            update={"message": execution_message, "context_injection": None}
        )

        model_config = self.services.get_request_model(request, session.agent_id)
        if model_config is None:
            raise RuntimeError("没有默认模型配置。")
        source_skills = self.sop.list_published_skills(request.tenant_id, session.agent_id)
        source_skills = _apply_forced_sop_snapshot(
            source_skills,
            request.forced_sop_id,
            request.forced_sop_snapshot,
        )
        # Team TL conversations use a dedicated ChatSession, so the leader can
        # safely execute their own SOPs without mutating a personal chat. Keep
        # the same published/discoverable SOP boundary in every interaction
        # mode; team orchestration remains an additional conversation concern,
        # not a reason to hide the leader's executable workflow.
        skills, routing_skills = _turn_skill_projection(
            source_skills,
            interaction_mode=request.interaction_mode,
        )
        self.sop.drop_unavailable_skill_state(request.tenant_id, session, skills)
        memory_context = [
            memory_read(row)
            for row in self.memory.context_memories(
                request.tenant_id,
                request.user_id,
                agent_id=session.agent_id,
            )
        ]
        if memory_context:
            self.events.record(
                request.tenant_id,
                session.id,
                "memory_recalled",
                {
                    "memories": memory_context,
                    "execution_engine": "harness_v3",
                },
            )
        self.db.commit()
        self.db.refresh(session)
        self._raise_if_cancelled(request, session)
        conversation_context = self.services.conversation_context(
            session, model_config=model_config
        )

        self._renew_session_lease()
        planner_state = self.store.planner_state(session)
        team_context = request.team_context
        team: Team | None = None
        if request.interaction_mode == "team_tl" and session.team_id:
            team = self.db.get(Team, session.team_id)
            if team is not None and team_context is None:
                team_context = self._team_provider().planner_context(self.db, team)
        if self.slash_command:
            if self.slash_command.kind in {"skill", "tool"}:
                direct_manifest = self.manifests.build(
                    request.tenant_id,
                    session.agent_id,
                    None,
                    None,
                )
                resolve_capability(self.slash_command, direct_manifest)
            plan = build_slash_turn_plan(
                self.slash_command,
                execution_request.message,
                session,
                routing_skills,
                planner_state,
            )
        else:
            plan = self.planner.plan(
                _turn_planner_message(request),
                session,
                routing_skills,
                model_config,
                deepcopy(conversation_context),
                memory_context,
                planner_state,
                interaction_mode=request.interaction_mode,
                team_context=team_context,
            )
        ready_frame = next(
            (
                item
                for item in self.store.planner_state(session)
                if item.get("status") == "ready_to_resume"
                and item.get("kind") == "sop"
            ),
            None,
        )
        if ready_frame is not None and plan.decision not in {
            "complete_task",
            "handoff_human",
        }:
            resume = planned_frame_from_record(
                self.db.exec(
                    select(HarnessTaskFrameRecord).where(
                        HarnessTaskFrameRecord.session_id == session.id,
                        HarnessTaskFrameRecord.task_id == ready_frame["task_id"],
                    )
                ).one()
            )
            plan = plan.model_copy(
                update={
                    "decision": "switch_to_pending",
                    "selected_task_id": resume.task_id,
                    "target_skill_id": resume.target_skill_id,
                    "target_step_id": resume.target_step_id,
                    "task_frames": [resume],
                    "task_updates": [],
                }
            )
        self._renew_session_lease()
        self._raise_if_cancelled(request, session)
        slot_hydration = SlotHydrationPolicy.hydrate_plan(
            session,
            plan,
            skills,
            memory_context,
        )
        if slot_hydration:
            self.events.record(
                request.tenant_id,
                session.id,
                "slots_hydrated",
                {
                    **slot_hydration,
                    "source": "memory",
                    "turn_id": user_message.id,
                    "execution_engine": "harness_v3",
                },
            )
        router_decision = turn_plan_router_decision(plan)
        self.events.record(
            request.tenant_id,
            session.id,
            "turn_plan_created",
            {
                **plan.model_dump(mode="json"),
                "turn_id": user_message.id,
                "execution_engine": "harness_v3",
            },
        )
        # Keep the old public trace event while making the new planner explicit.
        self.events.record(
            request.tenant_id,
            session.id,
            "router_decision_created",
            {
                **router_decision.model_dump(mode="json"),
                "turn_id": user_message.id,
                "execution_engine": "harness_v3",
            },
        )
        team_publish_result = None
        remote_frames = [
            frame for frame in plan.task_frames if frame.execution_target == "team_member"
        ]
        if remote_frames:
            if request.interaction_mode != "team_tl" or team is None:
                raise RuntimeError("团队成员 TaskFrame 缺少可信团队上下文。")
            team_publish_result = self._team_provider().publish(
                self.db,
                team=team,
                session=session,
                source_turn_id=user_message.id,
                created_by_user_id=request.user_id,
                frames=remote_frames,
            )
            if team_publish_result is None:
                raise RuntimeError("团队成员 TaskFrame 未能持久化，已停止本轮虚假分发。")
            plan = plan.model_copy(
                update={
                    "task_frames": [
                        frame
                        for frame in plan.task_frames
                        if frame.execution_target != "team_member"
                    ]
                }
            )
        if plan.decision == "complete_task":
            active_task_frame_id = self.store.active_task_frame_id(session)
            self.store.complete_active_frame(
                session,
                reason=plan.reason or "用户结束了当前任务。",
                task_id=plan.selected_task_id,
            )
            if session.active_skill_id and (
                not plan.selected_task_id or plan.selected_task_id == active_task_frame_id
            ):
                self.sop.complete_current_skill(session)
            self.events.record(
                request.tenant_id,
                session.id,
                "task_frame_completed",
                {
                    "selected_task_id": plan.selected_task_id,
                    "reason": plan.reason,
                    "execution_engine": "harness_v3",
                },
            )

        pre_turn_state = _session_state(session)
        records = self.store.persist_plan(session, user_message.id, plan)
        known_record_ids = {row.task_id for row in records}
        records.extend(
            self.store.ready_dependency_frames(
                session,
                exclude_task_ids=known_record_ids,
            )
        )
        records = _dependency_order(records)
        known_record_ids = {row.task_id for row in records}
        self.db.commit()
        self.db.refresh(session)

        remaining_turn_actions = max(
            0,
            int(self.services.get_agent_loop_max_actions(request.tenant_id, session.agent_id)),
        )
        execution_payloads: list[dict[str, object]] = []
        execution_results: list[TaskExecutionResult] = []
        last_step_result = StepAgentResult()
        last_skill: Skill | None = None

        for record_index, row in enumerate(records):
            self._allow_frame_stream = len(records) == 1
            self._renew_session_lease()
            if remaining_turn_actions <= 0:
                deferred_rows = records[record_index:]
                self.store.defer_for_action_budget(deferred_rows)
                self.events.record(
                    request.tenant_id,
                    session.id,
                    "turn_action_budget_exhausted",
                    {
                        "deferred_task_frame_ids": [item.task_id for item in deferred_rows],
                        "execution_engine": "harness_v3",
                    },
                )
                self.db.commit()
                break
            self._raise_if_cancelled(request, session)
            if row.status == "waiting_external_task":
                waiting = TaskExecutionResult(task_frame_id=row.task_id, status="waiting_external_task",
                    reply_fragment=str((row.result_json or {}).get("reply_fragment") or "外部任务仍在处理中，请勿重复提交。"),
                    task_summary="等待已提交的外部任务", action_count=0)
                last_step_result = StepAgentResult(reply=waiting.reply_fragment)
                execution_results.append(waiting)
                execution_payloads.append(_response_task_payload(row, waiting, None, last_step_result))
                continue
            if not self.store.dependencies_satisfied(row, records):
                self.store.defer_for_dependencies(row)
                waiting = TaskExecutionResult(
                    task_frame_id=row.task_id,
                    status="blocked",
                    reply_fragment="前置任务完成后将自动继续该任务。",
                    task_summary="TaskFrame 正在等待前置任务完成。",
                    error={"code": "DEPENDENCY_WAITING"},
                )
                self.events.record(
                    request.tenant_id,
                    session.id,
                    "task_frame_dependency_waiting",
                    {
                        "task_frame_id": row.task_id,
                        "depends_on_task_ids": list(row.depends_on_json or []),
                        "execution_engine": "harness_v3",
                    },
                )
                execution_results.append(waiting)
                execution_payloads.append(
                    _response_task_payload(
                        row,
                        waiting,
                        None,
                        StepAgentResult(reply=waiting.reply_fragment),
                    )
                )
                continue

            frame = planned_frame_from_record(row)
            active_skill = self._activate_frame(session, row, skills)
            if frame.kind == "sop" and active_skill is None:
                failed = TaskExecutionResult(
                    task_frame_id=row.task_id,
                    status="failed",
                    reply_fragment="对应的 SOP 当前不可用。",
                    task_summary="SOP 在执行前已下线或解绑。",
                    error={"code": "SOP_NOT_AVAILABLE"},
                )
                self.store.finish_frame(
                    row,
                    status="failed",
                    step_id=row.step_id,
                    slots=dict(row.slots_json or {}),
                    result=failed.model_dump(mode="json"),
                )
                execution_results.append(failed)
                execution_payloads.append(
                    _response_task_payload(
                        row,
                        failed,
                        None,
                        StepAgentResult(reply=failed.reply_fragment),
                    )
                )
                continue

            last_skill = active_skill or last_skill
            combined, step_result = self._run_frame(
                execution_request,
                session,
                row,
                frame,
                active_skill,
                model_config,
                memory_context,
                [
                    *self.store.dependency_results(row),
                    *self.store.referenced_session_results(row),
                ],
                remaining_turn_actions,
            )
            remaining_turn_actions = max(
                0,
                remaining_turn_actions - max(1, combined.action_count),
            )
            last_step_result = step_result
            execution_results.append(combined)
            execution_payloads.append(
                _response_task_payload(
                    row,
                    combined,
                    active_skill,
                    step_result,
                )
            )
            from app.core.execution_failure import HANDOFF_CODE, NOT_SENT_CODE

            if (combined.error or {}).get("code") in {HANDOFF_CODE, NOT_SENT_CODE}:
                break
            if row.status == "completed":
                released = self.store.ready_dependency_frames(
                    session,
                    exclude_task_ids=known_record_ids,
                )
                if released:
                    records.extend(released)
                    known_record_ids.update(item.task_id for item in released)
                    self.events.record(
                        request.tenant_id,
                        session.id,
                        "task_frame_dependencies_released",
                        {
                            "completed_task_frame_id": row.task_id,
                            "released_task_frame_ids": [item.task_id for item in released],
                            "execution_engine": "harness_v3",
                        },
                    )

        self._restore_visible_active_frame(
            session,
            records,
            pre_turn_state,
        )
        self.store.project_session(session)
        self.db.commit()
        self.db.refresh(session)
        self._raise_if_cancelled(request, session)
        citations = _globalize_citations(execution_results)
        for payload, result in zip(
            execution_payloads,
            execution_results,
            strict=False,
        ):
            payload["knowledge_citations"] = list(result.citations)
        _inject_handoff_context(self.db, session, execution_payloads, execution_results, request)

        # ``last_skill`` is the execution-expanded parent graph. Prefer it so a
        # nested SOP's response rules remain available after the child graph
        # reaches a terminal node. Falling back to the stored row is only
        # needed for turns that did not execute a TaskFrame.
        response_skill = last_skill or self.sop.get_active_skill(
            request.tenant_id, session.active_skill_id, session.agent_id
        )
        self._renew_session_lease()
        reply = _single_task_reply(execution_results)
        if team_publish_result is not None and not execution_results:
            task_count = len(team_publish_result.task_ids)
            reply = f"已完成 {task_count} 个团队任务的拆分与派发。"
        is_handoff = any(result.status == "handoff" for result in execution_results)
        # Stream as we generate unless a supervision hook may refuse/rewrite the final text; in
        # that case buffer, supervise, then emit — never stream text that may be withdrawn.
        supervised = self.supervision_required(response_skill)
        streamed_parts = [str(getattr(result, "streamed_reply", "") or "") for result in execution_results]

        def stream_public_text(chunk: str) -> None:
            self.services.stream_sink.on_delta(chunk)
            streamed_parts.append(chunk)

        if is_handoff:
            # Handoff is now queued for a human; do not let the execution model
            # describe the missing native channel as if the request failed.
            from app.core.execution_failure import HANDOFF_CODE

            guarded_handoff = next(
                (r for r in execution_results if (r.error or {}).get("code") == HANDOFF_CODE), None,
            )
            reply = (guarded_handoff.reply_fragment if guarded_handoff else
                     "已为你提交人工处理请求，请稍候，工作人员会尽快回复。")
        elif reply is None:
            response_args = (
                execution_request.message,
                session,
                response_skill,
                router_decision,
                last_step_result,
                None,
                model_config,
                self.services.get_persona_prompt(request.tenant_id, session.agent_id),
                memory_context,
                conversation_context,
                execution_payloads,
            )
            if self.services.stream_sink is not None:
                generate_live = getattr(self.response_generator, "generate_with_stream", None)
                if callable(generate_live):
                    reply = generate_live(
                        *response_args, on_delta=None if supervised else stream_public_text
                    )
                else:
                    parts: list[str] = []
                    for chunk in self.response_generator.generate_stream(*response_args):
                        parts.append(chunk)
                        if not supervised:
                            stream_public_text(chunk)
                    reply = "".join(parts).strip()
            else:
                reply = self.response_generator.generate(*response_args)
        self._renew_session_lease()
        reply, citations = compact_knowledge_citation_labels(reply, citations)
        reply = self.supervise_reply(request, session, reply, response_skill, last_step_result)
        execution_error = next((r.error for r in execution_results
            if r.status in {"failed", "action_budget"} and isinstance(r.error, dict) and r.error.get("code")), None)
        runtime_error_code = str(execution_error["code"]) if execution_error else None
        if execution_error:
            detail = execution_error.get("message")
            failure = execution_failure(runtime_error_code, detail)
            if failure:
                runtime_error_code, detail = failure
            reply += f"\n\n本次执行未完成。{detail or '请查看执行记录。'}"
        reply = assistant_output(reply, runtime_error_code)
        if self.services.stream_sink is not None:
            from app.core.reply_stream import reconcile_reply

            reconcile_reply(self.services.stream_sink, reply, "".join(streamed_parts))
        artifacts = _aggregate_artifacts(execution_results)
        assistant_metadata: dict[str, Any] = {
            "execution_engine": getattr(self.events, "execution_engine", None) or "harness_v2",
            "task_frame_ids": [row.task_id for row in records],
            "runtime_error_code": runtime_error_code,
        }
        if team_publish_result is not None:
            assistant_metadata["team_run_id"] = team_publish_result.run_id
            assistant_metadata["team_task_ids"] = list(team_publish_result.task_ids)
            assistant_metadata["team_progress"] = {
                "phase": "collecting",
                "completed_tasks": 0,
                "total_tasks": len(team_publish_result.task_ids),
                "status_text": "正在等待成员回复",
            }
        if request.client_turn_id:
            assistant_metadata["client_turn_id"] = request.client_turn_id
        if request.message_visibility != "visible":
            assistant_metadata["message_visibility"] = request.message_visibility
        if citations:
            assistant_metadata["knowledge_citations"] = citations
        if artifacts:
            assistant_metadata["harness_artifacts"] = artifacts
        if self.slash_command:
            assistant_metadata["slash_command"] = self.slash_command.model_dump(mode="json")
        # Cancellation and normal projection compete for this durable receipt.
        # Only the winner may append a terminal assistant message.
        self._raise_if_cancelled(request, session)
        if self.services.stream_sink is not None:
            self.services.stream_finished(self.services.stream_sink.finish())
        self.turn_store.begin_completion(self.turn_record)
        reply = self.services.finalize_turn(
            session,
            request.tenant_id,
            reply,
            last_step_result,
            request.message,
            user_message_id=user_message.id,
            assistant_metadata_override=assistant_metadata,
        )
        self.db.commit()
        self.db.refresh(session)
        if request.message_visibility == "visible":
            self.capture_memory(
                request,
                session,
                last_step_result,
                None,
                model_config,
            )
        response = ChatTurnResponse(
            reply=reply,
            session_id=session.id,
            runtime_error_code=runtime_error_code,
            router_decision=router_decision,
            step_result=last_step_result,
            tool_result=None,
            session_state=public_session(session),
        )
        self.turn_store.complete(self.turn_record, response)
        return response

    def close(self) -> None:
        session_id = str(self._session_lock_id or "")
        try:
            self.session_leases.release(self.session_lease)
        finally:
            self.session_lease = None
            release_harness_session(session_id, self._session_lock)
            self._session_lock = None
            self._session_lock_id = None

    def _get_or_create_session(
        self,
        request: ChatTurnRequest,
    ) -> ChatSession:
        return get_or_create_harness_session(self.owner, request)

    def _renew_session_lease(self) -> None:
        self.session_leases.renew(self.session_lease)
        self.turn_store.renew(self.turn_record)
        self.db.commit()

    def _renew_execution_leases(
        self,
        row: HarnessTaskFrameRecord,
    ) -> None:
        lease_owner = str(self.active_frame_lease_owner or "")
        attempt_no = self.active_frame_attempt_no
        if not lease_owner or attempt_no is None:
            raise HarnessExecutionFenced("Harness TaskFrame lease token is missing.")
        try:
            self.session_leases.renew(self.session_lease)
            self.turn_store.renew(self.turn_record)
            self.store.renew_running_lease(
                row,
                lease_owner=lease_owner,
                attempt_no=attempt_no,
            )
            self.db.commit()
        except (HarnessSessionLeaseLost, HarnessTurnConflict, TaskFrameClaimConflict) as exc:
            self.db.rollback()
            raise HarnessExecutionFenced(str(exc)) from exc
        except Exception:
            self.db.rollback()
            raise

    def _run_frame(
        self,
        request: ChatTurnRequest,
        session: ChatSession,
        row: HarnessTaskFrameRecord,
        frame: Any,
        active_skill: Skill | None,
        model_config: Any,
        memory_context: list[dict[str, object]],
        prior_frame_results: list[dict[str, Any]],
        max_actions: int,
    ) -> tuple[TaskExecutionResult, StepAgentResult]:
        self.store.mark_running(row)
        agent_loop = self.store.ensure_agent_loop(row)
        loop_checkpoint = self.store.execution_checkpoint(row, agent_loop)
        self.active_frame_id = row.id
        self.active_frame_lease_owner = row.lease_owner
        self.active_frame_attempt_no = row.attempt_no
        attachment_descriptors = materialize_task_attachments(
            request.attachments,
            tenant_id=request.tenant_id,
            session_id=session.id,
            task_frame_id=row.task_id,
            user_id=request.user_id or "",
            db=self.db,
        )
        image_payloads = validated_task_image_payloads(request.attachments)
        published_deliverables = list_published_deliverables(
            self.db,
            tenant_id=request.tenant_id,
            session_id=session.id,
            exclude_task_frame_id=row.task_id,
        )
        step_timeout_seconds = (
            _skill_step_timeout_seconds(active_skill) if frame.kind == "sop" else None
        )
        self.events.record(
            request.tenant_id,
            session.id,
            "task_frame_started",
            {
                "task_frame_id": row.task_id,
                "kind": row.kind,
                "skill_id": row.skill_id,
                "skill_name": active_skill.name if active_skill is not None else None,
                "step_id": row.step_id,
                "step_timeout_seconds": step_timeout_seconds,
                "harness_max_actions": max_actions,
                "agent_loop_id": agent_loop.id,
                "agent_loop_kind": agent_loop.kind,
                "execution_engine": "harness_v3",
            },
        )
        remaining_actions = max_actions
        results: list[TaskExecutionResult] = []
        last_step_result = StepAgentResult()
        run: HarnessRunRecord | None = None

        while remaining_actions > 0:
            self._raise_if_cancelled(request, session)
            step_deadline_monotonic = (
                time.monotonic() + step_timeout_seconds
                if step_timeout_seconds is not None
                else None
            )
            frame.target_step_id = row.step_id or session.active_step_id
            manifest = self.manifests.build(
                request.tenant_id,
                session.agent_id,
                active_skill,
                frame.target_step_id,
            )
            # Keep the complete frozen manifest server-side for authorization,
            # while compiling the TaskRequirement only from the safe model
            # projection. capability_describe can activate schemas later.
            model_manifest = project_capability_manifest(manifest)
            requirement = self.compiler.compile(
                frame,
                session,
                active_skill,
                model_manifest,
                memory_context,
                [
                    *prior_frame_results,
                    *[_prior_result(item) for item in results],
                ],
                attachment_descriptors,
                published_deliverables,
                source_user_message=(
                    request.message
                    if row.source_turn_id == self.user_message_id
                    else _source_user_message(self.db, row)
                ),
                out_of_scope_task_intents=_sibling_task_intents(self.db, row),
                client_timezone=request.client_timezone,
            )
            if (
                self.slash_command
                and self.slash_command.kind in {"skill", "tool"}
                and frame.kind == "conversation"
                and row.source_turn_id == self.user_message_id
            ):
                forced = resolve_capability(self.slash_command, manifest)
                force_capability_for_requirement(
                    requirement,
                    model_manifest,
                    forced,
                )
            requirement = requirement.model_copy(update={
                "execution_loop_id": agent_loop.id,
                "current_user_message": request.message,
            })
            self.store.save_requirement(
                row,
                requirement.model_dump(mode="json"),
                lease_owner=self.active_frame_lease_owner,
                attempt_no=self.active_frame_attempt_no,
            )
            if run is None:
                run = self.store.start_run(
                    row,
                    requirement=requirement.model_dump(mode="json"),
                    capability_snapshot=manifest.model_dump(mode="json"),
                    lease_owner=self.active_frame_lease_owner,
                    attempt_no=self.active_frame_attempt_no,
                )
                self.store.save_agent_loop_checkpoint(
                    agent_loop,
                    loop_checkpoint,
                    status="active",
                    last_run_id=run.id,
                )
            else:
                self.store.update_run_context(
                    run,
                    requirement=requirement.model_dump(mode="json"),
                    capability_snapshot=manifest.model_dump(mode="json"),
                )
            self.active_run_id = run.id
            self.db.commit()

            def trace(event_type: str, payload: dict[str, Any]) -> None:
                self.events.record(
                    request.tenant_id,
                    session.id,
                    event_type,
                    {
                        **payload,
                        "task_frame_id": row.task_id,
                        "harness_run_id": run.id,
                        "agent_loop_id": agent_loop.id,
                        "execution_engine": "harness_v3",
                    },
                )
                # Harness runs execute outside the response generator. Commit
                # each trace checkpoint so the stream relay can expose the
                # running TaskFrame instead of revealing it only at the end.
                self.db.commit()

            heartbeat = _ExecutionLeaseHeartbeat(
                lambda: self._renew_execution_leases(row),
                lambda: self._is_cancelled(request, session),
            )
            try:
                result = self.task_agent.run(
                    requirement,
                    model_config,
                    None,  # capability dispatch belongs to the runtime's existing CapabilityHost
                    max_actions=remaining_actions,
                    trace_sink=trace,
                    is_cancelled=heartbeat,
                    image_payloads=image_payloads,
                    step_deadline_monotonic=step_deadline_monotonic,
                    step_timeout_seconds=step_timeout_seconds,
                    checkpoint=loop_checkpoint,
                )
            except HarnessExecutionCancelled:
                # A lost lease surfaces from the engine as a cancellation; it
                # must not be finished as a user cancel by this stale worker.
                heartbeat.raise_if_fenced()
                raise
            heartbeat.raise_if_fenced()
            from app.core.execution_failure import HANDOFF_CODE, NOT_SENT_CODE

            if (result.error or {}).get("code") in {HANDOFF_CODE, NOT_SENT_CODE}:
                loop_checkpoint = dict(result.loop_checkpoint or {})
                results.append(result)
                last_step_result = _step_result(result)
                break
            if request.channel == "human_handoff_resume" and result.status == "handoff":
                # The human reply is already the handoff completion signal. Do not
                # re-enter the same terminal handoff node during the resume turn.
                result.status = "completed"
            if result.status == "waiting_external_task":
                # Resume the same node with its receipt; only SOP supervision
                # may decide transitions/required slots, not the background worker.
                resume_step_id = None
                external_task = self.db.exec(
                    select(ExternalBusinessTask).where(
                        ExternalBusinessTask.task_frame_id == row.task_id,
                        ExternalBusinessTask.session_id == session.id,
                        ExternalBusinessTask.status.in_(["queued", "accepted", "working"]),
                    )
                ).first()
                if external_task is not None:
                    external_task.resume_step_id = resume_step_id
                    self.db.add(external_task)
                result.next_step_id = resume_step_id
                self.db.commit()
            deferred_continuation = False
            if frame.kind == "sop":
                deferred_result = _defer_failed_step_after_completed_checkpoint(
                    result,
                    results,
                )
                if deferred_result is not result:
                    deferred_continuation = True
                    trace(
                        "harness_step_continuation_deferred",
                        {
                            "failed_step_id": frame.target_step_id,
                            "error": result.error,
                            "checkpoint_step_id": row.step_id,
                            "reason": "previous_step_already_produced_user_result",
                        },
                    )
                    result = deferred_result
            loop_checkpoint = dict(result.loop_checkpoint or {})
            loop_checkpoint["artifacts"] = list(result.artifacts)
            self.store.save_agent_loop_checkpoint(
                agent_loop,
                loop_checkpoint,
                status="active",
                last_run_id=run.id,
            )
            results.append(result)
            remaining_actions -= max(1, result.action_count)

            if deferred_continuation:
                # The previous SOP step was already committed and moved the
                # session to this step.  Keep that durable checkpoint queued
                # for a later turn instead of applying a transient failure to
                # the session and replacing the useful answer already found.
                last_step_result = _step_result(result)
                break

            if frame.kind == "conversation":
                if frame.decision == "handoff_human" or result.status == "handoff":
                    result.status = "handoff"
                    last_step_result = _step_result(result)
                    handoff = self.services.create_human_handoff_request(
                        request.tenant_id,
                        session,
                        None,
                        last_step_result,
                    )
                    result.artifacts.append(
                        {
                            "type": "human_handoff",
                            "handoff_id": getattr(handoff, "id", None),
                        }
                    )
                else:
                    last_step_result = _step_result(result)
                break

            transition = self.sop.after_execution(
                request.tenant_id, session, active_skill, requirement, result,
                turn_plan_router_decision(TurnPlan(
                    decision=frame.decision, task_frames=[frame], user_intent=frame.user_intent,
                )),
                remaining_actions=remaining_actions,
            )
            results[-1] = result
            last_step_result = transition.step_result
            row.step_id = session.active_step_id
            row.slots_json = dict(session.slots_json or {})
            if not transition.continue_execution:
                break
            frame.target_step_id = session.active_step_id

        combined = _combine_results(row.task_id, results)
        if run is not None:
            self.store.finish_run(
                run,
                status=combined.status,
                action_count=combined.action_count,
                result=combined.model_dump(mode="json"),
                lease_owner=self.active_frame_lease_owner,
                attempt_no=self.active_frame_attempt_no,
            )
            self.active_run_id = None
        row_status = combined.status
        preserve_agent_loop = _is_recoverable_action_protocol_failure(combined)
        if row_status == "action_budget" or preserve_agent_loop:
            row_status = "queued"
        self.store.finish_frame(
            row,
            status=row_status,
            step_id=row.step_id,
            slots=dict(row.slots_json or {}),
            result=combined.model_dump(mode="json"),
            lease_owner=self.active_frame_lease_owner,
            attempt_no=self.active_frame_attempt_no,
        )
        self.store.finish_agent_loop_for_frame(
            row,
            result_status=("queued" if preserve_agent_loop else combined.status),
            checkpoint=loop_checkpoint,
            last_run_id=run.id if run is not None else None,
        )
        if combined.status == "waiting_external_task":
            # Close the fast-completion race only after the frame and v3 receipt
            # checkpoint are durable and the frame lease has been released.
            from app.tools.external_tasks import _prepare_sop_resume
            for external_task in self.db.exec(select(ExternalBusinessTask).where(
                ExternalBusinessTask.tenant_id == request.tenant_id,
                ExternalBusinessTask.session_id == session.id,
                ExternalBusinessTask.task_frame_id == row.task_id,
            )).all():
                _prepare_sop_resume(self.db, external_task)
        self.events.record(
            request.tenant_id,
            session.id,
            "task_frame_finished",
            {
                "task_frame_id": row.task_id,
                "kind": row.kind,
                "skill_id": row.skill_id,
                "skill_name": active_skill.name if active_skill is not None else None,
                "status": combined.status,
                "step_id": row.step_id,
                "action_count": combined.action_count,
                "error": combined.error,
                "agent_loop_id": agent_loop.id,
                "agent_loop_status": agent_loop.status,
                "execution_engine": "harness_v3",
            },
        )
        self.db.commit()
        self.active_frame_id = None
        self.active_frame_lease_owner = None
        self.active_frame_attempt_no = None
        return combined, last_step_result

    def mark_cancelled(self) -> None:
        """Close the durable attempt after cooperative stream cancellation."""

        self.db.rollback()
        source_turn_id = str(self.current_source_turn_id or "").strip()
        if self.session is not None and source_turn_id:
            self.store.cancel_source_turn(self.session, source_turn_id)
        else:
            if self.active_run_id:
                run = self.db.get(HarnessRunRecord, self.active_run_id)
                if run is not None and run.status == "running":
                    self.store.finish_run(
                        run,
                        status="cancelled",
                        action_count=run.action_count,
                        result={"status": "cancelled"},
                    )
            if self.active_frame_id:
                row = self.db.get(HarnessTaskFrameRecord, self.active_frame_id)
                if (
                    row is not None
                    and row.status == "running"
                    and row.lease_owner == self.active_frame_lease_owner
                    and row.attempt_no == self.active_frame_attempt_no
                ):
                    self.store.finish_frame(
                        row,
                        status="cancelled",
                        step_id=row.step_id,
                        slots=dict(row.slots_json or {}),
                        result={
                            "task_frame_id": row.task_id,
                            "status": "cancelled",
                            "task_summary": "用户取消了当前 Harness 执行。",
                        },
                    )
                    self.store.finish_agent_loop_for_frame(
                        row,
                        result_status="cancelled",
                        checkpoint=self.store.agent_loop_checkpoint(row),
                        last_run_id=self.active_run_id,
                    )
        self.db.commit()
        turn_store = getattr(self, "turn_store", None)
        if turn_store is not None:
            turn_store.finish_with_error(
                getattr(self, "turn_record", None),
                status="cancelled",
                code="CANCELLED",
                message="用户取消了当前 Harness 执行。",
            )
        self.active_run_id = None
        self.active_frame_id = None
        self.active_frame_lease_owner = None
        self.active_frame_attempt_no = None

    def mark_interrupted(self, code: str, message: str) -> None:
        """Fail the attempt and requeue its frame after an unexpected crash."""

        self.db.rollback()
        # A fenced attempt's lease has already expired, so its run and frame can
        # no longer be finished here; recovery owns them. Each fenced write rolls
        # back on conflict, and the turn must still reach its error boundary.
        try:
            self._fail_active_run(code, message)
            self.db.commit()
        except TaskFrameClaimConflict:
            self.db.rollback()
            logger.warning("Harness run 租约已失效，交由恢复流程结束")
        try:
            self._requeue_active_frame(code, message)
            self.db.commit()
        except TaskFrameClaimConflict:
            self.db.rollback()
            logger.warning("Harness TaskFrame 租约已失效，交由恢复流程重新排队")
        turn_store = getattr(self, "turn_store", None)
        if turn_store is not None:
            try:
                turn_store.finish_with_error(
                    getattr(self, "turn_record", None),
                    status="failed",
                    code=code,
                    message=message,
                )
            except HarnessTurnConflict:
                # Recovery already terminalized this receipt after the lease
                # expired; keep its outcome instead of escaping the turn.
                logger.warning("Harness turn receipt 已由恢复流程结束，保留其结果")
        self.active_run_id = None
        self.active_frame_id = None
        self.active_frame_lease_owner = None
        self.active_frame_attempt_no = None

    def _fail_active_run(self, code: str, message: str) -> None:
        result = {"status": "failed", "error": {"code": code, "message": message}}
        source_turn_id = str(self.current_source_turn_id or "").strip()
        if (
            self.session is not None
            and source_turn_id
            and self.active_frame_lease_owner
            and self.active_frame_attempt_no is not None
        ):
            self.store.finish_source_turn_running_runs(
                self.session.id,
                source_turn_id,
                status="failed",
                result=result,
                lease_owner=self.active_frame_lease_owner,
                attempt_no=self.active_frame_attempt_no,
            )
        elif self.active_run_id:
            run = self.db.get(HarnessRunRecord, self.active_run_id)
            if run is not None and run.status == "running":
                self.store.finish_run(
                    run,
                    status="failed",
                    action_count=run.action_count,
                    result=result,
                )

    def _requeue_active_frame(self, code: str, message: str) -> None:
        if not self.active_frame_id:
            return
        row = self.db.get(HarnessTaskFrameRecord, self.active_frame_id)
        if (
            row is None
            or row.status != "running"
            or row.lease_owner != self.active_frame_lease_owner
            or row.attempt_no != self.active_frame_attempt_no
        ):
            return
        self.store.finish_frame(
            row,
            status="queued",
            step_id=row.step_id,
            slots=dict(row.slots_json or {}),
            result={
                "task_frame_id": row.task_id,
                "status": "failed",
                "error": {"code": code, "message": message},
                "task_summary": "执行中断，任务已重新排队。",
            },
        )
        self.store.finish_agent_loop_for_frame(
            row,
            result_status="action_budget",
            checkpoint=self.store.agent_loop_checkpoint(row),
            last_run_id=self.active_run_id,
        )

    def _is_cancelled(
        self,
        request: ChatTurnRequest,
        session: ChatSession,
    ) -> bool:
        user_message_id = str(self.user_message_id or "").strip()
        client_turn_id = str(request.client_turn_id or "").strip()
        return bool(
            user_message_id
            and is_chat_turn_cancelled(
                session.id,
                user_message_id,
                db=self.db,
                identity_kind="message",
            )
        ) or bool(
            client_turn_id
            and is_chat_turn_cancelled(
                session.id,
                client_turn_id,
                db=self.db,
                identity_kind="client",
            )
        )

    def _raise_if_cancelled(
        self,
        request: ChatTurnRequest,
        session: ChatSession,
    ) -> None:
        if self._is_cancelled(request, session):
            raise HarnessExecutionCancelled("Harness execution was cancelled by the user.")

    def _activate_frame(self, session, row, skills):
        return self.sop.activate_frame(session, row, skills)


    def _restore_visible_active_frame(
        self,
        session: ChatSession,
        records: list[HarnessTaskFrameRecord],
        pre_turn_state: dict[str, Any],
    ) -> None:
        if session.status == "handoff":
            handoff_row = next(
                (row for row in records if row.status == "handoff"),
                None,
            )
            if handoff_row is not None:
                self.store.set_active_task_frame(session, handoff_row)
            return
        awaiting_conversation = self.store.latest_awaiting_conversation(session)
        if awaiting_conversation is not None:
            result = awaiting_conversation.result_json or {}
            reply = str(result.get("reply_fragment") or "").strip()
            requirement = awaiting_conversation.task_requirement_json or {}
            session.active_skill_id = None
            session.active_step_id = None
            session.slots_json = {}
            session.resume_after_answer_json = None
            session.awaiting_input_json = {
                "task_id": awaiting_conversation.task_id,
                "kind": "conversation",
                "expected_fields": list(requirement.get("required_slots") or []),
                "requirements": list(awaiting_conversation.requirements_json or []),
                "question_summary": reply or None,
            }
            session.last_agent_question = reply or None
            self.store.set_active_task_frame(
                session,
                awaiting_conversation,
            )
            return
        original_skill_id = str(pre_turn_state.get("active_skill_id") or "")
        original_records = [row for row in records if row.skill_id == original_skill_id]
        if original_skill_id and not original_records:
            _restore_session_state(session, pre_turn_state)
            return
        candidates = [
            row
            for row in records
            if row.kind == "sop" and row.status not in {"completed", "cancelled", "failed"}
        ]
        if original_records:
            candidates.sort(
                key=lambda row: (
                    0 if row.skill_id == original_skill_id else 1,
                    row.sequence,
                )
            )
        else:
            candidates.sort(key=lambda row: row.sequence)
        if not candidates:
            conversation_candidates = [
                row
                for row in records
                if row.kind == "conversation"
                and row.status not in {"completed", "cancelled", "failed"}
            ]
            session.active_skill_id = None
            session.active_step_id = None
            session.slots_json = {}
            session.awaiting_input_json = None
            session.last_agent_question = None
            self.store.set_active_task_frame(
                session,
                (
                    sorted(
                        conversation_candidates,
                        key=lambda item: item.sequence,
                    )[0]
                    if conversation_candidates
                    else None
                ),
            )
            return
        row = candidates[0]
        result = row.result_json or {}
        reply = str(result.get("reply_fragment") or "").strip()
        self.sop.restore_task_frame(
            session,
            {
                "task_id": row.task_id,
                "skill_id": row.skill_id,
                "step_id": row.step_id,
                "slots": dict(row.slots_json or {}),
                "awaiting_input": (
                    {
                        "task_id": row.task_id,
                        "skill_id": row.skill_id,
                        "step_id": row.step_id,
                        "expected_fields": (row.task_requirement_json.get("required_slots") or []),
                        "question_summary": reply or None,
                    }
                    if row.status == "awaiting_user"
                    else {}
                ),
            },
        )
        self.store.set_active_task_frame(session, row)




def _is_recoverable_action_protocol_failure(result: TaskExecutionResult) -> bool:
    """Keep a SOP AgentLoop resumable when only the model action envelope is invalid."""

    error = result.error if isinstance(result.error, dict) else {}
    return result.status == "failed" and str(error.get("code") or "") in {
        "HARNESS_ACTION_INVALID", "HARNESS_ARGUMENTS_REPAIR_FAILED", "SOP_RESULT_REPAIR_EXHAUSTED",
    }


def _defer_failed_step_after_completed_checkpoint(
    result: TaskExecutionResult,
    completed_results: list[TaskExecutionResult],
) -> TaskExecutionResult:
    """Keep a committed SOP result when immediate continuation fails.

    SOP TaskFrames may advance through several nodes in one request.  Once a
    node has completed, its transition and slots are already durable.  A model
    or protocol failure while starting the following node must therefore not
    erase a user-visible result from the completed node.  Represent the
    unfinished continuation as ``action_budget`` so the frame remains queued
    and resumable at the already-persisted next step.
    """

    if result.status != "failed":
        return result
    checkpoint = next(
        (
            item
            for item in reversed(completed_results)
            if item.status == "completed" and item.reply_fragment.strip()
        ),
        None,
    )
    if checkpoint is None:
        return result
    failure_summary = str(result.task_summary or "").strip()
    summaries = [
        summary for summary in (checkpoint.task_summary.strip(), failure_summary) if summary
    ]
    return result.model_copy(
        update={
            "status": "action_budget",
            "reply_fragment": checkpoint.reply_fragment,
            "next_step_id": None,
            "task_summary": "；".join(dict.fromkeys(summaries)),
        }
    )




def _combine_results(
    task_frame_id: str,
    results: list[TaskExecutionResult],
) -> TaskExecutionResult:
    if not results:
        return TaskExecutionResult(
            task_frame_id=task_frame_id,
            status="failed",
            reply_fragment="当前 TaskFrame 未产生执行结果。",
            error={"code": "EMPTY_TASK_RESULT"},
        )
    last = results[-1]
    terminal_reply = next(
        (item.reply_fragment.strip() for item in reversed(results) if item.reply_fragment.strip()),
        "",
    )
    return TaskExecutionResult(
        task_frame_id=task_frame_id,
        status=last.status,
        # A SOP TaskFrame can advance through several steps in one turn.  Each
        # step produces a finish reply, but only the terminal step is the
        # user-visible answer for that TaskFrame.  Keep intermediate summaries
        # and structured results below without concatenating their transitional
        # replies into a duplicated final response.
        reply_fragment=terminal_reply,
        slot_updates={key: value for item in results for key, value in item.slot_updates.items()},
        next_step_id=last.next_step_id,
        citations=[citation for item in results for citation in item.citations],
        evidence_results=[evidence for item in results for evidence in item.evidence_results],
        capability_results=[
            capability_result for item in results for capability_result in item.capability_results
        ],
        structured_result=last.structured_result,
        artifacts=[artifact for item in results for artifact in item.artifacts],
        task_summary="；".join(
            dict.fromkeys(
                item.task_summary.strip() for item in results if item.task_summary.strip()
            )
        ),
        action_count=sum(item.action_count for item in results),
        error=last.error,
    )


def _single_task_reply(results: list[TaskExecutionResult]) -> str | None:
    """Use a lone TaskFrame's terminal reply without another model pass.

    ``finish`` already asks the Harness model for the user-facing reply.  A
    response synthesis pass is only useful when several TaskFrames must be
    reconciled.  Empty replies still fall back to ``ResponseGenerator`` so
    malformed or legacy execution results keep the existing recovery path.
    """

    if len(results) != 1:
        return None
    result = results[0]
    reply = str(result.reply_fragment or "").strip()
    if _structured_reply_requires_synthesis(reply, result.structured_result):
        return None
    return reply or None


def _structured_reply_requires_synthesis(reply: str, structured_result: Any) -> bool:
    """Reject an obviously partial JSON projection when complete data is available."""

    if structured_result is None or not reply:
        return False
    looks_like_json = reply.startswith("{") or (
        reply.startswith("[") and (len(reply) == 1 or reply[1:2] in {"{", "[", '"'})
    )
    if not looks_like_json:
        return False
    try:
        projected = json.loads(reply)
    except (json.JSONDecodeError, TypeError):
        return True
    return projected != structured_result


def _response_task_payload(
    row: HarnessTaskFrameRecord,
    result: TaskExecutionResult,
    skill: Skill | None,
    step_result: StepAgentResult,
) -> dict[str, object]:
    projected_step_result = step_result.model_dump(mode="json")
    projected_step_result["reply"] = result.reply_fragment
    projected_step_result["knowledge_results"] = list(result.evidence_results)
    return {
        "task": row.user_intent or "当前任务",
        "task_frame_id": row.task_id,
        "status": result.status,
        "skill_content": dict(skill.content_json or {}) if skill else {},
        "current_step_id": row.step_id,
        "slots": dict(row.slots_json or {}),
        "step_result": projected_step_result,
        "tool_result": (
            {
                "success": all(bool(item.get("success")) for item in result.capability_results),
                "capability_results": list(result.capability_results),
            }
            if result.capability_results
            else None
        ),
        "task_summary": result.task_summary,
        "structured_result": result.structured_result,
        "artifacts": list(result.artifacts),
    }


def _inject_handoff_context(
    db: object,
    session: ChatSession,
    payloads: list[dict[str, object]],
    results: list[TaskExecutionResult],
    request: ChatTurnRequest | None = None,
) -> None:
    """在 resume turn 执行期间注入 handoff_info(含 human_reply),供 response_generator 转述。

    判定 resume turn:request.channel == "human_handoff_resume"(由 _resume_human_handoff_worker
    传入)。此时 handoff 已 answered 且 human_reply 已落库,直接注入即可——不再依赖
    resume_finished_at 标记(原标记在 worker 写入时机晚于 turn 执行,导致注入永远 miss)。
    handoff 状态的 task(本轮新触发转人工)也注入 handoff_info(无 human_reply),
    用于告知用户已转交。
    """
    from app.db.models import HumanHandoffRequest

    handoff = db.exec(
        select(HumanHandoffRequest)
        .where(HumanHandoffRequest.session_id == session.id)
        .order_by(HumanHandoffRequest.created_at.desc())
    ).first()
    if not handoff:
        return
    notify_message_id = handoff.notify_message_id or ""
    human_reply = (handoff.human_reply or "").strip()
    is_answered = handoff.status in ("answered", "resolved") and bool(human_reply)
    # resume turn:由 worker 显式传入 channel 标识判定,时序可靠。
    is_resume_turn = (
        bool(request and getattr(request, "channel", "") == "human_handoff_resume") and is_answered
    )
    for payload, result in zip(payloads, results, strict=False):
        if is_resume_turn or payload.get("status") == "handoff":
            pass
        else:
            continue
        handoff_info: dict[str, Any] = {
            "handoff_id": handoff.id,
            "notified_via_feishu": bool(notify_message_id),
        }
        if is_answered:
            handoff_info["human_reply"] = human_reply
        payload["handoff_info"] = handoff_info


def _globalize_citations(
    results: list[TaskExecutionResult],
) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    labels_by_identity: dict[str, str] = {}
    for result in results:
        relabeled: list[dict[str, Any]] = []
        for citation in normalize_knowledge_citations(result.citations):
            identity = _citation_identity(citation)
            if not identity:
                continue
            label = labels_by_identity.get(identity)
            if label is None:
                if len(citations) >= 8:
                    continue
                label = f"[{len(citations) + 1}]"
                labels_by_identity[identity] = label
                citations.append({**citation, "label": label})
            relabeled.append({**citation, "label": label})
        result.citations = relabeled
    return citations


def _citation_identity(citation: dict[str, Any]) -> str:
    return knowledge_citation_identity(citation)


def _aggregate_artifacts(
    results: list[TaskExecutionResult],
) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for result in results:
        for artifact in result.artifacts:
            identity = "|".join(
                str(artifact.get(field) or "")
                for field in ("type", "task_frame_id", "path", "handoff_id")
            )
            if not identity.strip("|") or identity in seen:
                continue
            seen.add(identity)
            artifacts.append(dict(artifact))
            if len(artifacts) >= 20:
                return artifacts
    return artifacts


def _merge_discovered_artifacts(
    result: TaskExecutionResult,
    discovered: list[dict[str, Any]],
) -> None:
    known_paths = {
        str(item.get("path") or "")
        for item in result.artifacts
        if isinstance(item, dict) and item.get("path")
    }
    for item in discovered:
        path = str(item.get("path") or "")
        if not path or path in known_paths:
            continue
        result.artifacts.append(dict(item))
        known_paths.add(path)
        if len(result.artifacts) >= 20:
            break




def _with_recoverable_first_session(
    request: ChatTurnRequest,
) -> ChatTurnRequest:
    """Derive a stable first-turn session when the caller supplied a turn id."""

    if request.session_id or not str(request.client_turn_id or "").strip():
        return request
    parts = [
            request.tenant_id.strip(),
            str(request.user_id or "").strip(),
            str(request.client_turn_id or "").strip(),
    ]
    namespace = getattr(request, "_runtime_namespace", "oss-local")
    if namespace != "oss-local":
        parts.append(namespace)
    identity = "\x1f".join(parts)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return request.model_copy(update={"session_id": f"session_{digest[:16]}"})


def get_or_create_harness_session(
    owner: Any,
    request: ChatTurnRequest,
) -> ChatSession:
    """Create or recover one Harness session, including concurrent PK races."""

    db = owner.db
    try:
        session = owner._get_or_create_session(request)
        db.commit()
    except IntegrityError:
        # Two workers may race to create the same deterministic first-turn
        # session. The loser reuses the row committed by the winner.
        db.rollback()
        session = db.get(ChatSession, request.session_id) if request.session_id else None
        if session is None:
            raise

    if session.tenant_id != request.tenant_id:
        raise HarnessExecutionFenced("Harness session tenant does not match the request.")
    if request.user_id is not None and session.user_id != request.user_id:
        raise HarnessExecutionFenced("Harness session user does not match the request.")
    if request.agent_id is not None and session.agent_id not in {None, request.agent_id}:
        raise HarnessExecutionFenced("Harness session agent does not match the request.")
    if request.agent_id and not session.agent_id:
        session.agent_id = request.agent_id
        db.add(session)
        db.commit()
    db.refresh(session)
    return session


def _session_state(session: ChatSession) -> dict[str, Any]:
    return {
        "active_skill_id": session.active_skill_id,
        "active_step_id": session.active_step_id,
        "slots_json": deepcopy(session.slots_json or {}),
        "awaiting_input_json": deepcopy(session.awaiting_input_json),
        "context_state_json": deepcopy(session.context_state_json or {}),
        "summary": session.summary,
        "last_agent_question": session.last_agent_question,
    }


def _restore_session_state(session: ChatSession, state: dict[str, Any]) -> None:
    session.active_skill_id = state.get("active_skill_id")
    session.active_step_id = state.get("active_step_id")
    session.slots_json = deepcopy(state.get("slots_json") or {})
    session.awaiting_input_json = deepcopy(state.get("awaiting_input_json"))
    session.context_state_json = deepcopy(state.get("context_state_json") or {})
    session.summary = state.get("summary")
    session.last_agent_question = state.get("last_agent_question")


def _prior_result(result: TaskExecutionResult) -> dict[str, Any]:
    return {
        "task_frame_id": result.task_frame_id,
        "status": result.status,
        "task_summary": result.task_summary,
        "slot_updates": result.slot_updates,
        "capability_results": result.capability_results,
        "artifacts": result.artifacts,
        "structured_result": result.structured_result,
    }


def _source_user_message(db: Any, row: HarnessTaskFrameRecord) -> str:
    message = db.get(Message, row.source_turn_id)
    if message is None or message.role != "user":
        return ""
    return str(message.content or "").strip()


def _sibling_task_intents(
    db: Any,
    row: HarnessTaskFrameRecord,
) -> list[str]:
    """Return work from the same user turn that belongs to another TaskFrame."""

    siblings = db.exec(
        select(HarnessTaskFrameRecord).where(
            HarnessTaskFrameRecord.session_id == row.session_id,
            HarnessTaskFrameRecord.source_turn_id == row.source_turn_id,
            HarnessTaskFrameRecord.id != row.id,
        )
    ).all()
    return [
        str(item.user_intent or "").strip()
        for item in siblings
        if str(item.user_intent or "").strip()
    ]


def _skill_step_timeout_seconds(skill: Skill | None) -> int | None:
    if skill is None or not isinstance(skill.content_json, dict):
        return None
    raw = skill.content_json.get("step_timeout_seconds")
    if raw in (None, ""):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return max(1, min(value, 3600))


def _dependency_order(
    records: list[HarnessTaskFrameRecord],
) -> list[HarnessTaskFrameRecord]:
    by_id = {row.task_id: row for row in records}
    remaining = list(records)
    ordered: list[HarnessTaskFrameRecord] = []
    resolved: set[str] = set()
    while remaining:
        ready = [
            row
            for row in remaining
            if all(
                dependency_id in resolved or dependency_id not in by_id
                for dependency_id in row.depends_on_json or []
            )
        ]
        if not ready:
            ordered.extend(remaining)
            break
        for row in ready:
            ordered.append(row)
            resolved.add(row.task_id)
            remaining.remove(row)
    return ordered


class HarnessV2Engine(TurnCoordinator):
    """Retired name retained only to fail explicitly for stale imports/configurations."""

    def __init__(self, *args, **kwargs):
        raise RuntimeError("HARNESS_V2_RETIRED: use the registered Harness v3 runtime")
