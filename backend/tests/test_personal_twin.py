from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from app.agents.schema import AgentProfileCreateRequest, AgentProfileUpdateRequest
from app.api import agents, knowledge
from app.db.models import AgentProfile, KnowledgeBase, KnowledgeIngestJob, Tenant, User
from app.knowledge.schema import FeishuDocumentImportRequest
from app.lark_cli import documents
from app.lark_cli.runner import LarkCliResult, LarkCliRunError
from staffdeck_harness.composition.projection import agent_ref
from staffdeck_harness.security.oss_local import LocalIdentity, LocalPep


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Tenant(id="tenant_demo", name="Demo"),
                User(id="owner", tenant_id="tenant_demo", username="twin-owner", role="member",
                     password_hash="test"),
                User(id="reader", tenant_id="tenant_demo", username="reader", role="member",
                     password_hash="test"),
                User(id="admin", tenant_id="tenant_demo", username="admin", role="admin",
                     password_hash="test"),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


def create_twin(db: Session):
    return agents.create_agent(
        AgentProfileCreateRequest(
            tenant_id="tenant_demo",
            name="Weekly reports",
            description="Lead with completed work",
            personal_twin=True,
            metadata={"published_to_gallery": True, "owner_user_id": "reader"},
        ), db, db.get(User, "owner")
    )


def test_personal_twin_reuses_staff_profile_and_is_owner_only(db: Session):
    twin = create_twin(db)
    assert twin.persona_prompt == "Lead with completed work"
    assert twin.metadata["owner_user_id"] == "owner"
    assert twin.metadata["published_to_gallery"] is False
    assert not twin.resources
    ref = agent_ref(db.get(AgentProfile, twin.id))
    policy = LocalPep()
    assert policy.authorize(LocalIdentity().from_user(db.get(User, "owner")), "staff", "use", ref).allowed
    for user_id in ("reader", "admin"):
        actor = db.get(User, user_id)
        assert not policy.authorize(LocalIdentity().from_user(actor), "staff", "use", ref).allowed
        with pytest.raises(HTTPException) as denied:
            agents.get_agent(twin.id, "tenant_demo", db, actor)
        assert denied.value.status_code == 403

    updated = agents.update_agent(
        twin.id,
        AgentProfileUpdateRequest(
            tenant_id="tenant_demo",
            persona_prompt="Lead with open risks",
            metadata={"personal_twin": False, "published_to_gallery": True},
        ),
        db,
        db.get(User, "owner"),
    )
    assert updated.persona_prompt == "Lead with open risks"
    assert updated.metadata["personal_twin"] is True
    assert updated.metadata["published_to_gallery"] is False


@pytest.mark.parametrize("kind", ["docx", "wiki"])
def test_feishu_import_uses_owner_profile_and_private_ingest(db: Session, monkeypatch, kind):
    twin = create_twin(db)
    test_home = Path("/test/lark/tenant_demo/owner")
    calls = []
    monkeypatch.setattr(documents, "ensure_lark_cli", lambda: Path("/test/lark"))

    def user_home(tenant_id, user_id):
        assert (tenant_id, user_id) == ("tenant_demo", "owner")
        return test_home

    def run(binary, home, argv, **_kwargs):
        assert binary == Path("/test/lark") and home == test_home
        calls.append(argv)
        return LarkCliResult(0, "", "", {
            "ok": True,
            "data": {"document": {"content": "<title>Weekly &amp; reviews</title>\n# Rules\nLead with risks"}},
        })

    monkeypatch.setattr(documents, "user_home_dir", user_home)
    monkeypatch.setattr(documents, "configured_app_ids", lambda _home: {"test-app"})
    monkeypatch.setattr(documents, "run_lark_cli", run)
    monkeypatch.setattr(knowledge, "enqueue_async_job", lambda *args, **kw: None)
    url = f"https://example.feishu.cn/{kind}/Abc12345"
    request = FeishuDocumentImportRequest(tenant_id="tenant_demo", url=f"{url}?from=navigation")
    with pytest.raises(HTTPException) as denied:
        knowledge.import_feishu_document(request, twin.id, db, db.get(User, "reader"))
    assert denied.value.status_code == 403
    assert not calls

    job = knowledge.import_feishu_document(request, twin.id, db, db.get(User, "owner"))
    assert calls == [["docs", "+fetch", "--doc", url, "--doc-format", "markdown", "--as", "user"]]
    assert job.status == "queued"
    assert job.metadata["metadata"]["source_url"] == url
    base = db.get(KnowledgeBase, job.knowledge_base_id)
    assert base.name == "Weekly & reviews"
    assert base.metadata_json["scope"] == "agent_private"


@pytest.mark.parametrize("url", [
    "https://evilfeishu.cn/docx/Abc12345",
    "http://example.feishu.cn/docx/Abc12345",
    "https://example.feishu.cn@elsewhere.example/docx/Abc12345",
    "https://example.feishu.cn/base/Abc12345",
])
def test_feishu_import_rejects_unrecognized_links(url):
    with pytest.raises(ValueError):
        documents._document_url(url)


def test_failed_feishu_read_creates_no_local_material(db: Session, monkeypatch):
    twin = create_twin(db)

    def denied(*args, **kwargs):
        raise LarkCliRunError("FEISHU_DOCUMENT_UNREADABLE", "permission denied")

    monkeypatch.setattr(knowledge, "read_feishu_document", denied)
    with pytest.raises(HTTPException) as error:
        knowledge.import_feishu_document(
            FeishuDocumentImportRequest(
                tenant_id="tenant_demo", url="https://example.feishu.cn/docx/Abc12345",
            ),
            twin.id, db, db.get(User, "owner"),
        )
    assert error.value.status_code == 422
    assert not db.exec(select(KnowledgeIngestJob)).all()
    assert not db.exec(select(KnowledgeBase)).all()
