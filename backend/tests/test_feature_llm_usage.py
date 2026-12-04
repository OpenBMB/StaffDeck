"""T5：`feature_llm_usage` 表与 `bump_feature_usage` 记账口径。

守的验收点（对应 `docs/ota-review/ARCH.md` T5）：

1. **两路并发写同一 `(tenant, feature, model_id, date)` 不丢数**；
2. **主业务回滚不影响计数**（独立 Session + 自行 commit）；
3. **写库失败只记 WARNING 不抛**；
4. 能按 `feature_key` 单维聚合，也能按 `model_id` / `model` 单维聚合；
5. 新表由 `create_all` 建（表名 / 列 / 唯一约束名都符合约定，**且不撞**
   `uq_free_model_usage_day`）；
6. 统计维度是 `model_id` + `model`，**没有 `model_config_id`**。

全部用 in-memory SQLite + `StaticPool`，不碰真实库。
"""

from __future__ import annotations

import shutil
import tempfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect
from sqlmodel import Session, SQLModel, create_engine, select

from app.db.models import FeatureLLMUsage, GlobalFreeModelUsage
from app.llm.feature_usage import (
    FeatureUsageDelta,
    aggregate_feature_usage,
    bump_feature_usage,
    read_feature_usage,
    utc_date_string,
)

DAY = "2026-12-04"


@pytest.fixture()
def engine() -> Iterator[object]:
    """独立库。

    用**文件** SQLite 而不是 `sqlite://`（in-memory）+ StaticPool：in-memory 库在
    StaticPool 下所有线程共用同一个连接，并发事务会互相看到未提交的快照，
    测出的「丢数」是连接共享造成的假象，不是 `UPDATE→INSERT→撞约束→重试`
    这条路径的问题。文件库让每个线程拿自己的连接，才是真实并发形态。
    """
    workdir = Path(tempfile.mkdtemp(prefix="ota_usage_"))
    try:
        eng = create_engine(
            f"sqlite:///{workdir / 'usage.db'}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        SQLModel.metadata.create_all(eng)
        yield eng
        eng.dispose()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _delta(**kwargs: int) -> FeatureUsageDelta:
    base = {"calls": 1, "failed_calls": 0, "prompt_tokens": 1000, "completion_tokens": 200}
    base.update(kwargs)
    return FeatureUsageDelta(**base)


def _bump(engine, *, delta: FeatureUsageDelta | None = None, **overrides) -> bool:
    params = {
        "tenant_id": "tenant_a",
        "feature_key": "ota-review",
        "model_id": "deepseek",
        "model": "deepseek-v4.1-flash-1017",
        "delta": delta or _delta(),
        "usage_date": DAY,
    }
    params.update(overrides)
    return bump_feature_usage(session_factory=engine, **params)


# ---------------------------------------------------------------- 表结构


def test_table_name_and_columns(engine) -> None:
    inspector = inspect(engine)
    assert "feature_llm_usage" in inspector.get_table_names()
    columns = {column["name"] for column in inspector.get_columns("feature_llm_usage")}
    assert columns == {
        "id",
        "tenant_id",
        "feature_key",
        "model_id",
        "model",
        "usage_date",
        "calls",
        "failed_calls",
        "prompt_tokens",
        "completion_tokens",
        "updated_at",
    }


def test_no_model_config_id_column(engine) -> None:
    """方案 B 下没有 ModelConfig 行可引用，这张表也不许有 `model_config_id`。"""
    columns = {c["name"] for c in inspect(engine).get_columns("feature_llm_usage")}
    assert "model_config_id" not in columns


def test_unique_constraint_name_does_not_collide(engine) -> None:
    """约束名必须是 schema 级唯一对象；撞 `uq_free_model_usage_day` 会让建表直接失败。"""
    inspector = inspect(engine)
    names = {c["name"] for c in inspector.get_unique_constraints("feature_llm_usage")}
    assert "uq_feature_llm_usage_day" in names
    assert "uq_free_model_usage_day" not in names

    # 两张表同时存在（create_all 全量建过）说明约束名没打架
    assert "global_free_model_usage" in inspector.get_table_names()
    assert GlobalFreeModelUsage.__table__.name == "global_free_model_usage"


def test_counter_columns_have_server_default_zero(engine) -> None:
    """老行/并发插入都靠 `server_default` 兜底，缺一个就会插入 NULL 炸掉。"""
    for column in FeatureLLMUsage.__table__.columns:
        if column.name in {"calls", "failed_calls", "prompt_tokens", "completion_tokens"}:
            assert column.server_default is not None, column.name
            assert str(column.server_default.arg) == "0", column.name


def test_usage_date_is_plain_string_column(engine) -> None:
    """UTC `YYYY-MM-DD` 字符串，不是 Date 列（规避 SQLite/PG 时区列差异）。"""
    column = FeatureLLMUsage.__table__.columns["usage_date"]
    # SQLModel 把 `str` 映射成 `AutoString`（TypeDecorator 包 String），
    # 类名 / python_type 都会随版本变，所以按 DDL 编译结果判断最稳。
    ddl = str(column.type.compile(dialect=engine.dialect))
    assert "VARCHAR" in ddl.upper(), ddl
    assert "DATE" not in ddl.upper(), ddl
    assert utc_date_string(datetime(2026, 12, 4, 23, 59, tzinfo=UTC)) == "2026-12-04"


# ---------------------------------------------------------------- 基本累加


def test_first_write_inserts_then_updates(engine) -> None:
    assert _bump(engine) is True
    assert read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    ) == {"calls": 1, "failed_calls": 0, "prompt_tokens": 1000, "completion_tokens": 200}

    assert _bump(engine) is True
    assert read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    ) == {"calls": 2, "failed_calls": 0, "prompt_tokens": 2000, "completion_tokens": 400}


