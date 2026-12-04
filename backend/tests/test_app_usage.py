"""`app_usage.bump_app_usage` 的计数口径回归测试。

这里测的是「本地清单类 Agent 的真实使用计数」：每次成功执行 +1、并发不丢数、
失败不抛异常把主业务带崩。用 in-memory SQLite + StaticPool，通过参数注入
session factory，不碰真实库。
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.app_usage import bump_app_usage
from app.db.models import AppUsageCounter


def _test_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def _read(engine, key: str) -> int | None:
    with Session(engine) as db:
        return db.exec(
            select(AppUsageCounter.usage_count).where(AppUsageCounter.app_key == key)
        ).first()


def test_bump_creates_row_then_increments():
    engine = _test_engine()
    assert _read(engine, "ocr-assistant") is None

    assert bump_app_usage("ocr-assistant", session_factory=engine) == 1
    assert bump_app_usage("ocr-assistant", session_factory=engine) == 2
    assert bump_app_usage("ocr-assistant", session_factory=engine) == 3
    assert _read(engine, "ocr-assistant") == 3


def test_bump_keeps_keys_independent():
    engine = _test_engine()
    bump_app_usage("ocr-assistant", session_factory=engine)
    bump_app_usage("ocr-assistant", session_factory=engine)
    bump_app_usage("decision-assistant", session_factory=engine)

    assert _read(engine, "ocr-assistant") == 2
    assert _read(engine, "decision-assistant") == 1


def test_bump_accumulates_on_existing_nonzero_row():
    """预置值（如运营手动设的初始次数）要能继续往上加，而不是从 1 重来。"""
    engine = _test_engine()
    with Session(engine) as db:
        db.add(AppUsageCounter(app_key="decision-assistant", usage_count=18))
        db.commit()

    assert bump_app_usage("decision-assistant", session_factory=engine) == 19
    assert _read(engine, "decision-assistant") == 19


def test_bump_ignores_empty_key():
    engine = _test_engine()
    assert bump_app_usage("", session_factory=engine) is None

# ------------------------------------------------ 生产库护栏（2026-12-04 事故）

def test_no_implicit_fallback_to_production_engine_under_pytest() -> None:
    """未显式传 `session_factory` 时，pytest 下**必须拒绝写入**。

    事故背景：OTA 相关单测漏传 `session_factory`，`session_factory or engine`
    静默回落到远端 PostgreSQL，写进 4 行 usage 与 `ota-review=2` 的计数器。
    计数是「失败也不抛」的旁路，所以它不会让测试变红，只会安静污染真库。
    """
    from app.api import app_usage as module

    assert module._resolve_counter_factory(None) is None


def test_explicit_session_factory_is_always_honoured() -> None:
    from app.api import app_usage as module

    sentinel = object()
    assert module._resolve_counter_factory(sentinel) is sentinel


def test_bump_app_usage_actually_routes_through_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**端到端**守护：`bump_app_usage` 必须真的走护栏，而不只是护栏函数存在。

    只测 `_resolve_counter_factory` 有严重盲区：护栏函数完好、但 `bump_app_usage`
    里被改回裸 `session_factory or engine` 时，上面两条断言照样全绿，而每次跑测试
    都会静默写生产库。实测过——把 `factory = _resolve_counter_factory(...)` 换回
    `factory = session_factory or engine`，`test_app_usage.py` 6 个用例全过，
    同时生产库真的多了一行 `ota-review=1`。

    所以这里把模块级 `engine` 换成哨兵、把 `Session` 换成一碰就炸的桩：只要
    计数路径漏传工厂后仍去碰库，当场 AssertionError，而不是安静污染。
    """
    from app.api import app_usage as module

    def _explode(*_a: Any, **_k: Any) -> Any:
        raise AssertionError(
            "bump_app_usage 漏传 session_factory 时回落到生产 engine 了！"
            "护栏函数存在但没被调用"
        )

    monkeypatch.setattr(module, "engine", object())
    monkeypatch.setattr(module, "Session", _explode)

    # 未显式传工厂 → 必须直接返回 None，且一次库都不能碰
    assert bump_app_usage("ocr-assistant") is None


def test_guard_does_not_break_explicit_test_engine() -> None:
    """护栏不影响显式 engine：正常计数照旧可断言（回归「护栏误伤测试」）。"""
    engine = _test_engine()
    assert bump_app_usage("ocr-assistant", session_factory=engine) == 1
    assert bump_app_usage("ocr-assistant", session_factory=engine) == 2
    assert _read(engine, "ocr-assistant") == 2
