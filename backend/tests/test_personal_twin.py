from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from app.agents.branching import (
    ensure_agent_private_knowledge_branch, ensure_knowledge_base_version, knowledge_version_for_upload,
    visible_knowledge_base_versions, visible_published_skills,
)
from app.agents import twin_learning
from app.agents.schema import AgentProfileCreateRequest, AgentProfileUpdateRequest
from app.agents.twin_schema import TwinLearningRequest, TwinSyncRequest
from app.api import agents, knowledge, scheduled_tasks
from app.db.models import (
    AgentProfile, AgentResourceBinding, GeneralSkill, KnowledgeBase, KnowledgeIngestJob,
    ModelConfig, ScheduledTaskRun, Tenant, User, utc_now,
)
from app.knowledge.schema import FeishuDocumentImportRequest, KnowledgeSearchRequest
from app.lark_cli import documents
from app.lark_cli.runner import LarkCliResult, LarkCliRunError
from app.scheduled_tasks.schema import ScheduledTaskCreateRequest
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


def test_twin_creation_learns_profile_and_private_workflows_and_skills_before_save(
    db: Session, monkeypatch,
):
    owner = db.get(User, "owner")
    db.add(ModelConfig(
        tenant_id="tenant_demo", name="Default", model="test-model",
        api_key_encrypted="test", is_default=True,
    ))
    db.commit()
    sent = []
    read_documents = []

    class TestModel:
        def __init__(self, config):
            assert config.model == "test-model"

        def generate_json(self, _prompt, payload):
            sent.append(payload)
            return {
                "profile": {
                    "focus": "Prepare maintenance handoffs",
                    "habits": "Lead with open risks",
                    "review_with_owner": "Ask if the next owner is unclear",
                },
                "workflows": [{
                    "name": "Handoff review",
                    "purpose": "When preparing a maintenance handoff",
                    "steps": ["Check the open risks", "Give the next action and name its owner"],
                }],
                "skills": [{
                    "name": "Handoff template",
                    "purpose": "Turn tickets into handoff notes",
                    "instructions": "Use headings for risks, next action, and owner.",
                }],
            }

    def feishu_document(_db, *, tenant_id, user_id, agent_id, url):
        read_documents.append((tenant_id, user_id, agent_id, url))
        return documents.FeishuDocument("Projects", "Closed deployment handoff", url, "Abc12345")

    monkeypatch.setattr(twin_learning, "LLMClient", TestModel)
    monkeypatch.setattr(twin_learning, "read_feishu_document", feishu_document)
    link = "https://example.feishu.cn/wiki/Abc12345"
    request = TwinLearningRequest(
        tenant_id="tenant_demo",
        files=[{"name": "Maintenance.md", "text": "Maintenance handoff practice"}],
        feishu_urls=[link + "?from=navigation", link],
        locale="en-US",
    )
    draft = agents.prepare_personal_twin(request, None, db, owner)
    assert draft.based_on is None
    assert not db.exec(select(AgentProfile)).all()
    assert read_documents == [("tenant_demo", "owner", None, link)]
    assert [item["title"] for item in sent[0]["work_materials"]] == ["Maintenance.md", "Projects"]
    ordinary = agents.create_agent(
        AgentProfileCreateRequest(tenant_id="tenant_demo", name="Ordinary"), db, owner,
    )
    with pytest.raises(HTTPException) as wrong_type:
        agents.create_agent(AgentProfileCreateRequest(
            tenant_id="tenant_demo", name="Not a twin", personal_twin_learning=draft,
        ), db, owner)
    assert wrong_type.value.status_code == 422
    twin = agents.create_agent(AgentProfileCreateRequest(
        tenant_id="tenant_demo", name="My handoffs", personal_twin=True, personal_twin_learning=draft,
    ), db, owner)
    assert "Lead with open risks" in twin.persona_prompt
    assert twin.metadata["personal_twin_learning"]["sources"][1]["url"] == link
    assert {resource.resource_type for resource in twin.resources} == {"skill", "general_skill"}
    assert all(resource.metadata["scope"] == "agent_private" for resource in twin.resources)
    assert not visible_published_skills(db, "tenant_demo", ordinary.id)
    assert len(visible_published_skills(db, "tenant_demo", twin.id)) == 1
    skill = db.exec(select(GeneralSkill)).one()
    assert skill.permissions_json == {"network": False, "python": False}
    assert "Use headings for risks" in skill.skill_markdown

    with pytest.raises(HTTPException) as unsupported:
        agents.prepare_personal_twin(request, ordinary.id, db, owner)
    assert unsupported.value.status_code == 404
    for user_id in ("reader", "admin"):
        actor = db.get(User, user_id)
        with pytest.raises(HTTPException) as denied:
            agents.prepare_personal_twin(request, twin.id, db, actor)
        assert denied.value.status_code == 403
        with pytest.raises(HTTPException) as denied:
            agents.sync_personal_twin(
                twin.id, TwinSyncRequest(tenant_id="tenant_demo", draft=draft), db, actor,
            )
        assert denied.value.status_code == 403
    assert len(sent) == 1

    refresh = request.model_copy(update={"files": []})
    next_draft = agents.prepare_personal_twin(refresh, twin.id, db, owner)
    assert read_documents[-1] == ("tenant_demo", "owner", twin.id, link)
    assert next_draft.based_on == twin.updated_at
    assert "Lead with open risks" in sent[-1]["approved_work_profile"]
    assert next_draft.sources[-1].title == "Maintenance.md"
    next_draft.profile.habits = "Lead with confirmed facts, then open risks"
    next_draft.workflows[0].steps[0] = "List confirmed facts first"
    save = TwinSyncRequest(tenant_id="tenant_demo", draft=next_draft)
    updated = agents.sync_personal_twin(twin.id, save, db, owner)
    assert "confirmed facts" in updated.persona_prompt
    resources = db.exec(select(AgentResourceBinding).where(
        AgentResourceBinding.agent_id == twin.id,
    )).all()
    assert len(resources) == 2
    compiled = visible_published_skills(db, "tenant_demo", twin.id)
    assert compiled[0].content_json["nodes"][0]["instruction"] == "List confirmed facts first"
    with pytest.raises(HTTPException) as stale:
        agents.sync_personal_twin(twin.id, save, db, owner)
    assert stale.value.status_code == 409
    assert db.get(AgentProfile, twin.id).persona_prompt == updated.persona_prompt