def test_rows_are_keyed_by_tenant_feature_model_and_day(engine) -> None:
    _bump(engine)
    _bump(engine, tenant_id="tenant_b")
    _bump(engine, feature_key="other-feature")
    _bump(engine, model_id="another-model", model="another")
    _bump(engine, usage_date="2026-12-05")

    with Session(engine) as db:
        rows = db.exec(select(FeatureLLMUsage)).all()
    assert len(rows) == 5
    assert {row.tenant_id for row in rows} == {"tenant_a", "tenant_b"}
    assert {row.model_id for row in rows} == {"deepseek", "another-model"}
    assert {row.usage_date for row in rows} == {DAY, "2026-12-05"}


def test_read_returns_none_for_missing_row(engine) -> None:
    assert read_feature_usage(
        tenant_id="nobody", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    ) is None


def test_empty_delta_is_skipped(engine) -> None:
    assert _bump(engine, delta=FeatureUsageDelta()) is False
    assert read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    ) is None


@pytest.mark.parametrize(
    "missing",
    [{"tenant_id": ""}, {"feature_key": ""}, {"model_id": ""}],
)
def test_missing_key_is_skipped_not_raised(engine, missing: dict[str, str]) -> None:
    """三个键任一为空必然写脏行，直接跳过；统计不该把主业务带崩。"""
    assert _bump(engine, **missing) is False


def test_negative_delta_is_clamped(engine) -> None:
    """负数不该把计数减回去（token 数是历史事实，只能单调增）。"""
    _bump(engine, delta=FeatureUsageDelta(calls=-5, prompt_tokens=-100))
    row = read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    )
    assert row == {"calls": 0, "failed_calls": 0, "prompt_tokens": 0, "completion_tokens": 0}


# ---------------------------------------------------------------- 并发


