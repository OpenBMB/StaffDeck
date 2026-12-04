"""功能级 LLM 用量记账：`feature_llm_usage` 表的唯一写入点。

## 为什么单独一张表

`AppUsageCounter` 记的是「执行了几次」（排行榜要的），`GlobalFreeModelUsage`
记的是「某用户对某免费员工今天还剩几问」（配额要的）。这张表回答的是另一个问题：
**某个功能、在哪个配置模型上、今天烧了多少 token、失败了几次**。
三个口径互不替代，混在一张表里迟早要加一堆可空列。

## 统计维度为什么是 `model_id` + `model` 而不是 `model_config_id`

功能级模型配置只认 `backend/config/model_profiles.json`，不建表、不落库
（见 `app/ota_review/model_profile.py`），所以不存在能引用的 `model_configs` 行。
拆成两列各有用途：

- `model_id` 是**配置名**：运维换了 key 或换了网关地址，统计趋势不该断；
- `model` 是**实际模型名**：真的换了模型之后，历史数据不能被追溯改写。

## 写入形态：独立 Session + 自行 commit + SQL 侧自增

照 `app/api/app_usage.bump_app_usage` 的范式，三条理由：

1. **纯统计不能因主业务回滚被撤掉**——用户已经烧掉的 token 不会因为响应失败退回来；
2. **不能让计数的 INSERT 搅乱主事务的 flush 顺序**（外键/唯一约束的报错时机不可控）；
3. **并发安全**：`calls = calls + :n` 在 SQL 侧完成，两个请求同时打到同一行不会互相覆盖。

流程是「先 UPDATE，`rowcount==0` 再 INSERT，INSERT 撞唯一约束（并发）就
rollback 后重跑同一条 UPDATE」。不先 SELECT 判存在：那会多一次往返，而且在
并发下判完到写入之间仍可能被别人插入——唯一约束才是真正的仲裁者。

**写库失败只记 WARNING 不抛。** 统计是副产物，不能让用户因为「记账挂了」而拿不到
已经算出来的结果。
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text as sql_text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlmodel import Session

from app.db.database import engine

logger = logging.getLogger(__name__)


def _resolve_factory(session_factory: Any) -> Any:
    """选出要写入的 Session 工厂，**绝不让测试静默写进生产库**。

    2026-12-04 事故：`execute_ota_review` 的几个单测漏传 `usage_session_factory`，
    于是 `session_factory or engine` 回落到全局 engine，把 210 行 `stub-model`
    计数直接写进了远端 PostgreSQL 的 `feature_llm_usage`。统计写入是「失败也不该
    抛」的旁路，所以它不会让测试变红——只会安静地污染真库，这是最坏的组合。

    因此：未显式传工厂且进程内已导入 pytest 时，直接判定为「不写」。
    单测要验写入必须自己传 in-memory engine（既有用例都是这么做的），
    漏传则计数不落库、同时打 WARNING，让问题当场可见而不是攒到生产库。
    """
    if session_factory is not None:
        return session_factory
    if "pytest" in sys.modules:
        logger.warning(
            "feature usage write skipped: running under pytest without an explicit "
            "session_factory; refusing to touch the production engine. "
            "Pass session_factory=<in-memory engine> to assert counting behaviour."
        )
        return None
    return engine


def utc_date_string(moment: datetime | None = None) -> str:
    """UTC `YYYY-MM-DD`。与 `GlobalFreeModelUsage.usage_date` 同口径。

    统一走 UTC 而不是本地时区：服务器换时区不该让同一天的用量裂成两行。
    """
    current = moment or datetime.now(UTC)
    if current.tzinfo is not None:
        current = current.astimezone(UTC)
    return current.strftime("%Y-%m-%d")


@dataclass(frozen=True)
class FeatureUsageDelta:
    """一次执行要累加到账上的增量（全非负）。"""

    calls: int = 0
    failed_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def is_empty(self) -> bool:
        return not (self.calls or self.failed_calls or self.prompt_tokens or self.completion_tokens)

    def as_dict(self) -> dict[str, int]:
        return {
            "calls": max(0, int(self.calls)),
            "failed_calls": max(0, int(self.failed_calls)),
            "prompt_tokens": max(0, int(self.prompt_tokens)),
            "completion_tokens": max(0, int(self.completion_tokens)),
        }


def bump_feature_usage(
    *,
    tenant_id: str,
    feature_key: str,
    model_id: str,
    model: str,
    delta: FeatureUsageDelta,
    usage_date: str | None = None,
    session_factory: Any = None,
) -> bool:
    """把 `delta` 累加进当日那一行，返回是否写成功（**不抛异常**）。

    `session_factory` 默认用全局 `engine`（生产路径）；测试传 in-memory engine
    即可，不必污染真实库。
    """

    if not tenant_id or not feature_key or not model_id:
        # 三个键任一为空就必然写坏一行脏数据，直接跳过（不抛，统计不该拖累主业务）
        logger.warning(
            "feature usage skipped: tenant=%r feature=%r model_id=%r",
            tenant_id,
            feature_key,
            model_id,
        )
        return False
    if delta.is_empty():
        return False

    day = usage_date or utc_date_string()
    values = {**delta.as_dict(), "updated_at": datetime.now(UTC).replace(tzinfo=None)}
    factory = _resolve_factory(session_factory)
    if factory is None:
        return False

    try:
        with Session(factory) as db:
            if _update_row(db, tenant_id, feature_key, model_id, day, values):
                db.commit()
                return True
            db.rollback()
            if _insert_row(db, tenant_id, feature_key, model_id, model, day, values):
                db.commit()
                return True
            # 两个人同时走到 INSERT，一个成功一个撞唯一约束。撞的那个回滚后重跑
            # 同一条 UPDATE——此时行必然已存在，UPDATE 一定命中。
            db.rollback()
            if _update_row(db, tenant_id, feature_key, model_id, day, values):
                db.commit()
                return True
            db.rollback()
            logger.warning(
                "feature usage row vanished after insert conflict: %s/%s/%s/%s",
                tenant_id,
                feature_key,
                model_id,
                day,
            )
            return False
    except SQLAlchemyError:
        logger.warning(
            "feature usage bump failed: tenant=%s feature=%s model_id=%s date=%s",
            tenant_id,
            feature_key,
            model_id,
            day,
            exc_info=True,
        )
        return False
    except Exception:
        # 兜底：连接池坏掉、驱动缺方法、SQLite 锁超时……都不该让用户拿不到结果。
        logger.warning(
            "feature usage bump crashed: tenant=%s feature=%s model_id=%s date=%s",
            tenant_id,
            feature_key,
            model_id,
            day,
            exc_info=True,
        )
        return False


def read_feature_usage(
    *,
    tenant_id: str,
    feature_key: str,
    model_id: str,
    usage_date: str | None = None,
    session_factory: Any = None,
) -> dict[str, int] | None:
    """读回当日那一行（测试与运维排查用；生产读统计走聚合查询）。

    pytest 下未显式传 `session_factory` 时护栏会判定「不读」，返回 ``None``
    （与「这一行不存在」同义，调用方本来就要处理 None）。
    """

    day = usage_date or utc_date_string()
    factory = _resolve_factory(session_factory)
    if factory is None:
        return None
    with Session(factory) as db:
        row = db.exec(
            _select_statement().bindparams(
                tenant_id=tenant_id, feature_key=feature_key, model_id=model_id, day=day
            )
        ).first()
    if row is None:
        return None
    return {
        "calls": int(row[0] or 0),
        "failed_calls": int(row[1] or 0),
        "prompt_tokens": int(row[2] or 0),
        "completion_tokens": int(row[3] or 0),
    }


# ---------------------------------------------------------------- SQL


def _update_row(
    db: Session,
    tenant_id: str,
    feature_key: str,
    model_id: str,
    day: str,
    values: dict[str, Any],
) -> bool:
    """SQL 侧自增。返回是否命中了已有行（`rowcount > 0`）。"""

    result = db.exec(
        sql_text(
            """
            UPDATE feature_llm_usage
               SET calls = calls + :calls,
                   failed_calls = failed_calls + :failed_calls,
                   prompt_tokens = prompt_tokens + :prompt_tokens,
                   completion_tokens = completion_tokens + :completion_tokens,
                   updated_at = :updated_at
             WHERE tenant_id = :tenant_id
               AND feature_key = :feature_key
               AND model_id = :model_id
               AND usage_date = :day
            """
        ).bindparams(
            tenant_id=tenant_id,
            feature_key=feature_key,
            model_id=model_id,
            day=day,
            **values,
        ).execution_options(synchronize_session=False)
    )
    return bool(result.rowcount and result.rowcount > 0)


def _insert_row(
    db: Session,
    tenant_id: str,
    feature_key: str,
    model_id: str,
    model: str,
    day: str,
    values: dict[str, Any],
) -> bool:
    """首次写入当天的行。撞唯一约束返回 False（由调用方 rollback 后重试 UPDATE）。"""

    try:
        db.exec(
            sql_text(
                """
                INSERT INTO feature_llm_usage
                    (id, tenant_id, feature_key, model_id, model, usage_date,
                     calls, failed_calls, prompt_tokens, completion_tokens, updated_at)
                VALUES
                    (:id, :tenant_id, :feature_key, :model_id, :model, :day,
                     :calls, :failed_calls, :prompt_tokens, :completion_tokens, :updated_at)
                """
            ).bindparams(
                id=f"featusage_{_short_id()}",
                tenant_id=tenant_id,
                feature_key=feature_key,
                model_id=model_id,
                model=model or "",
                day=day,
                **values,
            ).execution_options(synchronize_session=False)
        )
        return True
    except IntegrityError:
        return False


def _select_statement():
    return sql_text(
        """
        SELECT calls, failed_calls, prompt_tokens, completion_tokens
          FROM feature_llm_usage
         WHERE tenant_id = :tenant_id
           AND feature_key = :feature_key
           AND model_id = :model_id
           AND usage_date = :day
        """
    )


def _short_id() -> str:
    from uuid import uuid4

    return uuid4().hex[:16]


# ---------------------------------------------------------------- 聚合查询


def aggregate_feature_usage(
    *,
    feature_key: str | None = None,
    tenant_id: str | None = None,
    group_by: str = "feature_key",
    session_factory: Any = None,
) -> list[dict[str, Any]]:
    """按单维聚合（`feature_key` / `model_id` / `model`）。

    运维看板只需要「这个功能一共多少 token」和「哪个模型烧得最多」两种问题，
    所以只支持单维 `GROUP BY`：多维留给后面真需要时再加，避免现在写一堆没人用的分支。
    """

    allowed = {"feature_key", "model_id", "model"}
    if group_by not in allowed:
        raise ValueError(f"group_by 只支持 {sorted(allowed)}，收到 {group_by!r}")

    conditions: list[str] = []
    params: dict[str, Any] = {}
    if feature_key:
        conditions.append("feature_key = :feature_key")
        params["feature_key"] = feature_key
    if tenant_id:
        conditions.append("tenant_id = :tenant_id")
        params["tenant_id"] = tenant_id
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""

    statement = sql_text(
        f"""
        SELECT {group_by} AS bucket,
               SUM(calls) AS calls,
               SUM(failed_calls) AS failed_calls,
               SUM(prompt_tokens) AS prompt_tokens,
               SUM(completion_tokens) AS completion_tokens
          FROM feature_llm_usage{where}
         GROUP BY {group_by}
         ORDER BY SUM(prompt_tokens) + SUM(completion_tokens) DESC
        """
    )
    factory = _resolve_factory(session_factory)
    if factory is None:
        # 护栏：pytest 下未显式传工厂 → 返回空列表（「查不到任何行」），
        # 不抛异常，免得把「护栏触发」伪装成业务失败。
        return []
    with Session(factory) as db:
        rows = db.exec(statement.bindparams(**params)).all()
    return [
        {
            "bucket": str(row[0] or ""),
            "calls": int(row[1] or 0),
            "failed_calls": int(row[2] or 0),
            "prompt_tokens": int(row[3] or 0),
            "completion_tokens": int(row[4] or 0),
        }
        for row in rows
    ]