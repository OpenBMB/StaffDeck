from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api import teams as teams_api
from app.channels.adapters.feishu import FeishuAdapter
from app.channels.service_outbox import run_delivery_daemon, stage_channel_delivery
from app.core import AgentLoop
from app.db.models import (
    AgentEvent,
    AgentProfile,
    ChannelBinding,
    ChannelDelivery,
    ChannelInboundEvent,
    ChatSession,
    HarnessInvocationRecord,
    Message,
    Team,
    TeamRun,
    TeamTask,
    TeamTaskEvent,
    TeamWakeEvent,
    Tenant,
    User,
    utc_now,
)
from app.session.session_schema import (
    ChatTurnRequest,
    ChatTurnResponse,
    PlannedTaskFrame,
    SessionPublic,
)
from app.teams import wakeup
from app.teams.schema import (
    ReviewOverrideRequest,
    TeamCreateRequest,
    TeamLeaderUpdateRequest,
    TeamMemberAddRequest,
    TeamTaskResumeRequest,
    TeamTLChatRequest,
    TeamUpdateRequest,
)
from app.teams.service import (
    TeamTaskTransitionError,
    add_member,
    apply_task_transition,
    create_team,
    parse_tl_review,
    parse_tl_task_assignments,
    set_leader,
    task_activation_state,
)
from app.teams.wakeup import (
    claim_wake_event,
    dispatch_pending_wake_events,
    enqueue_wake_event,
    execute_wake_event,
    recover_orphaned_wake_events,
)


def _test_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _admin_user() -> User:
    return User(
        id="user_admin", tenant_id="tenant_demo", username="ops", role="admin", password_hash="test"
    )


def _member_user() -> User:
    return User(
        id="user_member",
        tenant_id="tenant_demo",
        username="member",
        role="member",
        password_hash="test",
    )


def _seed_agents(db: Session) -> None:
    db.add(Tenant(id="tenant_demo", name="Demo"))
    db.add(Tenant(id="tenant_other", name="Other"))
    db.add(AgentProfile(id="agent_tl", tenant_id="tenant_demo", name="TL"))
    db.add(AgentProfile(id="agent_worker", tenant_id="tenant_demo", name="Worker"))
    db.add(AgentProfile(id="agent_worker2", tenant_id="tenant_demo", name="Worker2"))
    db.add(AgentProfile(id="agent_outside", tenant_id="tenant_other", name="Outsider"))
    db.commit()


def _seed_team(db: Session) -> Team:
    _seed_agents(db)
    team = create_team(
        db,
        tenant_id="tenant_demo",
        name="增长团队",
        description=None,
        owner_user_id="user_admin",
    )
    add_member(db, team, agent_id="agent_tl", role="leader")
    add_member(db, team, agent_id="agent_worker")
    return team


