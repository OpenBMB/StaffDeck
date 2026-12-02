"""A saved tool result is available only through the active step's authorization."""

from __future__ import annotations

import pytest
from sqlmodel import select

from app.agents.branching import ensure_private_resource_binding
from app.db.models import AgentResourceBinding, Tool
from staffdeck_harness.composition.compiler import CompositionCompiler
from staffdeck_harness.contracts.invocation import ModuleInvocation
from tests_harness.test_capability_host_hardening import (
    _cap,
    _ctx,
    _host,
    _install_registry,
    _RecordingProvider,
    _staff,
    _tool,
    db as db,
)


def _invocation(invoke_id: str, step_id: str = "first") -> ModuleInvocation:
    return ModuleInvocation(
        invocation_id=invoke_id,
        module_id="tool",
        operation="tool.invoke/v1",
        arguments={"tool_id": "fixture-status", "order_id": "fixture-order"},
        context=_ctx(trace_id=invoke_id, step_id=step_id),
        binding_id="fixture-status",
        side_effecting=True,
    )


@pytest.fixture
def active_tool(db, monkeypatch):
    tool = _tool(db, "fixture-status")
    ensure_private_resource_binding(db, "t1", "a1", "tool", tool.id)
    db.commit()
    provider = _RecordingProvider()
    _install_registry(monkeypatch, provider)
    snapshot = CompositionCompiler(hooks=()).compile(_staff([_cap("tool", tool.id)]))
    host = _host(db, snapshot)
    return host, provider


def test_same_step_returns_original_receipt_after_authorization(active_tool):
    host, provider = active_tool
    result, original = host.invoke(_invocation("first"))
    replay, receipt = host.invoke(_invocation("retry"))

    assert result.success and replay.success
    assert receipt.replayed_from == original.ledger_id
    assert len(provider.calls) == 1


@pytest.mark.parametrize("boundary", ["closed", "cancelled", "expired", "reconfigured"])
def test_inactive_step_does_not_return_cached_data(active_tool, boundary):
    host, provider = active_tool
    result, _ = host.invoke(_invocation("first"))
    assert result.success
    if boundary == "closed":
        host.slot.closed = True
    elif boundary == "cancelled":
        host.fence.is_cancelled = lambda: True
    elif boundary == "expired":
        host.slot.deadline_monotonic = 0.0
    else:
        host.fence.expected_generation += 1

    replay, receipt = host.invoke(_invocation("retry"))

    assert (replay.success, replay.data, receipt) == (False, None, None)
    assert replay.error["code"] == "ACTIVATION_FENCED"
    assert len(provider.calls) == 1


def test_disabled_tool_cannot_replay_saved_result(db, active_tool):
    host, provider = active_tool
    result, _ = host.invoke(_invocation("first"))
    assert result.success
    tool = db.get(Tool, "fixture-status")
    tool.enabled = False
    db.add(tool)
    db.commit()

    replay, receipt = host.invoke(_invocation("retry"))

    assert (replay.success, replay.data, receipt) == (False, None, None)
    assert replay.error["code"] == "RESOURCE_UNAVAILABLE"
    assert len(provider.calls) == 1


def test_revoked_binding_cannot_replay_saved_result(db, active_tool):
    host, provider = active_tool
    result, _ = host.invoke(_invocation("first"))
    assert result.success
    binding = db.exec(select(AgentResourceBinding).where(
        AgentResourceBinding.tenant_id == "t1",
        AgentResourceBinding.agent_id == "a1",
        AgentResourceBinding.resource_id == "fixture-status",
    )).one()
    binding.status = "deleted"
    db.add(binding)
    db.commit()

    replay, receipt = host.invoke(_invocation("retry"))

    assert (replay.success, replay.data, receipt) == (False, None, None)
    assert replay.error["code"] == "PERMISSION_DENIED"
    assert len(provider.calls) == 1


def test_new_step_has_its_own_receipt(db, active_tool):
    host, provider = active_tool
    result, original = host.invoke(_invocation("first"))
    assert result.success
    host.slot.closed = True
    next_host = _host(db, host.slot.snapshot)
    result, receipt = next_host.invoke(_invocation("next", step_id="next"))

    assert result.success and receipt.replayed_from is None
    assert receipt.ledger_id != original.ledger_id
    assert len(provider.calls) == 2


def test_new_step_without_binding_cannot_read_previous_receipt(db, active_tool):
    host, provider = active_tool
    original, _ = host.invoke(_invocation("first"))
    assert original.success
    host.slot.closed = True
    next_snapshot = CompositionCompiler(hooks=()).compile(_staff())
    next_host = _host(db, next_snapshot)
    result, receipt = next_host.invoke(_invocation("next", step_id="next"))

    assert (result.success, result.data, receipt) == (False, None, None)
    assert result.error["code"] == "ACTIVATION_FENCED"
    assert len(provider.calls) == 1
