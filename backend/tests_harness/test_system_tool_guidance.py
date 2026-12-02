import re

import pytest

from app.core.task_request_compiler import TaskRequirement
from app.llm.stage_protocol import stage_payload
from staffdeck_harness.bridge.task_agent import _step_prompt
from staffdeck_harness.bridge.tool_guide import system_tool_guide
from staffdeck_harness.capabilities.host import PROXY_TOOLS
from staffdeck_harness.composition.compiler import CompositionCompiler
from staffdeck_harness.interactions.pipeline_host import PipelineState
from staffdeck_harness.runtime.model_phases import stage_prompt_text
from tests_harness.test_capability_host_hardening import db as db, _ctx, _host, _staff


def test_initial_prompt_teaches_actual_system_tools_before_user_input():
    names = set(PROXY_TOOLS)
    guide = system_tool_guide("conversation", names)
    for name in names:
        assert f"mcp__staffdeck__{name}" in guide
    assert "mcp__staffdeck__capability_search" not in guide
    assert "capabilities" not in guide.split("## 可调用接口")[1].split("## 报错后的处理")[0]
    assert '"tool_id"' in guide and '"resource_id"' in guide
    assert "不会扩大授权" in guide and "不重新提交" in guide
    prompt = _step_prompt(TaskRequirement(task_frame_id="t", kind="conversation", goal="test",
        current_user_message="USER-MARKER"), PipelineState(CompositionCompiler(hooks=()).compile(_staff())), [], "", system_tools=names)
    assert prompt.index("# 平台系统工具") < prompt.index("USER-MARKER")
    assert "mcp__staffdeck__submit_step_result" not in guide


def test_guide_does_not_advertise_unavailable_tool_proxies_and_sop_control_is_explicit():
    guide = system_tool_guide("sop", {"capability_describe", "capability_invoke", "submit_step_result"})
    advertised = set(re.findall(r"^- mcp__staffdeck__(\w+)：", guide, re.M))
    assert advertised == {"capability_describe", "capability_invoke"}
    assert "mcp__staffdeck__submit_step_result" in guide


def test_stage_prompt_keeps_summary_and_prior_turn_but_projects_current_input_once():
    current_text = "确认任务的当前指令"
    context = {"messages": [
        {"role": "user", "content": "历史的信息可以被总结为：用户要求先确认负责人。"},
        {"role": "user", "content": current_text},
        {"role": "assistant", "content": "已确认项目一的负责人。"},
        {"role": "user", "content": current_text},
    ]}
    prompt = stage_prompt_text(stage_payload(
        phase="TurnPlanner", user_message=current_text, conversation_context=context,
        memory_context=None, instructions="识别当前任务", stage_data={}, output_contract="JSON",
    ))
    assert "用户要求先确认负责人" in prompt
    assert f"[用户] {current_text}" in prompt
    assert "已确认项目一的负责人" in prompt
    assert prompt.count(current_text) == 2
    assert len(context["messages"]) == 4


@pytest.mark.parametrize("same_message", [False, True])
def test_execution_prompt_keeps_distinct_original_input(same_message):
    current_text = "收到，按方案执行"
    source = current_text if same_message else "请整理项目的负责人"
    requirement = TaskRequirement(
        task_frame_id="frame", kind="conversation", goal="整理任务",
        source_user_message=source, current_user_message=current_text,
    )
    state = PipelineState(CompositionCompiler(hooks=()).compile(_staff()))
    prompt = _step_prompt(requirement, state, [], "")
    assert prompt.count(current_text) == 1
    if not same_message:
        assert f"# 用户原话\n{source}" in prompt


@pytest.mark.parametrize("name,args,code,action", [
    ("not_a_proxy", {}, "TOOL_NOT_AVAILABLE", "check_system_tool_guide"),
    ("capability_invoke", {"operation": "not.registered/v1", "resource_id": "x", "arguments": {}}, "UNSUPPORTED_CAPABILITY", "capability_describe"),
    ("tool_invoke", {"tool_id": "x", "arguments": "PRIVATE-MARKER"}, "INVALID_ARGUMENTS", "correct_arguments"),
    ("capability_describe", {"kind": "PRIVATE-MARKER"}, "INVALID_ARGUMENTS", "correct_arguments"),
])
def test_proxy_errors_are_actionable_and_do_not_echo_invalid_values(db, name, args, code, action):
    host = _host(db, CompositionCompiler(hooks=()).compile(_staff()))
    result, receipt = host.invoke_proxy(name, args, _ctx())
    assert result.error["code"] == code
    assert result.error["next_action"] == action
    assert result.error["executed"] is False and receipt is None
    assert "PRIVATE-MARKER" not in str(result.error)


def test_unbound_resource_is_different_from_invalid_proxy_arguments(db):
    host = _host(db, CompositionCompiler(hooks=()).compile(_staff()))
    result, receipt = host.invoke_proxy("tool_invoke", {"tool_id": "not-bound", "arguments": {}}, _ctx())
    assert result.error["code"] == "ACTIVATION_FENCED"
    assert result.error["details"]["reason"] == "RESOURCE_NOT_BOUND"
    assert result.error["next_action"] == "check_binding" and receipt is None