def _make_task(db: Session, team: Team, *, status: str = "pending") -> TeamTask:
    task = TeamTask(
        team_id=team.id,
        tenant_id=team.tenant_id,
        title="调研竞品",
        description="输出调研报告",
        status=status,
        created_by_user_id="user_admin",
        created_by_tl=True,
        assignee_agent_id="agent_worker",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def _stub_start_wakeup(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """把异步唤醒改成同步收集,避免测试里真的起线程。"""
    started: list[str] = []
    monkeypatch.setattr(wakeup, "start_wakeup_async", started.append)
    monkeypatch.setattr(teams_api, "start_wakeup_async", started.append)
    return started


# ---------- 团队与成员 CRUD ----------


def test_team_crud_and_unique_name() -> None:
    with _test_session() as db:
        _seed_agents(db)
        admin = _admin_user()
        team = teams_api.create_team_endpoint(
            TeamCreateRequest(tenant_id="tenant_demo", name="增长团队"), db, admin
        )
        assert team.owner_user_id == "user_admin"
        assert team.status == "active"

        with pytest.raises(HTTPException) as exc_info:
            teams_api.create_team_endpoint(
                TeamCreateRequest(tenant_id="tenant_demo", name="增长团队"), db, admin
            )
        assert exc_info.value.status_code == 409

        teams = teams_api.list_teams("tenant_demo", db, admin)
        assert [item.name for item in teams] == ["增长团队"]

        detail = teams_api.get_team_endpoint(team.id, "tenant_demo", db, admin)
        assert detail.id == team.id

        updated = teams_api.update_team_endpoint(
            team.id,
            TeamUpdateRequest(tenant_id="tenant_demo", description="负责增长"),
            db,
            admin,
        )
        assert updated.description == "负责增长"

        assert teams_api.delete_team_endpoint(team.id, "tenant_demo", db, admin) == {"ok": True}
        assert teams_api.list_teams("tenant_demo", db, admin) == []


def test_delete_team_cascades_members_and_tasks() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        enqueue_wake_event(
            db, team=team, target_agent_id="agent_worker",
            trigger_type="task_assigned", payload={"task_id": task.id},
        )
        db.commit()
        assert teams_api.delete_team_endpoint(team.id, "tenant_demo", db, _admin_user()) == {
            "ok": True
        }
        assert db.get(TeamTask, task.id) is None
        assert db.exec(select(TeamWakeEvent)).all() == []


def test_member_add_remove_and_constraints() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        admin = _admin_user()

        with pytest.raises(HTTPException) as exc_info:
            teams_api.add_member_endpoint(
                team.id,
                TeamMemberAddRequest(tenant_id="tenant_demo", agent_id="agent_worker"),
                db,
                admin,
            )
        assert exc_info.value.status_code == 409

        with pytest.raises(HTTPException) as exc_info:
            teams_api.add_member_endpoint(
                team.id,
                TeamMemberAddRequest(tenant_id="tenant_demo", agent_id="agent_outside"),
                db,
                admin,
            )
        assert exc_info.value.status_code == 404

        member = teams_api.add_member_endpoint(
            team.id,
            TeamMemberAddRequest(tenant_id="tenant_demo", agent_id="agent_worker2"),
            db,
            admin,
        )
        assert member.role == "member"
        assert member.agent_name == "Worker2"

        assert teams_api.remove_member_endpoint(
            team.id, "agent_worker2", "tenant_demo", db, admin
        ) == {"ok": True}


def test_leader_uniqueness_and_reassign() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        add_member(db, team, agent_id="agent_worker2")
        admin = _admin_user()

        leader = teams_api.set_leader_endpoint(
            team.id,
            TeamLeaderUpdateRequest(tenant_id="tenant_demo", agent_id="agent_worker2"),
            db,
            admin,
        )
        assert leader.role == "leader"

        detail = teams_api.get_team_endpoint(team.id, "tenant_demo", db, admin)
        leaders = [item for item in detail.members if item.role == "leader"]
        assert len(leaders) == 1
        assert leaders[0].agent_id == "agent_worker2"
        old_tl = next(item for item in detail.members if item.agent_id == "agent_tl")
        assert old_tl.role == "member"

        # 换任不存在的成员 -> 404
        with pytest.raises(HTTPException) as exc_info:
            set_leader(db, team, "agent_outside")
        assert exc_info.value.status_code == 404


def test_manage_permission_owner_or_admin() -> None:
    with _test_session() as db:
        _seed_agents(db)
        team = teams_api.create_team_endpoint(
            TeamCreateRequest(tenant_id="tenant_demo", name="增长团队"), db, _member_user()
        )
        # 非 owner 非 admin 不可管
        with pytest.raises(HTTPException) as exc_info:
            teams_api.update_team_endpoint(
                team.id,
                TeamUpdateRequest(tenant_id="tenant_demo", description="x"),
                db,
                _admin_user_other(),
            )
        assert exc_info.value.status_code == 403
        # owner(普通成员角色)可管
        updated = teams_api.update_team_endpoint(
            team.id,
            TeamUpdateRequest(tenant_id="tenant_demo", description="y"),
            db,
            _member_user(),
        )
        assert updated.description == "y"


def _admin_user_other() -> User:
    return User(
        id="user_other",
        tenant_id="tenant_demo",
        username="other",
        role="member",
        password_hash="test",
    )


# ---------- 任务状态机 ----------


def test_task_state_machine_transitions() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        kwargs = {"actor_type": "agent", "actor_id": "agent_worker", "event_type": "test"}

        with pytest.raises(TeamTaskTransitionError):
            apply_task_transition(db, task, "done", **kwargs)
        # pending -> bidding 为任务池竞标入口(增量 3 激活)
        apply_task_transition(db, task, "bidding", **kwargs)
        apply_task_transition(db, task, "pending", **kwargs)

        apply_task_transition(db, task, "in_progress", **kwargs)
        apply_task_transition(db, task, "review", **kwargs)
        apply_task_transition(db, task, "rework", **kwargs)
        apply_task_transition(db, task, "in_progress", **kwargs)
        apply_task_transition(db, task, "review", **kwargs)
        apply_task_transition(db, task, "done", **kwargs)
        assert task.version == 8
        with pytest.raises(TeamTaskTransitionError):
            apply_task_transition(db, task, "in_progress", **kwargs)


# ---------- TL 结构化输出解析 ----------


def test_parse_tl_task_assignments_ok() -> None:
    reply = (
        "好的,我来拆解。\n"
        '```json\n{"team_tasks": [{"title": "调研", "description": "竞品分析", '
        '"assignee_agent_id": "agent_worker"}]}\n```'
    )
    tasks = parse_tl_task_assignments(reply)
    assert tasks == [
        {"title": "调研", "description": "竞品分析", "assignee_agent_id": "agent_worker"}
    ]


def test_parse_tl_task_assignments_keeps_dependency_graph_fields() -> None:
    reply = (
        '```json\n{"team_tasks": ['
        '{"client_ref": "source", "title": "收集资料", '
        '"assignee_agent_id": "agent_worker"}, '
        '{"client_ref": "summary", "title": "汇总结论", '
        '"assignee_agent_id": "agent_worker2", "depends_on": ["source"], '
        '"activation_condition": {"type": "minimum_succeeded", "minimum": 1}}'
        "]}\n```"
    )

    assert parse_tl_task_assignments(reply)[1] == {
        "client_ref": "summary",
        "title": "汇总结论",
        "assignee_agent_id": "agent_worker2",
        "depends_on": ["source"],
        "activation_condition": {"type": "minimum_succeeded", "minimum": 1},
    }


def test_parse_tl_task_assignments_no_block_or_bad_json() -> None:
    assert parse_tl_task_assignments("随便聊聊,没有代码块") == []
    assert parse_tl_task_assignments('```json\n{"team_tasks": [坏掉的\n```') == []
    # title 缺失的条目被跳过;assignee 缺省表示投入任务池竞标(增量 3)
    reply = '```json\n{"team_tasks": [{"title": "", "assignee_agent_id": "a"}, {"title": "x"}]}\n```'
    assert parse_tl_task_assignments(reply) == [{"title": "x"}]


def test_parse_tl_review() -> None:
    reply = '验收完毕\n```json\n{"team_review": {"verdict": "rework", "comment": "重做"}}\n```'
    assert parse_tl_review(reply) == {"verdict": "rework", "comment": "重做"}
    assert parse_tl_review("没有块") is None
    assert parse_tl_review('```json\n{"team_review": {"verdict": "unknown"}}\n```') is None


# ---------- TL 对话入口 ----------


def test_tl_chat_creates_tasks_and_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        started = _stub_start_wakeup(monkeypatch)

        def fake_handle_turn(self, request):
            assert request.interaction_mode == "team_tl"
            assert request.message == "帮我调研竞品"
            # 团队上下文仅注入运行时，不写入可见消息。
            assert "agent_worker" in (request.context_injection or "")
            reply = (
                "收到,派给 Worker。\n"
                '```json\n{"team_tasks": [{"title": "竞品调研", '
                '"assignee_agent_id": "agent_worker"}, '
                '{"title": "外人任务", "assignee_agent_id": "agent_outside"}]}\n```'
            )
            return ChatTurnResponse(
                reply=reply,
                session_id=request.session_id,
                session_state=SessionPublic(
                    session_id=request.session_id, tenant_id=request.tenant_id
                ),
            )

        monkeypatch.setattr(AgentLoop, "handle_turn", fake_handle_turn)

        response = teams_api.tl_chat_endpoint(
            team.id,
            TeamTLChatRequest(tenant_id="tenant_demo", message="帮我调研竞品"),
            db,
            _admin_user(),
        )
        # 非成员 agent 的指派被跳过
        assert len(response.created_tasks) == 1
        task = response.created_tasks[0]
        assert task.status == "pending"
        assert task.assignee_agent_id == "agent_worker"
        assert task.created_by_tl is True
        assert "```json" not in response.reply

        wakes = db.exec(select(TeamWakeEvent)).all()
        assert len(wakes) == 1
        assert wakes[0].trigger_type == "task_assigned"
        assert wakes[0].status == "pending"
        assert wakes[0].payload_json["task_id"] == task.id
        assert started == [wakes[0].id]

        # 审计流水
        detail = teams_api.get_team_task(team.id, task.id, "tenant_demo", db, _admin_user())
        assert [item.event_type for item in detail.events] == ["task_created"]


def test_tl_chat_does_not_repair_natural_language_into_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺少执行输入时的澄清回复不能被关键词启发式转换成成员任务。"""
    with _test_session() as db:
        team = _seed_team(db)
        started = _stub_start_wakeup(monkeypatch)
        requests: list[ChatTurnRequest] = []

        def fake_handle_turn(self, request):
            requests.append(request)
            return ChatTurnResponse(
                reply=(
                    "收到，我负责商品比价与购买，行政负责后续报销。"
                    "请问您具体想购买什么商品？"
                ),
                session_id=request.session_id,
                session_state=SessionPublic(
                    session_id=request.session_id,
                    tenant_id=request.tenant_id,
                    awaiting_input={"question": "具体想购买什么商品？"},
                ),
            )

        monkeypatch.setattr(AgentLoop, "handle_turn", fake_handle_turn)
        response = teams_api.tl_chat_endpoint(
            team.id,
            TeamTLChatRequest(
                tenant_id="tenant_demo",
                message="我想买个东西，然后行政帮我报销一下",
            ),
            db,
            _admin_user(),
        )

        assert len(requests) == 1
        assert response.created_tasks == []
        assert db.exec(select(TeamTask)).all() == []
        assert db.exec(select(TeamWakeEvent)).all() == []
        assert started == []


def test_tl_chat_blocks_dependent_tasks_until_predecessor_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        add_member(db, team, agent_id="agent_worker2")
        started = _stub_start_wakeup(monkeypatch)

        def fake_handle_turn(self, request):
            reply = (
                "已按依赖关系安排。\n"
                '```json\n{"team_tasks": ['
                '{"client_ref": "collect", "title": "收集资料", '
                '"assignee_agent_id": "agent_worker"}, '
                '{"client_ref": "publish", "title": "发布报告", '
                '"assignee_agent_id": "agent_worker2", "depends_on": ["collect"], '
                '"activation_condition": {"type": "all_succeeded"}}'
                "]}\n```"
            )
            return ChatTurnResponse(
                reply=reply,
                session_id=request.session_id,
                session_state=SessionPublic(
                    session_id=request.session_id, tenant_id=request.tenant_id
                ),
            )

        monkeypatch.setattr(AgentLoop, "handle_turn", fake_handle_turn)
        response = teams_api.tl_chat_endpoint(
            team.id,
            TeamTLChatRequest(tenant_id="tenant_demo", message="先收集资料，再发布报告"),
            db,
            _admin_user(),
        )
        by_title = {item.title: item for item in response.created_tasks}
        source = db.get(TeamTask, by_title["收集资料"].id)
        dependent = db.get(TeamTask, by_title["发布报告"].id)
        assert source is not None and dependent is not None
        assert source.status == "pending"
        assert dependent.status == "blocked"
        assert dependent.depends_on_task_ids_json == [source.id]
        assert len(started) == 1

        for status in ("in_progress", "review", "done"):
            apply_task_transition(
                db,
                source,
                status,
                actor_type="agent",
                actor_id="agent_worker",
                event_type=f"test_{status}",
            )
        db.commit()
        activated = wakeup.activate_ready_tasks(db, team)
        db.refresh(dependent)

        assert [task.id for task in activated] == [dependent.id]
        assert dependent.status == "pending"
        assert len(started) == 2
        wakes = [
            item
            for item in db.exec(select(TeamWakeEvent)).all()
            if item.payload_json.get("task_id") == dependent.id
        ]
        assert len(wakes) == 1


def test_publish_team_planner_frames_persists_parallel_and_serial_dag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        add_member(db, team, agent_id="agent_worker2")
        started = _stub_start_wakeup(monkeypatch)
        session = ChatSession(
            id="session-team-plan",
            tenant_id=team.tenant_id,
            user_id="user_admin",
            agent_id="agent_tl",
            team_id=team.id,
            title=f"团队 {team.name} · TL 对话",
        )
        db.add(session)
        db.commit()
        frames = [
            PlannedTaskFrame(
                task_id="collect",
                kind="conversation",
                user_intent="收集制度资料",
                requirements=["检索并整理制度原文"],
                execution_target="team_member",
                assignee_agent_id="agent_worker",
            ),
            PlannedTaskFrame(
                task_id="analyze",
                kind="conversation",
                user_intent="分析制度差异",
                requirements=["基于资料给出差异分析"],
                depends_on_task_ids=["collect"],
                execution_target="team_member",
                assignee_agent_id="agent_worker2",
                activation_condition={"type": "all_succeeded"},
            ),
        ]

        result = wakeup.publish_team_planner_frames(
            db,
            team=team,
            session=session,
            source_turn_id="message-source",
            created_by_user_id="user_admin",
            frames=frames,
        )

        assert result is not None
        run = db.get(TeamRun, result.run_id)
        assert run is not None
        assert run.status == "running"
        tasks = list(
            db.exec(
                select(TeamTask)
                .where(TeamTask.team_run_id == run.id)
                .order_by(TeamTask.created_at)
            ).all()
        )
        assert [task.status for task in tasks] == ["pending", "blocked"]
        assert tasks[1].depends_on_task_ids_json == [tasks[0].id]
        assert tasks[1].activation_condition_json == {"type": "all_succeeded"}
        wakes = db.exec(select(TeamWakeEvent)).all()
        assert len(wakes) == 1
        assert wakes[0].payload_json == {
            "task_id": tasks[0].id,
            "team_run_id": run.id,
        }
        assert started == [wakes[0].id]

        repeated = wakeup.publish_team_planner_frames(
            db,
            team=team,
            session=session,
            source_turn_id="message-source",
            created_by_user_id="user_admin",
            frames=frames,
        )
        assert repeated == result
        assert len(db.exec(select(TeamTask)).all()) == 2
        assert len(db.exec(select(TeamWakeEvent)).all()) == 1


def test_member_task_message_includes_completed_dependency_outputs() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        source = _make_task(db, team, status="done")
        source.report_json = {
            "full_reply": "已找到采购制度第三版。",
            "citations": [{"title": "采购制度"}],
            "artifacts": [{"path": "results/policy.md"}],
        }
        db.add(source)
        db.commit()
        dependent = TeamTask(
            team_id=team.id,
            tenant_id=team.tenant_id,
            title="分析制度",
            status="blocked",
            assignee_agent_id="agent_worker",
            depends_on_task_ids_json=[source.id],
        )
        db.add(dependent)
        db.commit()

        message = wakeup.build_member_task_message(db, team, dependent, rework=False)

        assert "已完成的前置任务结果" in message
        assert "已找到采购制度第三版" in message
        assert "采购制度" in message
        assert "results/policy.md" in message


def test_team_progress_message_updates_after_each_member_result() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        tl_session = ChatSession(
            id="session-progress-tl",
            tenant_id=team.tenant_id,
            user_id="user_admin",
            agent_id="agent_tl",
            team_id=team.id,
            title=f"团队 {team.name} · TL 对话",
        )
        run = TeamRun(
            id="team-run-progress",
            team_id=team.id,
            tenant_id=team.tenant_id,
            tl_session_id=tl_session.id,
            source_turn_id="source-turn-progress",
            created_by_user_id="user_admin",
            status="running",
        )
        progress_message = Message(
            id="message-progress",
            tenant_id=team.tenant_id,
            session_id=tl_session.id,
            role="assistant",
            content="已完成 2 个团队任务的拆分与派发。",
            metadata_json={"team_run_id": run.id},
        )
        tasks = [
            TeamTask(
                team_id=team.id,
                tenant_id=team.tenant_id,
                team_run_id=run.id,
                title="查询请假制度",
                status="done",
                assignee_agent_id="agent_worker",
            ),
            TeamTask(
                team_id=team.id,
                tenant_id=team.tenant_id,
                team_run_id=run.id,
                title="查询办公用品制度",
                status="in_progress",
                assignee_agent_id="agent_worker2",
            ),
        ]
        db.add(tl_session)
        db.add(run)
        db.add(progress_message)
        db.add_all(tasks)
        db.commit()

        wakeup._update_team_run_progress_message(db, run, tasks)
        db.commit()

        db.refresh(progress_message)
        assert progress_message.content == (
            "已收到 1/2 项成员回复。\n"
            "- Worker｜查询请假制度：已完成\n"
            "- Worker2｜查询办公用品制度：进行中"
        )
        progress = progress_message.metadata_json["team_progress"]
        assert progress["phase"] == "collecting"
        assert progress["completed_tasks"] == 1
        assert progress["total_tasks"] == 2
        assert progress["status_text"] == "正在等待其他成员完成"
        assert [
            (entry["assignee_name"], entry["status"], entry["status_label"])
            for entry in progress["tasks"]
        ] == [
            ("Worker", "done", "已完成"),
            ("Worker2", "in_progress", "进行中"),
        ]


def test_team_progress_message_labels_review_and_needs_input_tasks() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        tl_session = ChatSession(
            id="session-progress-review-tl",
            tenant_id=team.tenant_id,
            user_id="user_admin",
            agent_id="agent_tl",
            team_id=team.id,
            title=f"团队 {team.name} · TL 对话",
        )
        run = TeamRun(
            id="team-run-progress-review",
            team_id=team.id,
            tenant_id=team.tenant_id,
            tl_session_id=tl_session.id,
            source_turn_id="source-turn-progress-review",
            created_by_user_id="user_admin",
            status="running",
        )
        progress_message = Message(
            id="message-progress-review",
            tenant_id=team.tenant_id,
            session_id=tl_session.id,
            role="assistant",
            content="已完成 2 个团队任务的拆分与派发。",
            metadata_json={"team_run_id": run.id},
        )
        tasks = [
            TeamTask(
                team_id=team.id,
                tenant_id=team.tenant_id,
                team_run_id=run.id,
                title="输出迁移方案",
                status="review",
                assignee_agent_id="agent_worker",
            ),
            TeamTask(
                team_id=team.id,
                tenant_id=team.tenant_id,
                team_run_id=run.id,
                title="核对合同条款",
                status="escalated",
                assignee_agent_id="agent_worker2",
                report_json={"needs_input": True},
            ),
        ]
        db.add(tl_session)
        db.add(run)
        db.add(progress_message)
        db.add_all(tasks)
        db.commit()

        wakeup._update_team_run_progress_message(db, run, tasks)
        db.commit()

        db.refresh(progress_message)
        assert progress_message.content == (
            "已收到 1/2 项成员回复。\n"
            "- Worker｜输出迁移方案：已提交，待验收\n"
            "- Worker2｜核对合同条款：等待人工补充信息"
        )
        db.refresh(tl_session)
        assert tl_session.summary == "最近回复：已收到 1/2 项成员回复。"


def test_tl_chat_rejects_cyclic_dependency_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        started = _stub_start_wakeup(monkeypatch)

        def fake_handle_turn(self, request):
            return ChatTurnResponse(
                reply=(
                    '```json\n{"team_tasks": ['
                    '{"client_ref": "a", "title": "A", "depends_on": ["b"]}, '
                    '{"client_ref": "b", "title": "B", "depends_on": ["a"]}'
                    "]}\n```"
                ),
                session_id=request.session_id,
                session_state=SessionPublic(
                    session_id=request.session_id, tenant_id=request.tenant_id
                ),
            )

        monkeypatch.setattr(AgentLoop, "handle_turn", fake_handle_turn)
        response = teams_api.tl_chat_endpoint(
            team.id,
            TeamTLChatRequest(tenant_id="tenant_demo", message="创建循环任务"),
            db,
            _admin_user(),
        )

        assert response.created_tasks == []
        assert db.exec(select(TeamTask)).all() == []
        assert db.exec(select(TeamWakeEvent)).all() == []
        assert started == []


def test_tl_chat_rejects_duplicate_dependency_references(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        started = _stub_start_wakeup(monkeypatch)

        def fake_handle_turn(self, request):
            return ChatTurnResponse(
                reply=(
                    '```json\n{"team_tasks": ['
                    '{"client_ref": "shared", "title": "A"}, '
                    '{"client_ref": "shared", "title": "B"}'
                    "]}\n```"
                ),
                session_id=request.session_id,
                session_state=SessionPublic(
                    session_id=request.session_id, tenant_id=request.tenant_id
                ),
            )

        monkeypatch.setattr(AgentLoop, "handle_turn", fake_handle_turn)
        response = teams_api.tl_chat_endpoint(
            team.id,
            TeamTLChatRequest(tenant_id="tenant_demo", message="创建两项任务"),
            db,
            _admin_user(),
        )

        assert response.created_tasks == []
        assert db.exec(select(TeamTask)).all() == []
        assert db.exec(select(TeamWakeEvent)).all() == []
        assert started == []


@pytest.mark.parametrize(
    ("condition", "source_statuses", "needs_input", "expected"),
    [
        ({"type": "all_succeeded"}, ["done", "done"], [False, False], "ready"),
        ({"type": "any_succeeded"}, ["done", "in_progress"], [False, False], "ready"),
        (
            {"type": "minimum_succeeded", "minimum": 2},
            ["done", "done", "in_progress"],
            [False, False, False],
            "ready",
        ),
        ({"type": "all_terminal"}, ["done", "escalated"], [False, False], "ready"),
        ({"type": "all_succeeded"}, ["done", "escalated"], [False, False], "impossible"),
        ({"type": "all_terminal"}, ["done", "escalated"], [False, True], "blocked"),
    ],
)
def test_task_activation_state_supports_generic_fan_in_conditions(
    condition: dict[str, object],
    source_statuses: list[str],
    needs_input: list[bool],
    expected: str,
) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        sources: list[TeamTask] = []
        for index, (status, waiting) in enumerate(
            zip(source_statuses, needs_input, strict=True),
            1,
        ):
            source = TeamTask(
                team_id=team.id,
                tenant_id=team.tenant_id,
                title=f"前置任务 {index}",
                status=status,
                created_by_user_id="user_admin",
                created_by_tl=True,
                report_json={"needs_input": True} if waiting else {},
            )
            db.add(source)
            db.flush()
            sources.append(source)
        dependent = TeamTask(
            team_id=team.id,
            tenant_id=team.tenant_id,
            title="汇聚任务",
            status="blocked",
            created_by_user_id="user_admin",
            created_by_tl=True,
            depends_on_task_ids_json=[item.id for item in sources],
            activation_condition_json=condition,
        )
        db.add(dependent)
        db.flush()

        assert task_activation_state(db, dependent) == expected


def test_tl_chat_requires_leader() -> None:
    with _test_session() as db:
        _seed_agents(db)
        team = create_team(
            db, tenant_id="tenant_demo", name="无TL团队",
            description=None, owner_user_id="user_admin",
        )
        with pytest.raises(HTTPException) as exc_info:
            teams_api.tl_chat_endpoint(
                team.id,
                TeamTLChatRequest(tenant_id="tenant_demo", message="hi"),
                db,
                _admin_user(),
            )
        assert exc_info.value.status_code == 400


# ---------- 唤醒链路:成员执行 + TL 验收 ----------


def test_member_execution_report_then_tl_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        wake = enqueue_wake_event(
            db, team=team, target_agent_id="agent_worker",
            trigger_type="task_assigned", payload={"task_id": task.id},
        )
        db.commit()
        started = _stub_start_wakeup(monkeypatch)
        monkeypatch.setattr(wakeup, "run_agent_turn", lambda *args, **kwargs: "完成报告:已交付")
        monkeypatch.setattr(wakeup, "_team_harness_outcome", lambda *args, **kw: "completed")

        assert claim_wake_event(db, wake.id) is True
        execute_wake_event(db, db.get(TeamWakeEvent, wake.id))

        db.refresh(task)
        assert task.status == "review"
        assert task.report_json["full_reply"] == "完成报告:已交付"
        assert task.session_id is not None

        tl_wakes = db.exec(
            select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == "task_report")
        ).all()
        assert len(tl_wakes) == 1
        assert tl_wakes[0].target_agent_id == "agent_tl"
        assert tl_wakes[0].status == "pending"
        assert started == [tl_wakes[0].id]
        assert db.get(TeamWakeEvent, wake.id).status == "done"


def test_planner_member_completion_skips_review_and_enqueues_one_synthesis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        tl_session = ChatSession(
            id="session-planner-tl",
            tenant_id=team.tenant_id,
            user_id="user_admin",
            agent_id="agent_tl",
            team_id=team.id,
            title=f"团队 {team.name} · TL 对话",
        )
        run = TeamRun(
            id="team-run-member",
            team_id=team.id,
            tenant_id=team.tenant_id,
            tl_session_id=tl_session.id,
            source_turn_id="source-turn-member",
            created_by_user_id="user_admin",
            status="running",
        )
        task = TeamTask(
            team_id=team.id,
            tenant_id=team.tenant_id,
            team_run_id=run.id,
            source_turn_id=run.source_turn_id,
            title="完成市场分析",
            status="pending",
            created_by_user_id="user_admin",
            created_by_tl=True,
            assignee_agent_id="agent_worker",
        )
        progress_message = Message(
            id="message-team-progress",
            tenant_id=team.tenant_id,
            session_id=tl_session.id,
            role="assistant",
            content="已完成 1 个团队任务的拆分与派发。",
            metadata_json={
                "team_run_id": run.id,
                "team_progress": {
                    "phase": "collecting",
                    "completed_tasks": 0,
                    "total_tasks": 1,
                    "status_text": "正在等待成员回复",
                },
            },
        )
        db.add(tl_session)
        db.add(run)
        db.add(task)
        db.add(progress_message)
        db.flush()
        wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_worker",
            trigger_type="task_assigned",
            payload={"task_id": task.id, "team_run_id": run.id},
        )
        db.commit()
        started = _stub_start_wakeup(monkeypatch)
        monkeypatch.setattr(wakeup, "run_agent_turn", lambda *args, **kwargs: "市场分析完成")
        monkeypatch.setattr(wakeup, "_team_harness_outcome", lambda *args, **kwargs: "completed")

        assert claim_wake_event(db, wake.id) is True
        execute_wake_event(db, db.get(TeamWakeEvent, wake.id))

        db.refresh(task)
        db.refresh(run)
        assert task.status == "done"
        assert task.report_json["full_reply"] == "市场分析完成"
        assert run.status == "synthesizing"
        db.refresh(progress_message)
        assert progress_message.content == (
            "已收到全部 1 项成员回复。\n- Worker｜完成市场分析：已完成"
        )
        progress = progress_message.metadata_json["team_progress"]
        assert progress["phase"] == "synthesizing"
        assert progress["completed_tasks"] == 1
        assert progress["total_tasks"] == 1
        assert progress["status_text"] == "正在整理答案"
        assert [entry["status_label"] for entry in progress["tasks"]] == ["已完成"]
        assert db.exec(
            select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == "task_report")
        ).all() == []
        synthesis_wakes = db.exec(
            select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == "team_synthesis")
        ).all()
        assert len(synthesis_wakes) == 1
        assert synthesis_wakes[0].payload_json == {"team_run_id": run.id}
        assert started == [synthesis_wakes[0].id]
        assert wakeup.maybe_enqueue_team_synthesis(db, team, run.id) is None
        assert len(
            db.exec(
                select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == "team_synthesis")
            ).all()
        ) == 1


def test_team_synthesis_publishes_final_answer_on_original_tl_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        tl_session = ChatSession(
            id="session-final-tl",
            tenant_id=team.tenant_id,
            user_id="user_admin",
            agent_id="agent_tl",
            team_id=team.id,
            title=f"团队 {team.name} · TL 对话",
        )
        source = Message(
            id="message-final-source",
            tenant_id=team.tenant_id,
            session_id=tl_session.id,
            role="user",
            content="比较两个方案并给出建议",
        )
        run = TeamRun(
            id="team-run-final",
            team_id=team.id,
            tenant_id=team.tenant_id,
            tl_session_id=tl_session.id,
            source_turn_id=source.id,
            created_by_user_id="user_admin",
            status="synthesizing",
        )
        task = TeamTask(
            team_id=team.id,
            tenant_id=team.tenant_id,
            team_run_id=run.id,
            source_turn_id=source.id,
            title="比较方案",
            status="done",
            assignee_agent_id="agent_worker",
            report_json={
                "full_reply": "方案 A 成本更低[1]。",
                "citations": [
                    {
                        "label": "[1]",
                        "title": "方案 A 成本表",
                        "source_path": "knowledge://plan-a",
                    }
                ],
            },
        )
        second_task = TeamTask(
            team_id=team.id,
            tenant_id=team.tenant_id,
            team_run_id=run.id,
            source_turn_id=source.id,
            title="检查风险",
            status="done",
            assignee_agent_id="agent_worker",
            report_json={
                "full_reply": "方案 B 风险更小[1]。",
                "citations": [
                    {
                        "label": "[1]",
                        "title": "方案 B 风险表",
                        "source_path": "knowledge://plan-b",
                    }
                ],
            },
        )
        progress_message = Message(
            id="message-final-progress",
            tenant_id=team.tenant_id,
            session_id=tl_session.id,
            role="assistant",
            content="已收到全部 2 项成员回复。",
            metadata_json={
                "team_run_id": run.id,
                "team_progress": {
                    "phase": "synthesizing",
                    "completed_tasks": 2,
                    "total_tasks": 2,
                    "status_text": "正在整理答案",
                },
            },
        )
        db.add(tl_session)
        db.add(source)
        db.add(run)
        db.add(task)
        db.add(second_task)
        db.add(progress_message)
        db.flush()
        wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_tl",
            trigger_type="team_synthesis",
            payload={"team_run_id": run.id},
        )
        db.commit()
        synthesis_messages: list[str] = []

        def fake_team_turn(*args: object, **kwargs: object) -> str:
            synthesis_messages.append(str(kwargs["message"]))
            return "综合建议：优先方案 A，并为关键风险设置兜底。"

        monkeypatch.setattr(
            wakeup,
            "run_agent_turn",
            fake_team_turn,
        )

        assert claim_wake_event(db, wake.id) is True
        execute_wake_event(db, db.get(TeamWakeEvent, wake.id))

        db.refresh(run)
        assert run.status == "completed"
        assert run.synthesis_session_id
        final = db.get(Message, run.final_message_id)
        assert final is not None
        assert final.session_id == tl_session.id
        assert final.content == "综合建议：优先方案 A，并为关键风险设置兜底。"
        assert "方案 A 成本更低[1]" in synthesis_messages[0]
        assert "方案 B 风险更小[2]" in synthesis_messages[0]
        assert "最终回答必须严格使用以下 Markdown 版式" in synthesis_messages[0]
        assert "每个团队任务方向使用 `## <方向名称>` 单独成节" in synthesis_messages[0]
        assert "不要输出单独的“参考来源”" in synthesis_messages[0]
        assert "禁止出现“结构化完成报告”" in synthesis_messages[0]
        assert final.metadata_json["team_run_id"] == run.id
        assert final.metadata_json["team_synthesis"] is True
        assert final.metadata_json["user_message_id"] == source.id
        assert [
            citation["title"] for citation in final.metadata_json["knowledge_citations"]
        ] == ["方案 A 成本表", "方案 B 风险表"]
        db.refresh(progress_message)
        assert progress_message.content == "已收到全部 2 项成员回复，汇总已完成。"
        assert progress_message.metadata_json["team_progress"]["phase"] == "completed"


def test_team_synthesis_sends_a_second_reply_to_the_original_feishu_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posts = []

    def post_reply(self, binding, url, *, params, body):
        posts.append((binding.id, url, body))
        return {"data": {"message_id": f"om_reply_{len(posts)}"}}

    monkeypatch.setattr(FeishuAdapter, "_post", post_reply)
    final_reply = "综合建议：优先方案 A。"
    monkeypatch.setattr(wakeup, "run_agent_turn", lambda *args, **kwargs: final_reply)

    with _test_session() as db:
        team = _seed_team(db)
        binding = ChannelBinding(
            tenant_id=team.tenant_id,
            agent_id="agent_tl",
            channel="feishu",
            team_id=team.id,
            status="active",
            external_account_key="feishu:app:team",
        )
        target = {"message_id": "om_original", "reply_in_thread": True}
        inbound = ChannelInboundEvent(
            tenant_id=team.tenant_id,
            binding_id=binding.id,
            channel="feishu",
            event_id=target["message_id"],
            target_json=target,
            status="done",
        )
        tl_session = ChatSession(
            id="session-feishu-team",
            tenant_id=team.tenant_id,
            agent_id="agent_tl",
            team_id=team.id,
            channel="feishu",
            channel_binding_id=binding.id,
            channel_account_key=binding.external_account_key,
            channel_target_json=target,
        )
        source = Message(
            tenant_id=team.tenant_id,
            session_id=tl_session.id,
            role="user",
            content="请团队比较方案",
            metadata_json={"client_turn_id": inbound.event_id},
        )
        run = TeamRun(
            team_id=team.id,
            tenant_id=team.tenant_id,
            tl_session_id=tl_session.id,
            source_turn_id=source.id,
            status="synthesizing",
        )
        db.add_all([binding, inbound, tl_session, source, run])
        task = _make_task(db, team, status="done")
        task.team_run_id = run.id
        task.report_json = {"full_reply": "方案 A 成本更低。"}
        db.add(task)
        dispatch_reply = "已完成 1 个团队任务的拆分与派发。"
        AgentLoop(db)._finalize_turn(
            tl_session,
            team.tenant_id,
            dispatch_reply,
            user_message_id=source.id,
            assistant_metadata_override={"team_run_id": run.id},
        )
        db.commit()
        run_delivery_daemon(once=True, db_engine=db.get_bind())
        assert len(posts) == 1

        # A subsequent inbound message updates the session target before synthesis ends.
        tl_session.channel_target_json = {"message_id": "om_newer"}
        db.add(tl_session)
        wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_tl",
            trigger_type="team_synthesis",
            payload={"team_run_id": run.id},
        )
        db.commit()
        assert claim_wake_event(db, wake.id)
        execute_wake_event(db, db.get(TeamWakeEvent, wake.id))
        assert run.status == "completed"

        run_delivery_daemon(once=True, db_engine=db.get_bind())
        assert [json.loads(body["content"])["text"] for _, _, body in posts] == [
            dispatch_reply,
            final_reply,
        ]
        for binding_id, url, body in posts:
            assert binding_id == binding.id
            assert url.endswith("/im/v1/messages/om_original/reply")
            assert body["reply_in_thread"] is True
        assert posts[0][2]["uuid"] != posts[1][2]["uuid"]
        final_delivery = db.exec(
            select(ChannelDelivery).where(ChannelDelivery.message_id == run.final_message_id)
        ).one()
        assert final_delivery.status == "delivered"
        final_message = db.get(Message, run.final_message_id)
        stage_channel_delivery(db, tl_session, final_message)
        db.commit()
        run_delivery_daemon(once=True, db_engine=db.get_bind())
        assert len(posts) == 2


def test_tl_review_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = [
        ("approve", "done", None),
        ("escalate", "escalated", None),
        ("rework", "rework", "task_rework"),
    ]
    for verdict, expected_status, expected_wake in cases:
        with _test_session() as db:
            team = _seed_team(db)
            task = _make_task(db, team, status="review")
            task.report_json = {"summary": "报告", "full_reply": "报告全文"}
            wake = enqueue_wake_event(
                db, team=team, target_agent_id="agent_tl",
                trigger_type="task_report", payload={"task_id": task.id},
            )
            db.commit()
            started = _stub_start_wakeup(monkeypatch)
            reply = f'```json\n{{"team_review": {{"verdict": "{verdict}", "comment": "意见"}}}}\n```'
            monkeypatch.setattr(
                wakeup, "run_agent_turn", lambda *args, _reply=reply, **kw: _reply
            )

            assert claim_wake_event(db, wake.id) is True
            execute_wake_event(db, db.get(TeamWakeEvent, wake.id))

            db.refresh(task)
            assert task.status == expected_status
            assert task.review_json["verdict"] == verdict
            assert task.review_json["comment"] == "意见"
            if expected_wake:
                rework_wakes = db.exec(
                    select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == expected_wake)
                ).all()
                assert len(rework_wakes) == 1
                assert rework_wakes[0].target_agent_id == "agent_worker"
                assert started == [rework_wakes[0].id]
            else:
                assert started == []


def test_tl_review_without_verdict_keeps_review(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="review")
        wake = enqueue_wake_event(
            db, team=team, target_agent_id="agent_tl",
            trigger_type="task_report", payload={"task_id": task.id},
        )
        db.commit()
        _stub_start_wakeup(monkeypatch)
        monkeypatch.setattr(wakeup, "run_agent_turn", lambda *args, **kw: "我还需要想想")

        assert claim_wake_event(db, wake.id) is True
        execute_wake_event(db, db.get(TeamWakeEvent, wake.id))
        db.refresh(task)
        assert task.status == "review"
        assert db.get(TeamWakeEvent, wake.id).status == "done"


def test_failed_turn_escalates_task(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        wake = enqueue_wake_event(
            db, team=team, target_agent_id="agent_worker",
            trigger_type="task_assigned", payload={"task_id": task.id},
        )
        db.commit()
        _stub_start_wakeup(monkeypatch)

        def boom(*args, **kwargs):
            raise RuntimeError("LLM 不可用")

        monkeypatch.setattr(wakeup, "run_agent_turn", boom)
        assert claim_wake_event(db, wake.id) is True
        execute_wake_event(db, db.get(TeamWakeEvent, wake.id))

        db.refresh(task)
        assert task.status == "escalated"
        failed = db.get(TeamWakeEvent, wake.id)
        assert failed.status == "failed"
        assert "LLM 不可用" in (failed.error or "")


# ---------- 人改判(HITL override) ----------


def test_override_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="review")
        started = _stub_start_wakeup(monkeypatch)
        admin = _admin_user()

        result = teams_api.override_task_review(
            team.id, task.id,
            ReviewOverrideRequest(tenant_id="tenant_demo", verdict="approve", comment="通过"),
            db, admin,
        )
        assert result.status == "done"
        assert result.review["overridden_by_user_id"] == "user_admin"

        # done 之后不可再改判
        with pytest.raises(HTTPException) as exc_info:
            teams_api.override_task_review(
                team.id, task.id,
                ReviewOverrideRequest(tenant_id="tenant_demo", verdict="rework"),
                db, admin,
            )
        assert exc_info.value.status_code == 409

        # pending 状态不可改判
        task2 = _make_task(db, team)
        with pytest.raises(HTTPException) as exc_info:
            teams_api.override_task_review(
                team.id, task2.id,
                ReviewOverrideRequest(tenant_id="tenant_demo", verdict="approve"),
                db, admin,
            )
        assert exc_info.value.status_code == 409

        # rework:任务退回并唤醒成员
        task3 = _make_task(db, team, status="review")
        result = teams_api.override_task_review(
            team.id, task3.id,
            ReviewOverrideRequest(tenant_id="tenant_demo", verdict="rework", comment="重做"),
            db, admin,
        )
        assert result.status == "rework"
        rework_wakes = db.exec(
            select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == "task_rework")
        ).all()
        assert len(rework_wakes) == 1
        assert rework_wakes[0].payload_json["task_id"] == task3.id
        assert started == [rework_wakes[0].id]

        # escalated 任务也可被人改判回 done
        task4 = _make_task(db, team, status="escalated")
        result = teams_api.override_task_review(
            team.id, task4.id,
            ReviewOverrideRequest(tenant_id="tenant_demo", verdict="approve"),
            db, admin,
        )
        assert result.status == "done"


def test_override_requires_manager() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="review")
        with pytest.raises(HTTPException) as exc_info:
            teams_api.override_task_review(
                team.id, task.id,
                ReviewOverrideRequest(tenant_id="tenant_demo", verdict="approve"),
                db, _admin_user_other(),
            )
        assert exc_info.value.status_code == 403


def test_resume_needs_input_task_with_user_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="escalated")
        task.report_json = {
            "needs_input": True,
            "full_reply": "请提供员工工号和物品清单。",
        }
        db.add(task)
        db.commit()
        started = _stub_start_wakeup(monkeypatch)

        result = teams_api.resume_team_task(
            team.id,
            task.id,
            TeamTaskResumeRequest(
                tenant_id="tenant_demo",
                answer="工号 001，需要 A4 纸 2 包。",
            ),
            db,
            _admin_user(),
        )

        assert result.status == "rework"
        assert result.report["needs_input"] is False
        assert result.review["comment"] == "工号 001，需要 A4 纸 2 包。"
        assert result.events[-1].event_type == "task_input_provided"
        wakes = db.exec(
            select(TeamWakeEvent).where(TeamWakeEvent.trigger_type == "task_rework")
        ).all()
        assert len(wakes) == 1
        assert wakes[0].payload_json["task_id"] == task.id
        assert started == [wakes[0].id]


def test_resume_rejects_task_not_waiting_for_input() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="escalated")

        with pytest.raises(HTTPException) as exc_info:
            teams_api.resume_team_task(
                team.id,
                task.id,
                TeamTaskResumeRequest(tenant_id="tenant_demo", answer="补充信息"),
                db,
                _admin_user(),
            )

        assert exc_info.value.status_code == 409


def test_resume_allows_the_user_who_requested_the_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="escalated")
        task.created_by_user_id = "user_member"
        task.report_json = {"needs_input": True, "full_reply": "请补充信息。"}
        db.add(task)
        db.commit()
        _stub_start_wakeup(monkeypatch)

        result = teams_api.resume_team_task(
            team.id,
            task.id,
            TeamTaskResumeRequest(tenant_id="tenant_demo", answer="补充信息"),
            db,
            _member_user(),
        )

        assert result.status == "rework"


# ---------- 唤醒事件原子认领 ----------


def test_claim_wake_event_only_once() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        wake = enqueue_wake_event(
            db, team=team, target_agent_id="agent_worker",
            trigger_type="task_assigned", payload={"task_id": task.id},
        )
        db.commit()
        assert claim_wake_event(db, wake.id) is True
        # 重复认领(并发/重试)只生效一次
        assert claim_wake_event(db, wake.id) is False
        assert db.get(TeamWakeEvent, wake.id).status == "claimed"


def test_recover_orphaned_claimed_wake_records_audit_event() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_worker",
            trigger_type="task_assigned",
            payload={"task_id": task.id},
        )
        stale_at = utc_now() - timedelta(minutes=10)
        wake.status = "claimed"
        wake.updated_at = stale_at
        db.add(wake)
        db.commit()

        recovered = recover_orphaned_wake_events(
            db,
            now=utc_now(),
            lease_timeout_seconds=60,
        )

        db.expire_all()
        stored = db.get(TeamWakeEvent, wake.id)
        assert recovered == [wake.id]
        assert stored is not None
        assert stored.status == "pending"
        audit_rows = db.exec(
            select(TeamTaskEvent).where(
                TeamTaskEvent.task_id == task.id,
                TeamTaskEvent.event_type == "wake_recovered",
            )
        ).all()
        assert len(audit_rows) == 1
        assert audit_rows[0].payload_json["wake_event_id"] == wake.id
        assert audit_rows[0].payload_json["previous_updated_at"].startswith(
            stale_at.replace(tzinfo=None).isoformat(timespec="seconds")
        )


def test_dispatches_abandoned_pending_wake_once(monkeypatch: pytest.MonkeyPatch) -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team)
        wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_worker",
            trigger_type="task_assigned",
            payload={"task_id": task.id},
        )
        wake.updated_at = utc_now() - timedelta(minutes=1)
        db.add(wake)
        db.commit()
        started: list[str] = []
        monkeypatch.setattr(wakeup, "start_wakeup_async", lambda wake_id: started.append(wake_id) or True)

        dispatched = dispatch_pending_wake_events(db, now=utc_now(), grace_seconds=5)

        assert dispatched == [wake.id]
        assert started == [wake.id]


def test_member_execution_serializes_same_agent_without_blocking_other_agents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一员工占满额度时仅排队自己，不能误伤其他成员的独立任务。"""
    with _test_session() as db:
        team = _seed_team(db)
        add_member(db, team, agent_id="agent_worker2")
        first = _make_task(db, team, status="in_progress")
        queued = _make_task(db, team)
        queued.title = "同成员排队任务"
        other = TeamTask(
            team_id=team.id,
            tenant_id=team.tenant_id,
            title="另一成员并行任务",
            status="pending",
            created_by_user_id="user_admin",
            created_by_tl=True,
            assignee_agent_id="agent_worker2",
        )
        db.add(queued)
        db.add(other)
        db.flush()
        queued_wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_worker",
            trigger_type="task_assigned",
            payload={"task_id": queued.id},
        )
        other_wake = enqueue_wake_event(
            db,
            team=team,
            target_agent_id="agent_worker2",
            trigger_type="task_assigned",
            payload={"task_id": other.id},
        )
        queued_wake.status = "claimed"
        other_wake.status = "claimed"
        db.add(queued_wake)
        db.add(other_wake)
        db.commit()

        executed: list[str] = []

        def fake_execute_member_task(db, event, team, agent):
            executed.append(event.id)

        monkeypatch.setattr(wakeup, "_execute_member_task", fake_execute_member_task)
        monkeypatch.setattr(wakeup, "activate_ready_tasks", lambda *args, **kwargs: [])

        execute_wake_event(db, db.get(TeamWakeEvent, queued_wake.id))
        execute_wake_event(db, db.get(TeamWakeEvent, other_wake.id))

        assert db.get(TeamWakeEvent, queued_wake.id).status == "pending"
        assert db.get(TeamWakeEvent, other_wake.id).status == "done"
        assert executed == [other_wake.id]

        # 首个任务结束后，队列中的同成员任务应被重新派发。
        apply_task_transition(
            db,
            first,
            "review",
            actor_type="agent",
            actor_id="agent_worker",
            event_type="test_review",
        )
        db.commit()
        started = _stub_start_wakeup(monkeypatch)
        wakeup._drain_member_queue(db, team, "agent_worker")
        assert started == [queued_wake.id]


def test_export_team_log_contains_raw_model_and_tool_records() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        task = _make_task(db, team, status="done")
        session = ChatSession(
            id="session_team_export",
            tenant_id=team.tenant_id,
            user_id="user_admin",
            agent_id="agent_worker",
            team_id=team.id,
            title="团队执行会话",
        )
        task.session_id = session.id
        db.add(session)
        db.add(task)
        db.add(
            Message(
                tenant_id=team.tenant_id,
                session_id=session.id,
                role="assistant",
                content="任务已完成",
            )
        )
        db.add(
            AgentEvent(
                tenant_id=team.tenant_id,
                session_id=session.id,
                event_type="model_exchange_completed",
                payload_json={
                    "model_input": {"messages": [{"role": "user", "content": "完整输入"}]},
                    "model_output": {"content": "完整输出"},
                    "reasoning_content": "内部推理记录",
                },
            )
        )
        db.add(
            HarnessInvocationRecord(
                tenant_id=team.tenant_id,
                session_id=session.id,
                task_id=task.id,
                run_id="run_export",
                call_id="call_export",
                tool_name="knowledge_search",
                request_digest="digest_export",
                status="completed",
                arguments_json={"query": "报销制度"},
                result_json={"items": [{"content": "制度原文"}]},
                finished_at=utc_now(),
            )
        )
        db.commit()

        response = teams_api.export_team_conversation_log(
            team.id,
            team.tenant_id,
            db,
            _admin_user(),
        )
        payload = json.loads(response.body)

        assert payload["schema_version"] == teams_api.TEAM_LOG_EXPORT_SCHEMA
        assert payload["summary"]["session_count"] == 1
        assert payload["sessions"][0]["events"][0]["payload"]["reasoning_content"] == "内部推理记录"
        invocation = payload["sessions"][0]["tool_invocations"][0]
        assert invocation["arguments"] == {"query": "报销制度"}
        assert invocation["result"] == {"items": [{"content": "制度原文"}]}
        assert response.headers["content-disposition"].startswith(
            'attachment; filename="staffdeck-team-log-'
        )


# ---------- 任务列表 ----------


def test_list_tasks_filter_by_status() -> None:
    with _test_session() as db:
        team = _seed_team(db)
        _make_task(db, team)
        _make_task(db, team, status="review")
        admin = _admin_user()

        all_tasks = teams_api.list_team_tasks(team.id, "tenant_demo", None, db, admin)
        assert len(all_tasks) == 2
        review_tasks = teams_api.list_team_tasks(team.id, "tenant_demo", "review", db, admin)
        assert len(review_tasks) == 1
        assert review_tasks[0].status == "review"

        with pytest.raises(HTTPException) as exc_info:
            teams_api.list_team_tasks(team.id, "tenant_demo", "nonsense", db, admin)
        assert exc_info.value.status_code == 400