def test_concurrent_bumps_do_not_lose_counts(engine) -> None:
    """两路并发写同一 (tenant, feature, model_id, date) 不丢数。

    这条守的是「先 UPDATE，rowcount==0 再 INSERT，INSERT 撞唯一约束就
    rollback 后重跑 UPDATE」这条路径——最容易被写成 read-modify-write 而丢数。
    """
    threads = 8
    per_thread = 5
    barrier = threading.Barrier(threads)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(per_thread):
                bump_feature_usage(
                    tenant_id="tenant_a",
                    feature_key="ota-review",
                    model_id="deepseek",
                    model="deepseek-v4.1-flash-1017",
                    delta=_delta(calls=1, prompt_tokens=100, completion_tokens=10),
                    usage_date=DAY,
                    session_factory=engine,
                )
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常必须带回主线程
            errors.append(exc)

    pool = [threading.Thread(target=worker) for _ in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join(timeout=15)

    assert errors == []
    row = read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    )
    assert row is not None
    assert row["calls"] == threads * per_thread
    assert row["prompt_tokens"] == threads * per_thread * 100
    assert row["completion_tokens"] == threads * per_thread * 10


# ---------------------------------------------------------------- 失败隔离


def test_db_failure_only_warns(engine, caplog) -> None:
    """写库失败只记 WARNING，不抛——用户拿到的结果不能因为记账挂了而丢。"""

    class BrokenEngine:
        def connect(self):
            raise RuntimeError("db is on fire")

        def begin(self):
            raise RuntimeError("db is on fire")

    with caplog.at_level("WARNING"):
        result = bump_feature_usage(
            tenant_id="tenant_a",
            feature_key="ota-review",
            model_id="deepseek",
            model="m",
            delta=_delta(),
            usage_date=DAY,
            session_factory=BrokenEngine(),
        )
    assert result is False
    # 两条 WARNING 都在守同一件事：不管异常是 SQLAlchemy 的还是别的，都不能抛出去
    messages = [record.message for record in caplog.records]
    assert any("feature usage bump" in message for message in messages), messages


def test_business_rollback_does_not_undo_count(engine) -> None:
    """主业务回滚不影响计数：计数走**独立 Session 自己 commit**。

    用两个 session 模拟：业务 session 里写一条业务数据后 rollback，
    计数 session 已经提交的值必须还在。
    """
    _bump(engine)
    with Session(engine) as business:
        business.add(FeatureLLMUsage(
            id="manual", tenant_id="scratch", feature_key="x",
            model_id="y", usage_date=DAY,
        ))
        business.flush()
        business.rollback()

    row = read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    )
    assert row is not None and row["calls"] == 1
    with Session(engine) as db:
        manual = select(FeatureLLMUsage).where(FeatureLLMUsage.id == "manual")
        assert db.exec(manual).first() is None


# ---------------------------------------------------------------- 聚合


def test_aggregate_by_feature_key(engine) -> None:
    _bump(engine)  # 1 次 / 1000 prompt
    _bump(engine, delta=_delta(calls=2, prompt_tokens=500, completion_tokens=50))  # +2 / +500
    _bump(engine, feature_key="other-feature", delta=_delta(calls=1, prompt_tokens=10))

    rows = aggregate_feature_usage(session_factory=engine)
    by_key = {row["bucket"]: row for row in rows}
    assert by_key["ota-review"]["calls"] == 3
    assert by_key["ota-review"]["prompt_tokens"] == 1500
    assert by_key["other-feature"]["prompt_tokens"] == 10
    # 按 token 总量降序
    assert rows[0]["bucket"] == "ota-review"


def test_aggregate_by_model_id_and_model(engine) -> None:
    _bump(engine, model_id="deepseek", model="deepseek-v4.1-flash-1017")
    _bump(engine, model_id="qwen", model="qwen-max", delta=_delta(prompt_tokens=9999))

    by_model_id = {
        row["bucket"]: row
        for row in aggregate_feature_usage(group_by="model_id", session_factory=engine)
    }
    assert by_model_id["deepseek"]["calls"] == 1
    assert by_model_id["qwen"]["prompt_tokens"] == 9999

    by_model = {
        row["bucket"]: row
        for row in aggregate_feature_usage(group_by="model", session_factory=engine)
    }
    assert set(by_model) == {"deepseek-v4.1-flash-1017", "qwen-max"}