def test_twin_learning_requires_an_enabled_default_model(db: Session):
    twin = create_twin(db)
    request = TwinLearningRequest(
        tenant_id="tenant_demo", files=[{"name": "Notes.txt", "text": "Report sample"}],
    )
    with pytest.raises(HTTPException) as missing:
        agents.prepare_personal_twin(request, twin.id, db, db.get(User, "owner"))
    assert missing.value.detail == "TWIN_MODEL_REQUIRED"
    assert db.get(AgentProfile, twin.id).persona_prompt == twin.persona_prompt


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


def test_personal_twin_knowledge_cannot_be_opened_in_another_scope(db: Session):
    twin = create_twin(db)
    other = agents.create_agent(
        AgentProfileCreateRequest(tenant_id="tenant_demo", name="Other staff", source_mode="blank"),
        db, db.get(User, "reader"),
    )
    base = KnowledgeBase(tenant_id="tenant_demo", name="Private work material")
    db.add(base)
    db.flush()
    ensure_agent_private_knowledge_branch(db, "tenant_demo", twin.id, base)
    db.commit()

    assert base.id in visible_knowledge_base_versions(db, "tenant_demo", twin.id)
    assert base.id not in visible_knowledge_base_versions(db, "tenant_demo", other.id)
    for scope in (None, other.id):
        with pytest.raises(HTTPException) as hidden:
            knowledge_version_for_upload(db, "tenant_demo", base.id, scope)
        assert hidden.value.status_code == 404
    with pytest.raises(HTTPException) as denied:
        agents._ensure_can_copy_from_agent(db.get(AgentProfile, twin.id), db.get(User, "owner"))
    assert denied.value.status_code == 403


def test_knowledge_search_with_no_visible_selected_versions_stays_empty(db, monkeypatch):
    base = KnowledgeBase(tenant_id="tenant_demo", name="Visible material")
    db.add(base)
    db.flush()
    version = ensure_knowledge_base_version(db, base, "v1")
    db.commit()
    monkeypatch.setattr(knowledge, "visible_knowledge_base_version_ids", lambda *args: [version.id])
    monkeypatch.setattr(
        knowledge.KnowledgeService, "search",
        lambda *args, **kwargs: pytest.fail("An empty selection must not search any documents"),
    )
    result = knowledge.search_knowledge(
        KnowledgeSearchRequest(
            tenant_id="tenant_demo", query="handbook", knowledge_base_version_ids=["inactive"],
        ), db, db.get(User, "owner"),
    )
    assert result.trace[0]["phase"] == "no_visible_knowledge"


def test_personal_twin_schedules_and_run_history_are_owner_only(db: Session):
    twin = create_twin(db)
    owner, admin = db.get(User, "owner"), db.get(User, "admin")
    task = scheduled_tasks.create_enterprise_scheduled_task(
        ScheduledTaskCreateRequest(
            tenant_id="tenant_demo", agent_id=twin.id, title="Weekly draft", prompt="Draft a recap",
            status="paused",
        ), owner, db,
    )
    run = ScheduledTaskRun(
        tenant_id="tenant_demo", agent_id=twin.id, user_id=owner.id,
        scheduled_task_id=task.id, scheduled_for=utc_now(), result_summary="A private recap",
    )
    db.add(run)
    db.commit()
    assert task.next_run_at is None
    assert scheduled_tasks._get_task(db, "tenant_demo", task.id, owner).id == task.id
    assert not scheduled_tasks._list_tasks(db, "tenant_demo", admin, None, None)
    assert not scheduled_tasks.list_enterprise_scheduled_task_runs_for_agent(
        "tenant_demo", None, None, 10, admin, db
    )
    assert [row.id for row in scheduled_tasks.list_enterprise_scheduled_task_runs_for_agent(
        "tenant_demo", twin.id, None, 10, owner, db
    )] == [run.id]
    with pytest.raises(HTTPException) as denied:
        scheduled_tasks._get_task(db, "tenant_demo", task.id, admin)
    assert denied.value.status_code == 403
