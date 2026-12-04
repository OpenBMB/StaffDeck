"""plaza_hot 热门资源聚合接口的口径回归测试。

参考 test_gallery_counts 的做法：不起 TestClient，直接调 handler，
用 in-memory SQLite + StaticPool 造最小租户数据。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.plaza_hot import plaza_hot
from app.db.models import (
    AgentProfile,
    AppUsageCounter,
    AgentResourceBinding,
    AgentSkillBranch,
    GeneralSkill,
    KnowledgeBase,
    ModelConfig,
    Skill,
    Tenant,
    User,
)
from app.security.auth import hash_password
from app.security.encryption import encrypt_secret

TENANT = "tenant_demo"


def _test_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _seed_minimal_tenant(db: Session) -> None:
    db.add(Tenant(id=TENANT, name="Demo"))
    db.add(
        User(
            id="user_demo",
            tenant_id=TENANT,
            username="user_demo",
            password_hash=hash_password("demo"),
        )
    )
    db.add(
        ModelConfig(
            tenant_id=TENANT,
            name="Fake model",
            api_key_encrypted=encrypt_secret("test-key"),
            model="fake",
            is_default=True,
            enabled=True,
        )
    )
    db.add(
        AgentProfile(
            id="agent_overall",
            tenant_id=TENANT,
            name="整体智能体",
            is_overall=True,
            status="active",
        )
    )
    db.commit()


def _gallery_binding(resource_type: str, resource_id: str) -> AgentResourceBinding:
    return AgentResourceBinding(
        tenant_id=TENANT,
        agent_id="agent_overall",
        resource_type=resource_type,
        resource_id=resource_id,
        status="active",
        metadata_json={},
    )


def _demo_admin():
    return User(
        id="user_admin",
        tenant_id=TENANT,
        username="user_admin",
        password_hash=hash_password("demo"),
        role="admin",
    )


def _call(db: Session):
    return plaza_hot(tenant_id=TENANT, db=db, current_user=_demo_admin())


def test_hot_empty_tenant_returns_empty_items():
    with _test_session() as db:
        _seed_minimal_tenant(db)
        payload = _call(db)
        assert payload.items == []
        assert payload.generated_at is not None


def test_hot_ranks_by_real_counters_and_skips_unpublished():
    with _test_session() as db:
        _seed_minimal_tenant(db)
        now = datetime(2026, 10, 13, 12, 0, 0)
        older = now - timedelta(days=3)

        # 数字员工：usage_count 就是热度；未发布 / overall / 下线不进榜
        db.add(
            AgentProfile(
                id="agent_a", tenant_id=TENANT, name="报销专员", status="active",
                usage_count=42, metadata_json={"published_to_gallery": True},
            )
        )
        db.add(
            AgentProfile(
                id="agent_b", tenant_id=TENANT, name="新人专员", status="active",
                usage_count=0, metadata_json={"published_to_gallery": True},
            )
        )
        db.add(
            AgentProfile(
                id="agent_off", tenant_id=TENANT, name="下线员工", status="offline",
                usage_count=999, metadata_json={"published_to_gallery": True},
            )
        )

        # 技能：download_count 是热度；draft 不进榜
        gs_hot = GeneralSkill(
            tenant_id=TENANT, slug="ppt-builder", name="PPT 技能",
            skill_markdown="# x", status="published", download_count=7,
        )
        gs_draft = GeneralSkill(
            tenant_id=TENANT, slug="draft", name="草稿技能",
            skill_markdown="# x", status="draft", download_count=100,
        )
        db.add(gs_hot)
        db.add(gs_draft)
        db.add(_gallery_binding("general_skill", gs_hot.id))

        # SOP：published；热度 = 被复制分支数（排除 overall 宿主自己的分支）
        sop = Skill(
            tenant_id=TENANT, skill_id="sop_hot", name="指标分析 SOP",
            content_json={}, status="published",
        )
        db.add(sop)
        db.add(_gallery_binding("skill", sop.id))
        db.add(
            AgentSkillBranch(
                tenant_id=TENANT, agent_id="agent_a", skill_id="sop_hot__branch1",
                source_skill_id=sop.id, content_json={},
            )
        )
        db.add(
            AgentSkillBranch(
                tenant_id=TENANT, agent_id="agent_a", skill_id="sop_hot__branch2",
                source_skill_id=sop.id, content_json={},
            )
        )
        # overall 宿主自己的发布分支不计热度
        db.add(
            AgentSkillBranch(
                tenant_id=TENANT, agent_id="agent_overall", skill_id="sop_hot__pub",
                source_skill_id=sop.id, content_json={},
            )
        )

        # 知识库：active + overall 绑定可见；热度 = 员工侧复制绑定数
        kb = KnowledgeBase(tenant_id=TENANT, name="产品资料库", status="active")
        db.add(kb)
        db.add(_gallery_binding("knowledge_base", kb.id))
        db.add(
            AgentResourceBinding(
                tenant_id=TENANT, agent_id="agent_a",
                resource_type="knowledge_base", resource_id=kb.id,
                status="active", metadata_json={},
            )
        )
        db.commit()

        payload = _call(db)
        by_ref = {item.ref_id: item for item in payload.items}

        assert by_ref["agent_a"].metric_value == 42
        assert by_ref["agent_a"].metric_label == "被使用"
        assert by_ref[gs_hot.id].metric_value == 7
        assert by_ref[sop.id].metric_value == 2  # overall 的发布分支已排除
        assert by_ref[kb.id].metric_value == 1  # overall 的发布绑定已排除
        assert "agent_off" not in by_ref
        assert gs_draft.id not in by_ref
        assert by_ref["agent_b"].metric_value == 0  # 0 分也返回，页面不为空

        # 排序：score 降序，冠军是 usage=42 的员工
        assert payload.items[0].ref_id == "agent_a"
        scores = [item.score for item in payload.items]
        assert scores == sorted(scores, reverse=True)
        assert len(payload.items) <= 10


def test_catalog_app_usage_counters_are_listed():
    """前端本地清单类 Agent（OA 单据助手 / OCR 助手 / OTA 渠道评价分析）用过之后要进首页排行。

    这类 Agent 是 `agent-catalog.json` 里的静态条目、不落库，热度只能来自
    `app_usage_counters`；`ref_id` 必须等于清单的 `id`，前端靠它反查工作台路由。

    决策助手已按业务要求**从排行榜统计中移除**（2026-12-04）：即使计数器有历史
    累积值，也不得进榜。见本文件末尾 `test_decision_assistant_is_not_ranked`。
    """
    with _test_session() as db:
        _seed_minimal_tenant(db)
        # 没用过 → 不进榜（新租户页面不该凭空多出 0 次记录）
        assert [i for i in _call(db).items if i.kind == "agents"] == []

        db.add(AppUsageCounter(app_key="oa-assistant", usage_count=5))
        db.add(AppUsageCounter(app_key="ocr-assistant", usage_count=25))
        # 决策助手的计数仍然会被写入（功能本身没变），但不该进榜
        db.add(AppUsageCounter(app_key="decision-assistant", usage_count=18))
        db.commit()

        by_ref = {i.ref_id: i for i in _call(db).items}
        for ref_id, expected in (
            ("oa-assistant", 5),
            ("ocr-assistant", 25),
        ):
            row = by_ref[ref_id]
            assert row.kind == "agents"
            assert row.metric_value == expected
            assert row.metric_label == "被使用"

        assert by_ref["ocr-assistant"].title == "OCR 助手"
        # 排序仍按真实计数降序，且决策助手不在其中
        assert [i.ref_id for i in _call(db).items][:2] == [
            "ocr-assistant",
            "oa-assistant",
        ]
        assert "decision-assistant" not in by_ref


def test_decision_assistant_is_not_ranked():
    """决策助手**不参与**首页热门排行统计（业务要求，2026-12-04）。

    注意区分两件事：功能本身照常可用、`bump_app_usage` 照常计数，只是不展示在
    热门榜。所以这里断言的是「即使计数器有值也不进榜」，而不是「不能写计数」。
    """
    from app.api.plaza_hot import CATALOG_APP_META

    assert "decision-assistant" not in CATALOG_APP_META

    with _test_session() as db:
        _seed_minimal_tenant(db)
        db.add(AppUsageCounter(app_key="decision-assistant", usage_count=13245))
        db.commit()

        refs = [i.ref_id for i in _call(db).items]
        assert "decision-assistant" not in refs


def test_ota_review_app_counter_is_listed():
    """OTA 渠道评价分析（T12）：`ref_id == "ota-review"` 必须与 catalog `id` 逐字一致。

    `ota-review` 的 key 有三个来源必须对齐，任一处写错就静默掉榜：
    ① `agent-catalog.json` 的 `id`；② `plaza_hot.CATALOG_APP_META` 的 key；
    ③ `agent_apps.OTA_REVIEW_APP_KEY`（`bump_app_usage` 实参）。
    这里断言 ② 与 ③ 相等，并把 ① 交给前端 T12 的用例守。
    """

    from app.api.agent_apps import OTA_REVIEW_APP_KEY
    from app.api.plaza_hot import CATALOG_APP_META
    from app.ota_review import FEATURE_KEY

    assert OTA_REVIEW_APP_KEY == FEATURE_KEY == "ota-review"
    assert OTA_REVIEW_APP_KEY in CATALOG_APP_META

    with _test_session() as db:
        _seed_minimal_tenant(db)
        # 没用过 → 不进榜
        assert "ota-review" not in {i.ref_id for i in _call(db).items}

        db.add(AppUsageCounter(app_key=OTA_REVIEW_APP_KEY, usage_count=12))
        db.commit()

        row = {i.ref_id: i for i in _call(db).items}["ota-review"]
        assert row.kind == "agents"
        assert row.metric_value == 12
        assert row.metric_label == "被使用"
        assert row.title == "OTA 渠道评价分析"
        assert row.description  # 前端热门榜会渲染这句话