def test_aggregate_filters(engine) -> None:
    _bump(engine)
    _bump(engine, tenant_id="tenant_b")

    only_a = aggregate_feature_usage(tenant_id="tenant_a", session_factory=engine)
    assert len(only_a) == 1 and only_a[0]["calls"] == 1

    none = aggregate_feature_usage(feature_key="nope", session_factory=engine)
    assert none == []


def test_aggregate_rejects_unknown_group_by(engine) -> None:
    with pytest.raises(ValueError):
        aggregate_feature_usage(group_by="tenant_id", session_factory=engine)


# ---------------------------------------------------------------- 顺序隔离


def test_usage_id_prefix(engine) -> None:
    _bump(engine)
    with Session(engine) as db:
        row = db.exec(select(FeatureLLMUsage)).first()
    assert row is not None and row.id.startswith("featusage_")

# ---------------------------------------------------- 生产库护栏（2026-12-04 事故）

def test_no_implicit_fallback_to_production_engine_under_pytest() -> None:
    """未显式传 `session_factory` 时，pytest 下**必须拒绝写入**。

    事故背景：`execute_ota_review` 的几个单测漏传 `usage_session_factory`，
    于是 `session_factory or engine` 回落到全局 engine，把 210 行 `stub-model`
    计数写进了远端 PostgreSQL。统计写入本身「失败不抛」，所以它不会让测试变红，
    只会安静污染真库——必须用测试锁死这个行为。
    """
    from app.llm import feature_usage as module

    assert module._resolve_factory(None) is None, (
        "pytest 下未传 session_factory 时不得回落到全局 engine"
    )


def test_explicit_session_factory_is_always_honoured(engine) -> None:
    """显式传工厂时照常写入（护栏只挡隐式回落，不影响正常路径）。"""
    from app.llm import feature_usage as module

    assert module._resolve_factory(engine) is engine


def test_read_paths_do_not_fall_back_to_production_engine_under_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**读路径**同样不许隐式回落，且返回值要与声明的类型一致。

    只断言「返回 None / []」是不够的：如果生产库里本来就恰好没有那行，护栏被删掉
    之后这两个断言照样通过（实测过，会漏掉回归）。所以这里把全局 `engine` 换成一个
    「一被连接就炸」的哨兵——只要读路径偷偷回落，测试立刻红。

    `read_feature_usage` 声明 `dict | None`、`aggregate_feature_usage` 声明 `list`，
    护栏分支若 `return False` 就是静默的类型违约（`.get()` 会 AttributeError、
    `for row in rows` 会 TypeError），只在「跑在 pytest 且漏传工厂」时冒出来，最难查。
    """
    from app.llm import feature_usage as module

    def _explode(*_a: Any, **_k: Any) -> Any:
        raise AssertionError(
            "读路径回落到生产 engine 了！护栏失效会让单测静默读生产库"
        )

    monkeypatch.setattr(module, "engine", object())
    monkeypatch.setattr(module, "Session", _explode)

    assert module.read_feature_usage(
        tenant_id="t", feature_key="ota-review", model_id="m"
    ) is None
    assert module.aggregate_feature_usage() == []


def test_guard_only_skips_writes_not_reads_of_explicit_engine(engine) -> None:
    """护栏不影响显式 engine：写进去之后用显式 engine 读得回来。"""
    from app.llm.feature_usage import aggregate_feature_usage, read_feature_usage

    assert _bump(engine) is True
    row = read_feature_usage(
        tenant_id="tenant_a", feature_key="ota-review", model_id="deepseek",
        usage_date=DAY, session_factory=engine,
    )
    assert row is not None and row["calls"] == 1
    assert len(aggregate_feature_usage(session_factory=engine)) == 1
