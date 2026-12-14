from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import Session
from test_harness_recovery import _add_active_execution, _engine

from app.core.harness_agent import HarnessExecutionFenced
from app.core.harness_recovery import recover_orphan_harness_runs
from app.core.harness_session_lease import HarnessSessionLeaseStore, HarnessSessionLeaseToken
from app.core.harness_turn_store import HarnessTurnConflict, HarnessTurnStore
from app.core.task_frame_store import TaskFrameStore
from app.core.turn_coordinator import TurnCoordinator, _ExecutionLeaseHeartbeat
from app.db.models import (
    ChatSession,
    HarnessRunRecord,
    HarnessSessionLeaseRecord,
    HarnessTaskFrameRecord,
    HarnessTurnRecord,
    utc_now,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_heartbeat_renews_only_once_per_interval() -> None:
    clock = _Clock()
    renewals: list[float] = []
    heartbeat = _ExecutionLeaseHeartbeat(
        lambda: renewals.append(clock.now),
        lambda: False,
        interval_seconds=60,
        clock=clock,
    )

    for clock.now in (0.25, 30.0, 59.9):
        assert heartbeat() is False
    assert renewals == []

    clock.now = 60.0
    assert heartbeat() is False
    clock.now = 90.0
    assert heartbeat() is False
    clock.now = 120.0
    assert heartbeat() is False
    assert renewals == [60.0, 120.0]
    heartbeat.raise_if_fenced()


def test_heartbeat_stops_execution_once_fenced() -> None:
    clock = _Clock()
    calls = {"renew": 0, "cancel": 0}

    def renew() -> None:
        calls["renew"] += 1
        raise HarnessExecutionFenced("lease taken over")

    def is_cancelled() -> bool:
        calls["cancel"] += 1
        return False

    heartbeat = _ExecutionLeaseHeartbeat(renew, is_cancelled, interval_seconds=60, clock=clock)
    clock.now = 61.0
    assert heartbeat() is True
    clock.now = 500.0
    assert heartbeat() is True
    assert calls == {"renew": 1, "cancel": 0}
    with pytest.raises(HarnessExecutionFenced, match="lease taken over"):
        heartbeat.raise_if_fenced()


def test_heartbeat_retries_after_transient_renew_error() -> None:
    clock = _Clock()
    attempts: list[float] = []

    def renew() -> None:
        attempts.append(clock.now)
        if len(attempts) == 1:
            raise RuntimeError("database is locked")

    heartbeat = _ExecutionLeaseHeartbeat(renew, lambda: False, interval_seconds=60, clock=clock)
    clock.now = 60.0
    assert heartbeat() is False
    clock.now = 120.0
    assert heartbeat() is False
    assert attempts == [60.0, 120.0]
    heartbeat.raise_if_fenced()


def _coordinator(db: Session) -> TurnCoordinator:
    coordinator = TurnCoordinator.__new__(TurnCoordinator)
    coordinator.db = db
    coordinator.store = TaskFrameStore(db)
    coordinator.turn_store = HarnessTurnStore(db)
    coordinator.session_leases = HarnessSessionLeaseStore(db)
    coordinator.session_lease = HarnessSessionLeaseToken(
        record_id="hslease-orphan",
        tenant_id="tenant-demo",
        session_id="session-orphan",
        lease_owner="session-worker",
    )
    coordinator.turn_record = db.get(HarnessTurnRecord, "hturn-orphan")
    coordinator.session = db.get(ChatSession, "session-orphan")
    coordinator.current_source_turn_id = "msg-user"
    coordinator.active_run_id = "hrun-orphan"
    coordinator.active_frame_id = "htask-orphan"
    coordinator.active_frame_lease_owner = "frame-worker"
    coordinator.active_frame_attempt_no = 3
    return coordinator


def test_renew_execution_leases_extends_session_turn_frame_and_run() -> None:
    engine = _engine()
    with Session(engine) as db:
        _add_active_execution(db, lease_expires_at=utc_now() + timedelta(minutes=1))
        rows = {
            "session": db.get(HarnessSessionLeaseRecord, "hslease-orphan"),
            "turn": db.get(HarnessTurnRecord, "hturn-orphan"),
            "frame": db.get(HarnessTaskFrameRecord, "htask-orphan"),
            "run": db.get(HarnessRunRecord, "hrun-orphan"),
        }
        before = {name: row.lease_expires_at for name, row in rows.items()}
        coordinator = _coordinator(db)

        coordinator._renew_execution_leases(rows["frame"])

        for name, row in rows.items():
            db.refresh(row)
            assert row.lease_expires_at - before[name] > timedelta(minutes=10), name


def test_renew_after_recovery_is_fenced_and_does_not_revive_attempt() -> None:
    engine = _engine()
    now = utc_now()
    with Session(engine) as db:
        _add_active_execution(db, lease_expires_at=now - timedelta(seconds=1))
        recover_orphan_harness_runs(db, now=now)
        coordinator = _coordinator(db)
        frame = db.get(HarnessTaskFrameRecord, "htask-orphan")

        with pytest.raises(HarnessExecutionFenced):
            coordinator._renew_execution_leases(frame)

        assert db.get(HarnessRunRecord, "hrun-orphan").status == "abandoned"
        assert db.get(HarnessTaskFrameRecord, "htask-orphan").status == "queued"


def test_mark_interrupted_tolerates_expired_leases_and_recovered_turn() -> None:
    engine = _engine()
    with Session(engine) as db:
        _add_active_execution(db, lease_expires_at=utc_now() - timedelta(seconds=1))
        coordinator = _coordinator(db)

        class _RecoveredTurnStore:
            def finish_with_error(self, *_args, **_kwargs) -> None:
                raise HarnessTurnConflict("receipt already terminalized")

        coordinator.turn_store = _RecoveredTurnStore()

        coordinator.mark_interrupted("EXECUTION_FAILED", "lease lost")

        assert coordinator.active_frame_id is None
        # The stale worker could not finish the expired attempt; recovery owns it.
        assert db.get(HarnessRunRecord, "hrun-orphan").status == "running"
        assert db.get(HarnessTaskFrameRecord, "htask-orphan").status == "running"
        result = recover_orphan_harness_runs(db, now=utc_now())
        assert result.run_count == 1 and result.frame_count == 1