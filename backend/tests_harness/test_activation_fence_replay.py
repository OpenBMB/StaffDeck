"""activation 关闭后：已完成的同一条调用复用 ledger 结果，未执行过的仍然 fence。

对应实测故障（session_627fb87ef52e4104）：引擎在上一步 submit_step_result 关闭 activation
之后重投递已成功的 tool_invoke，宿主直接回 ACTIVATION_FENCED(retryable=False, next_action=
replan)，模型判定"能力调用连续受阻"，整条 SOP 停在 gwas 之后。
"""
from __future__ import annotations

from staffdeck_harness.contracts.invocation import ModuleInvocation
from tests_harness.test_capability_host_hardening import (
    _cap, _ctx, _host, _install_registry, _RecordingProvider, _staff, _tool, db,  # noqa: F401
)
from staffdeck_harness.composition.compiler import CompositionCompiler
from app.agents.branching import ensure_private_resource_binding


def _inv(tool_id: str, order_id: str, trace_id: str) -> ModuleInvocation:
    return ModuleInvocation(
        invocation_id=trace_id, module_id="tool", operation="tool.invoke/v1",
        arguments={"tool_id": tool_id, "order_id": order_id},
        context=_ctx(trace_id=trace_id), binding_id=tool_id, side_effecting=True)


def _setup(db, monkeypatch, tool_id: str):
    tool = _tool(db, tool_id)
    ensure_private_resource_binding(db, "t1", "a1", "tool", tool.id)
    db.commit()
    provider = _RecordingProvider()
    _install_registry(monkeypatch, provider)
    snap = CompositionCompiler(hooks=()).compile(_staff([_cap("tool", tool.id)]))
    return _host(db, snap), provider


def test_completed_call_is_replayed_after_the_activation_closes(db, monkeypatch):
    host, provider = _setup(db, monkeypatch, "tool_replay")
    first, receipt = host.invoke(_inv("tool_replay", "A1", "hcall_1"))
    assert first.success and len(provider.calls) == 1

    host.slot.closed = True                      # submit_step_result 之后
    second, replay_receipt = host.invoke(_inv("tool_replay", "A1", "hcall_2"))

    assert second.success, second.error
    assert second.data.get("idempotent_replay") is True
    assert second.data.get("replayed_from_invocation_id") == receipt.ledger_id
    assert replay_receipt is not None and replay_receipt.replayed_from == receipt.ledger_id
    assert len(provider.calls) == 1, "复用不得重新执行业务调用"


def test_unexecuted_call_still_fences_after_close(db, monkeypatch):
    host, provider = _setup(db, monkeypatch, "tool_fence")
    host.invoke(_inv("tool_fence", "A1", "hcall_1"))
    host.slot.closed = True
    later, receipt = host.invoke(_inv("tool_fence", "A2", "hcall_2"))   # 没执行过的新参数
    assert later.success is False and later.error["code"] == "ACTIVATION_FENCED"
    assert receipt is None and len(provider.calls) == 1


def test_proxy_tool_invoke_recovers_after_close(db, monkeypatch):
    host, _provider = _setup(db, monkeypatch, "tool_proxy")
    ok, _ = host.invoke_proxy("tool_invoke",
                              {"tool_id": "tool_proxy", "arguments": {"order_id": "B1"}},
                              _ctx(trace_id="hcall_p1"))
    assert ok.success
    host.slot.closed = True
    again, _ = host.invoke_proxy("tool_invoke",
                                 {"tool_id": "tool_proxy", "arguments": {"order_id": "B1"}},
                                 _ctx(trace_id="hcall_p2"))
    assert again.success, again.error
    assert again.data.get("idempotent_replay") is True


def test_describe_and_unknown_proxy_keep_the_hard_fence(db, monkeypatch):
    host, _provider = _setup(db, monkeypatch, "tool_desc")
    host.slot.closed = True
    desc, _ = host.invoke_proxy("capability_describe", {"kind": "tool"}, _ctx(trace_id="hcall_d"))
    assert desc.success is False and desc.error["code"] == "ACTIVATION_FENCED"
    unknown, _ = host.invoke_proxy("no_such_proxy", {}, _ctx(trace_id="hcall_u"))
    assert unknown.success is False and unknown.error["code"] == "ACTIVATION_FENCED"
