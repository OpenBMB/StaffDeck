"""「只绑一个技能就自动调用」快捷路径的守卫测试。

线上 session 的教训：员工只绑了 1 个通用技能，用户直接 describe 业务描述时
模型走了 16 步（3 次空的知识库搜索 + 11 次 exec_command）撞上动作上限，
回复只有一句「已达到本轮自动执行上限」。这里逐条锁住快捷路径的守卫，防止
后续放宽导致有 SOP / 知识库 / 场景的员工被误抢。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.core.base.request_compiler import (
    CapabilityCatalogEntry,
    CapabilityDescriptor,
    CapabilityManifest,
    TaskRequirement,
)
from app.core.engine import step_loop as harness_agent_module
from app.core.engine.step_defs import HarnessAction
from app.core.engine.step_loop import HarnessTaskAgent
from app.core.plan.slash import auto_skill_selection, single_general_skill_profile
from app.db.models import ChatSession, ModelConfig, Skill


class _FakeDB:
    """快捷路径只查一次场景绑定；空结果表示没有场景。"""

    def __init__(self, *, scene_rows: list[Any] | None = None) -> None:
        self.scene_rows = scene_rows or []

    def exec(self, _statement: Any) -> Any:
        return SimpleNamespace(all=lambda: list(self.scene_rows))


def _session(**updates: Any) -> ChatSession:
    values: dict[str, Any] = {
        "id": "session-1",
        "tenant_id": "tenant-demo",
        "user_id": "user-1",
        "agent_id": "agent-1",
    }
    values.update(updates)
    return ChatSession(**values)


def _skill_descriptor(slug: str = "risk-description-checker") -> CapabilityDescriptor:
    return CapabilityDescriptor(
        capability_id="genskill-1",
        name=f"general_skill.{slug}",
        kind="general_skill",
        metadata={"slug": slug},
    )


def _manifest(*descriptors: CapabilityDescriptor) -> CapabilityManifest:
    return CapabilityManifest(available=list(descriptors))


def _sop() -> Skill:
    return Skill(
        tenant_id="tenant-demo",
        skill_id="refund",
        name="退款流程",
        status="published",
        content_json={"start_node_id": "start", "nodes": []},
    )


def test_auto_skill_hits_when_only_one_skill_is_bound() -> None:
    traces: list[tuple[str, dict[str, Any]]] = []
    selection = auto_skill_selection(
        _FakeDB(),
        _session(),
        "储值金额人民币30,000元，赠送滑雪权益50次",
        _manifest(_skill_descriptor()),
        [],
        None,
        "normal",
        on_trace=lambda text, extra: traces.append((text, extra)),
    )

    assert selection is not None
    assert selection.kind == "skill"
    assert selection.target == "risk-description-checker"
    assert selection.prompt == "储值金额人民币30,000元，赠送滑雪权益50次"
    assert selection.raw == "/skill risk-description-checker"
    assert traces and traces[0][1]["auto_triggered"] is True


def test_auto_skill_skips_when_two_skills_are_bound() -> None:
    assert (
        auto_skill_selection(
            _FakeDB(),
            _session(),
            "帮我核查这段话",
            _manifest(
                _skill_descriptor("checker-a"),
                _skill_descriptor("checker-b"),
            ),
            [],
            None,
            "normal",
        )
        is None
    )


def test_auto_skill_skips_when_knowledge_or_tool_is_bound() -> None:
    """有知识库/工具时决策空间非空：不能靠快捷路径替用户选能力。"""

    knowledge = CapabilityDescriptor(
        capability_id="kb.search",
        name="knowledge_search",
        kind="knowledge",
    )
    tool = CapabilityDescriptor(
        capability_id="tool-1",
        name="tool.web_search",
        kind="tool",
    )
    for extra in (knowledge, tool):
        assert (
            auto_skill_selection(
                _FakeDB(),
                _session(),
                "帮我核查这段话",
                _manifest(_skill_descriptor(), extra),
                [],
                None,
                "normal",
            )
            is None
        )


def test_auto_skill_skips_when_sop_or_scene_is_bound() -> None:
    assert (
        auto_skill_selection(
            _FakeDB(),
            _session(),
            "帮我核查这段话",
            _manifest(_skill_descriptor()),
            [_sop()],
            None,
            "normal",
        )
        is None
    )
    assert (
        auto_skill_selection(
            _FakeDB(scene_rows=["scene-1"]),
            _session(),
            "帮我核查这段话",
            _manifest(_skill_descriptor()),
            [],
            None,
            "normal",
        )
        is None
    )


def test_auto_skill_skips_smalltalk_handoff_and_slash() -> None:
    for text in ("你好", "谢谢", "转人工", "/skill risk-description-checker 核查这段话"):
        assert (
            auto_skill_selection(
                _FakeDB(),
                _session(),
                text,
                _manifest(_skill_descriptor()),
                [],
                None,
                "normal",
            )
            is None
        ), text


def test_auto_skill_skips_active_sop_and_pending_context() -> None:
    cases = [
        _session(active_skill_id="refund"),
        _session(active_step_id="confirm"),
        _session(pending_tasks_json=[{"task_id": "t1"}]),
        _session(awaiting_input_json={"question": "哪天？"}),
    ]
    for session in cases:
        assert (
            auto_skill_selection(
                _FakeDB(),
                session,
                "帮我核查这段话",
                _manifest(_skill_descriptor()),
                [],
                None,
                "normal",
            )
            is None
        )


def test_auto_skill_allows_handoff_frame_like_faq_shortcut() -> None:
    """转人工挂起帧不挡：与 FAQ 短路一致，用户继续提问仍该走技能。"""

    frames = [{"kind": "conversation", "status": "handoff"}]
    assert (
        auto_skill_selection(
            _FakeDB(),
            _session(),
            "帮我核查这段话",
            _manifest(_skill_descriptor()),
            [],
            frames,
            "normal",
        )
        is not None
    )


def _model_config() -> ModelConfig:
    return ModelConfig(
        id="model-test",
        tenant_id="tenant-demo",
        name="测试模型",
        api_key_encrypted="test",
        model="test-model",
    )


def test_forced_action_runs_before_first_llm_decision(monkeypatch: Any) -> None:
    """预填的技能加载动作必须是第一个工具调用，且不消耗决策轮。"""

    decisions: list[Any] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig) -> None:
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, Any]
        ) -> dict[str, Any]:
            decisions.append(1)
            return {
                "action": "finish",
                "status": "completed",
                "task_summary": "已核查",
                "reply_fragment": "完成",
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[tuple[str, dict[str, Any]]] = []

    def _invoke(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        invoked.append((name, arguments))
        return {"success": True}

    result = HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-auto-skill",
            kind="conversation",
            goal="核查储值描述",
            source_user_message="储值金额30,000元，赠送滑雪权益50次",
            capability_manifest=_manifest(_skill_descriptor()),
        ),
        _model_config(),
        _invoke,
        max_actions=4,
        forced_actions=[
            HarnessAction(
                action="tool",
                tool_name="general_skill.risk-description-checker",
                arguments={
                    "query": "储值金额30,000元，赠送滑雪权益50次",
                    "operation": "read",
                },
            )
        ],
    )

    assert invoked[0][0] == "general_skill.risk-description-checker"
    assert invoked[0][1]["operation"] == "read"
    assert len(decisions) == 1  # 首个动作零 LLM，只有 finish 走了一次决策
    assert result.status == "completed"


def test_forced_action_not_replayed_on_resumed_frame(monkeypatch: Any) -> None:
    """同帧续轮 checkpoint 已有 transcript，不能再把技能读一遍。"""

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig) -> None:
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, Any]
        ) -> dict[str, Any]:
            return {
                "action": "finish",
                "status": "completed",
                "task_summary": "续轮完成",
                "reply_fragment": "完成",
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)
    invoked: list[str] = []
    HarnessTaskAgent().run(
        TaskRequirement(
            task_frame_id="task-auto-skill",
            kind="conversation",
            goal="核查储值描述",
            capability_manifest=_manifest(_skill_descriptor()),
        ),
        _model_config(),
        lambda name, _arguments: invoked.append(name) or {"success": True},
        max_actions=4,
        checkpoint={
            "task_frame_id": "task-auto-skill",
            "transcript": [{"role": "assistant", "content": "上一轮已加载技能"}],
        },
        forced_actions=[
            HarnessAction(
                action="tool",
                tool_name="general_skill.risk-description-checker",
                arguments={"query": "x", "operation": "read"},
            )
        ],
    )

    assert "general_skill.risk-description-checker" not in invoked


def test_authorized_manifest_rebuilt_once_per_run(monkeypatch: Any) -> None:
    """预热判断：一次 run 里授权清单只重建一次，而不是每个工具调用都重建。"""

    from app.core.engine import invoke as invoke_module

    builds: list[Any] = []

    class FakeBuilder:
        def __init__(self, _db: Any) -> None:
            pass

        def build(self, *_args: Any, **_kwargs: Any) -> CapabilityManifest:
            builds.append(1)
            return _manifest(_skill_descriptor())

    monkeypatch.setattr(invoke_module, "CapabilityManifestBuilder", FakeBuilder)

    invoker = invoke_module.HarnessCapabilityInvoker.__new__(
        invoke_module.HarnessCapabilityInvoker
    )
    invoker.db = None
    invoker.tenant_id = "tenant-demo"
    invoker.agent_id = "agent-1"
    invoker.active_skill = None
    invoker.active_step_id = None
    invoker.web_search_enabled = False
    invoker._authorized_manifest_cache = None
    descriptor = _skill_descriptor()

    for _ in range(4):
        assert invoker._currently_authorized_descriptor(descriptor) is not None

    assert len(builds) == 1


def test_empty_capability_search_tells_model_to_stop_searching() -> None:
    """零结果必须明说「未配置」，否则模型会连续换词搜索空能力。"""

    from app.core.engine.invoke import HarnessCapabilityInvoker

    invoker = HarnessCapabilityInvoker.__new__(HarnessCapabilityInvoker)
    invoker.manifest = CapabilityManifest(snapshot_revision="rev-1")
    invoker._descriptors = {}
    invoker._emit_trace = lambda *_args, **_kwargs: None

    payload = invoker._search_capabilities(
        {"query": "knowledge_search 知识检索 法规库", "kinds": ["knowledge"]}
    )

    assert payload["success"] is True
    assert payload["data"]["match_count"] == 0
    assert "未配置此类能力" in payload["data"]["notice"]
    assert "请勿换词反复搜索" in payload["data"]["notice"]


# ---------------------------------------------------------------------------
# 三个提速点：无效工具名回错 / 裁剪 discovery / 能力缺口提示
# ---------------------------------------------------------------------------


def _descriptor(name: str, kind: str, **metadata: Any) -> CapabilityDescriptor:
    return CapabilityDescriptor(
        capability_id=f"cap-{name}",
        name=name,
        kind=kind,
        metadata=metadata,
    )


def test_single_general_skill_profile_ignores_sop_specific_and_other_business() -> None:
    """画像判定：恰好一个随身技能、且无工具/知识库才成立。"""
    from app.core.plan.slash import single_general_skill_profile

    skill = _skill_descriptor()
    assert single_general_skill_profile(_manifest(skill)) is skill

    # 多了知识库 → 画像不成立（不能裁 discovery，员工确实有检索能力）
    kb = _descriptor("knowledge.kb-1", "knowledge")
    assert single_general_skill_profile(_manifest(skill, kb)) is None

    # 两个通用技能 → 画像不成立
    second = _skill_descriptor("another-skill")
    assert single_general_skill_profile(_manifest(skill, second)) is None

    # sop_specific 不算随身技能
    scoped = _descriptor("general_skill.sop-only", "general_skill")
    scoped.capability_scope = "sop_specific"
    assert single_general_skill_profile(_manifest(scoped)) is None


def test_drop_discovery_capabilities_removes_both_available_and_catalog() -> None:
    """裁剪同时作用于 available 与 catalog，且不动技能本身。"""
    from app.core.plan.slash import drop_discovery_capabilities

    skill = _skill_descriptor()
    search = _descriptor("capability_search", "internal")
    describe = _descriptor("capability_describe", "internal")

    def _catalog_entry(name: str) -> CapabilityCatalogEntry:
        return CapabilityCatalogEntry(
            capability_id=f"cap-{name}",
            name=name,
            kind="internal",
            description="",
        )

    manifest = CapabilityManifest(
        available=[skill, search, describe],
        catalog=[
            _catalog_entry("capability_search"),
            _catalog_entry("capability_describe"),
        ],
        catalog_total=2,
    )
    assert drop_discovery_capabilities(manifest) is True
    assert [item.name for item in manifest.available] == [skill.name]
    assert manifest.catalog == []
    assert manifest.catalog_total == 0
    assert drop_discovery_capabilities(manifest) is False  # 幂等


def test_run_skill_script_stays_callable_after_discovery_trim() -> None:
    """裁掉 capability_describe 后 run_skill_script 必须仍可直接调用。

    线上回归：单技能画像裁掉发现工具，但 run_skill_script 原本只在 catalog
    里、要靠 describe 激活；技能正文的脚本示例又让模型直接调它，结果必然是
    TOOL_NOT_AVAILABLE。它和 exec_command 同属脚本执行内核，必须首轮展开。
    """
    from app.core.capability.discovery import project_capability_manifest
    from app.core.plan.slash import drop_discovery_capabilities

    projected = project_capability_manifest(
        _manifest(
            _skill_descriptor(),
            _descriptor("run_skill_script", "file"),
            _descriptor("capability_search", "internal"),
            _descriptor("capability_describe", "internal"),
        )
    )
    assert "run_skill_script" in {item.name for item in projected.available}

    drop_discovery_capabilities(projected)
    names = {item.name for item in projected.available}
    assert "run_skill_script" in names
    assert "capability_describe" not in names


def test_retrieval_capability_gap_detects_directive_without_capability() -> None:
    """技能要求联网检索但本轮没开开关 → 提示里必须给出「怎么开」。"""
    from app.core.plan.slash import retrieval_capability_gap

    markdown = "步骤4：必须用联网检索实际查证，严禁凭记忆写出条款号。"
    notice = retrieval_capability_gap(markdown, _manifest(_skill_descriptor()))
    assert notice is not None
    assert "请勿调用" in notice
    assert "需人工复核" in notice
    # 关键：能力是存在的，只是本轮没开。提示必须指向「打开开关」这条出路，
    # 而不是笼统说「未配置联网能力」——后者会让用户以为员工没这个能力。
    assert "未开启" in notice
    assert "互联网检索" in notice
    assert "开关" in notice
    assert "未配置" not in notice


def test_retrieval_capability_gap_reports_deployment_disabled(
    monkeypatch: Any,
) -> None:
    """部署总闸关闭时不能提示「去点开关」——那个开关怎么点都不会生效。"""
    from app.config import get_settings
    from app.core.plan.slash import retrieval_capability_gap

    settings = get_settings()
    monkeypatch.setattr(settings, "web_search_default_enabled", False)
    notice = retrieval_capability_gap(
        "必须用联网检索实际查证法规。", _manifest(_skill_descriptor())
    )
    assert notice is not None
    assert "部署已禁用" in notice
    assert "开关" not in notice


def test_retrieval_capability_gap_silent_when_capability_or_web_search_present() -> None:
    """有知识库或开了联网 → 不提示（避免误导模型不去用真能力）。"""
    from app.core.plan.slash import retrieval_capability_gap

    markdown = "必须用联网检索实际查证法规。"
    kb = _descriptor("knowledge.kb-1", "knowledge")
    assert retrieval_capability_gap(markdown, _manifest(_skill_descriptor(), kb)) is None
    assert retrieval_capability_gap(
        markdown, _manifest(_skill_descriptor()), web_search_enabled=True
    ) is None
    assert retrieval_capability_gap("请整理文档", _manifest(_skill_descriptor())) is None


def test_unknown_tool_returns_error_with_available_list_and_trace(monkeypatch: Any) -> None:
    """模型瞎编 knowledge_search 时：显式回错、带可用清单、发 UI 事件。"""
    from app.db.models import ModelConfig

    decisions: list[Any] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig) -> None:
            pass

        def generate_json(
            self, _system_prompt: str, _payload: dict[str, Any]
        ) -> dict[str, Any]:
            decisions.append(1)
            if len(decisions) == 1:
                return {
                    "action": "tool",
                    "tool_name": "knowledge_search",
                    "arguments": {"query": "法规"},
                }
            return {
                "action": "finish",
                "status": "completed",
                "task_summary": "done",
                "reply_fragment": "已用技能内置参考完成",
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    traces: list[tuple[str, dict[str, Any]]] = []
    requirement = TaskRequirement(
        task_frame_id="task-1",
        kind="conversation",
        goal="核查风险描述",
        capability_manifest=_manifest(_skill_descriptor()),
    )
    invoked: list[str] = []
    result = HarnessTaskAgent().run(
        requirement,
        ModelConfig(id="m", tenant_id="t", name="n", api_key_encrypted="k", model="m"),
        lambda name, _args: invoked.append(name) or {"success": True},
        max_actions=4,
        trace_sink=lambda name, payload: traces.append((name, payload)),
    )

    assert invoked == []  # 不存在的工具没有真的执行
    assert result.status == "completed"
    assert len(decisions) == 2  # 一次回错 + 一次纠正

    completed = [p for n, p in traces if n == "harness_tool_completed"]
    assert len(completed) == 1
    error = completed[0]["error"]
    assert error["code"] == "TOOL_NOT_AVAILABLE"
    assert "general_skill.risk-description-checker" in error["message"]
    assert "knowledge_search" in error["message"]
    assert error["retryable"] is False
    assert any(
        "capability_describe" in item for item in requirement.requirements
    )  # 纠正提示每轮可见，防止下一次又去找发现工具


def test_projected_manifest_hides_general_skill_from_profile() -> None:
    """回归：通用技能经渐进披露后只进 catalog，画像判定必须用完整 manifest。"""
    from app.core.capability.discovery import model_descriptor, project_capability_manifest

    skill = _skill_descriptor()
    full = _manifest(skill)
    projected = project_capability_manifest(full)
    assert single_general_skill_profile(full) is skill
    # 投影后技能不在 available，直接拿投影判定会漏（这正是生产踩过的坑）
    assert single_general_skill_profile(projected) is None
    assert model_descriptor(skill).name in {item.name for item in projected.catalog}


def test_command_denied_appends_correction_guidance_to_requirement(monkeypatch: Any) -> None:
    """安全拒绝后把纠正方向写进 requirements，避免下一轮继续错。"""
    from app.db.models import ModelConfig

    decisions: list[Any] = []

    class FakeLLMClient:
        def __init__(self, _model_config: ModelConfig) -> None:
            pass

        def generate_json(self, _system_prompt: str, _payload: dict[str, Any]) -> dict[str, Any]:
            decisions.append(1)
            if len(decisions) == 1:
                return {
                    "action": "tool",
                    "tool_name": "exec_command",
                    "arguments": {"command": "cat > a.json <<'EOF'\n{}\nEOF"},
                }
            return {
                "action": "finish",
                "status": "completed",
                "task_summary": "改用 write_file 完成",
                "reply_fragment": "完成",
            }

    monkeypatch.setattr(harness_agent_module, "LLMClient", FakeLLMClient)

    requirement = TaskRequirement(
        task_frame_id="task-denied",
        kind="conversation",
        goal="写报告",
        capability_manifest=_manifest(
            _descriptor("exec_command", "internal"),
        ),
    )

    def _invoke(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        assert name == "exec_command"
        return {
            "success": False,
            "error": {
                "code": "COMMAND_DENIED",
                "message": "Unsafe shell redirection is not allowed.",
                "retryable": False,
            },
        }

    result = HarnessTaskAgent().run(
        requirement,
        ModelConfig(id="m", tenant_id="t", name="n", api_key_encrypted="k", model="m"),
        _invoke,
        max_actions=3,
    )

    assert result.status == "completed"
    assert any("heredoc" in item for item in requirement.requirements)
    assert any("run_skill_script" in item for item in requirement.requirements)


def test_command_denied_hint_points_to_typed_tools() -> None:
    from app.core.engine.invoke_support import _command_denied_hint

    hint = _command_denied_hint()
    assert "write_file" in hint
    assert "run_skill_script" in hint
    assert "heredoc" in hint


def test_skill_preview_inlines_small_reference_files_before_large_ones() -> None:
    """小参考文件完整内联，避免模型再逐条 read_file 浪费动作数。"""
    from app.core.engine.invoke_support import _skill_package_preview
    from app.db.models import GeneralSkill

    skill = GeneralSkill(
        id="genskill-preview",
        tenant_id="tenant-demo",
        slug="demo",
        name="Demo",
        skill_markdown="S" * 3176,
        skill_files_json=[
            {"path": "SKILL.md", "content": "S" * 3176, "mime_type": "text/markdown"},
            {"path": "references/large.md", "content": "L" * 4900, "mime_type": "text/markdown"},
            {"path": "references/schema.md", "content": "S" * 3000, "mime_type": "text/markdown"},
            {"path": "references/example.md", "content": "E" * 3200, "mime_type": "text/markdown"},
        ],
    )

    preview = _skill_package_preview(skill)
    by_path = {item["path"]: item for item in preview["files"]}

    assert list(by_path)[:3] == [
        "SKILL.md",
        "references/schema.md",
        "references/example.md",
    ]
    assert by_path["references/schema.md"]["truncated"] is False
    assert by_path["references/example.md"]["truncated"] is False
    assert by_path["references/large.md"]["truncated"] is True
