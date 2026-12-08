from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from app.agents.branching import (
    ensure_agent_private_knowledge_branch, ensure_knowledge_base_version, knowledge_version_for_upload,
    visible_knowledge_base_versions, visible_published_skills,
)
from app.agents import twin_cloud, twin_learning
from app.agents.schema import AgentProfileCreateRequest, AgentProfileUpdateRequest
from app.agents.twin_schema import (
    TwinCloudSyncRequest, TwinLearningDraft, TwinLearningRequest, TwinSharingRequest, TwinSyncRequest,
)
from app.api import agents, knowledge, scheduled_tasks
from app.db.models import (
    AgentProfile, AgentResourceBinding, GeneralSkill, KnowledgeBase, KnowledgeIngestJob,
    ModelConfig, PersonalTwinCloudSync, PersonalTwinOwner, ScheduledTaskRun, Tenant, User, utc_now,
)
from app.knowledge.schema import FeishuDocumentImportRequest, KnowledgeSearchRequest
from app.lark_cli import documents, personal
from app.lark_cli.provision import LarkCliProvisionError
from app.lark_cli.runner import LarkCliResult, LarkCliRunError
from app.scheduled_tasks.schema import ScheduledTaskCreateRequest
from staffdeck_harness.composition.projection import agent_ref
from staffdeck_harness.composition.local_sources import LocalStaffSource, LocalSopSource
from staffdeck_harness.contracts.sources import SourceContext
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


def test_one_twin_per_owner_including_archived_twins(db: Session):
    owner = db.get(User, "owner")
    reader = db.get(User, "reader")
    twin = create_twin(db)
    agents.update_agent(
        twin.id, AgentProfileUpdateRequest(tenant_id=twin.tenant_id, status="archived"), db, owner,
    )
    next_twin = AgentProfileCreateRequest(
        tenant_id=twin.tenant_id, name="Another twin", personal_twin=True,
    )
    with pytest.raises(HTTPException) as denied:
        agents.create_agent(next_twin, db, owner)
    assert denied.value.status_code == 409
    assert denied.value.detail["code"] == "PERSONAL_TWIN_ALREADY_EXISTS"
    assert denied.value.detail["agent_id"] == twin.id
    with pytest.raises(HTTPException) as unavailable:
        agents.prepare_personal_twin(TwinLearningRequest(tenant_id=twin.tenant_id), None, db, owner)
    assert unavailable.value.detail["code"] == "PERSONAL_TWIN_ALREADY_EXISTS"
    assert agents.create_agent(next_twin, db, reader).metadata["owner_user_id"] == reader.id

    agents.delete_agent(twin.id, twin.tenant_id, db, owner)
    assert db.get(PersonalTwinOwner, (twin.tenant_id, owner.id)) is None
    recreated = agents.create_agent(next_twin.model_copy(update={"name": "Replacement"}), db, owner)
    assert recreated.metadata["owner_user_id"] == owner.id


def test_existing_twins_are_kept_and_block_further_creation(db: Session):
    owner = db.get(User, "owner")
    db.add_all([
        AgentProfile(
            id="older-archived-twin", tenant_id=owner.tenant_id, name="Archived twin", status="archived",
            metadata_json={"personal_twin": True, "owner_user_id": owner.id},
        ),
        AgentProfile(
            id="existing-active-twin", tenant_id=owner.tenant_id, name="Active twin",
            metadata_json={"personal_twin": True, "owner_user_id": owner.id},
        ),
    ])
    db.commit()
    with pytest.raises(HTTPException) as denied:
        agents.create_agent(AgentProfileCreateRequest(
            tenant_id=owner.tenant_id, name="New twin", personal_twin=True,
        ), db, owner)
    assert denied.value.detail["agent_id"] == "existing-active-twin"
    assert len(db.exec(select(AgentProfile)).all()) == 2


def test_concurrent_twin_creations_only_commit_once(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'twins.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Tenant(id="tenant_demo", name="Demo"))
        db.add(User(id="owner", tenant_id="tenant_demo", username="twin-owner", password_hash="test"))
        db.commit()

    both_validated = Barrier(2)
    check_availability = agents._ensure_personal_twin_available

    def check_before_claim(db, tenant_id, user_id):
        check_availability(db, tenant_id, user_id)
        both_validated.wait(timeout=5)

    monkeypatch.setattr(agents, "_ensure_personal_twin_available", check_before_claim)

    def create(name):
        with Session(engine) as db:
            owner = db.get(User, "owner")
            try:
                return agents.create_agent(AgentProfileCreateRequest(
                    tenant_id="tenant_demo", name=name, personal_twin=True,
                ), db, owner)
            except HTTPException as exc:
                return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(create, ["Twin A", "Twin B"]))
    conflicts = [attempt for attempt in attempts if isinstance(attempt, HTTPException)]
    assert len(conflicts) == 1 and conflicts[0].status_code == 409
    with Session(engine) as db:
        assert len(db.exec(select(AgentProfile)).all()) == 1
        assert len(db.exec(select(PersonalTwinOwner)).all()) == 1
    engine.dispose()


def test_twin_sharing_grants_only_chat_and_can_be_revoked(db: Session):
    twin = create_twin(db)
    owner = db.get(User, "owner")
    reader = db.get(User, "reader")
    admin = db.get(User, "admin")
    sharing = TwinSharingRequest(tenant_id=twin.tenant_id, user_ids=[reader.id])
    with pytest.raises(HTTPException) as forbidden:
        agents.set_personal_twin_sharing(twin.id, sharing, db, admin)
    assert forbidden.value.status_code == 403
    row = db.get(AgentProfile, twin.id)
    row.metadata_json = {**row.metadata_json, "personal_twin_learning": {"sources": [
        {"kind": "feishu", "url": "https://example.feishu.cn/wiki/Abc12345", "title": "Private work"},
    ]}}
    db.add(row)
    db.commit()
    assert agents.set_personal_twin_sharing(twin.id, sharing, db, owner).metadata["shared_user_ids"] == [reader.id]

    chat = agents.list_chat_agents(twin.tenant_id, reader, db)
    assert [item.id for item in chat] == [twin.id]
    assert chat[0].metadata["directory_access"]["can_manage"] is False
    assert chat[0].metadata.get("personal_twin_learning") is None
    assert chat[0].persona_prompt is None
    assert not chat[0].resources
    assert not agents.list_agents(twin.tenant_id, db, reader)
    assert agents.use_chat_agent(twin.id, twin.tenant_id, reader, db).id == twin.id
    with pytest.raises(HTTPException):
        agents.get_agent(twin.id, twin.tenant_id, db, reader)

    context = SourceContext(twin.tenant_id, twin.id, user_id=reader.id)
    ref = LocalStaffSource(db).reference(context)
    assert LocalPep().authorize(LocalIdentity().from_user(reader), "staff", "use", ref).allowed
    composition = LocalStaffSource(db).resolve(context)
    assert composition.persona and "Lead with completed work" in composition.persona
    assert not composition.metadata
    assert not composition.capabilities and not composition.channels
    assert LocalSopSource(db).resolve(context, composition) == ()

    agents.set_personal_twin_sharing(twin.id, sharing.model_copy(update={"user_ids": []}), db, owner)
    with pytest.raises(HTTPException):
        agents.use_chat_agent(twin.id, twin.tenant_id, reader, db)
    assert not agents.list_chat_agents(twin.tenant_id, reader, db)


def test_twin_batches_more_than_four_documents_without_dropping_any(db: Session, monkeypatch):
    db.add(ModelConfig(
        tenant_id="tenant_demo", name="Default", model="test-model",
        api_key_encrypted="test", is_default=True,
    ))
    db.commit()
    sent = []

    class Model:
        def __init__(self, _config):
            pass

        def generate_json(self, _prompt, payload):
            sent.append(payload)
            return {"profile": {"focus": "Review handoffs"}, "workflows": [], "skills": []}

    monkeypatch.setattr(twin_learning, "LLMClient", Model)
    monkeypatch.setattr(twin_learning, "MATERIAL_BATCH_CHARACTERS", 100)
    files = [{"name": f"{i}.txt", "text": str(i) * 34} for i in range(6)]
    draft = agents.prepare_personal_twin(
        TwinLearningRequest(tenant_id="tenant_demo", files=files), None, db, db.get(User, "owner"),
    )
    assert len(sent) == 3
    assert sent[1]["draft_from_earlier_materials"]["profile"]["focus"] == "Review handoffs"
    pieces = [part for batch in sent for part in batch["work_materials"]]
    for file in files:
        assert "".join(part["text"] for part in pieces if part["title"] == file["name"]) == file["text"]
    assert [item.title for item in draft.sources] == [file["name"] for file in files]


def test_twin_cloud_worker_checks_selected_links_and_keeps_accepted_version(db: Session, monkeypatch):
    twin = create_twin(db)
    profile = (Path("fake-cli"), Path("owner-home"), "")
    calls = []
    queued = []
    link = "https://example.feishu.cn/wiki/Abc12345"
    row = db.get(AgentProfile, twin.id)
    row.metadata_json = {**row.metadata_json, "personal_twin_learning": {"sources": [
        {"kind": "local", "title": "notes.md"},
        {"kind": "feishu", "title": "Current guide", "url": link, "revision": "6"},
    ]}}
    db.add(row)
    db.commit()
    monkeypatch.setattr(twin_cloud, "engine", db.get_bind())
    monkeypatch.setattr(twin_cloud, "personal_cli", lambda _db, **kw: (calls.append(kw), profile)[1])
    monkeypatch.setattr(twin_cloud, "personal_feishu_identity", lambda *_: personal.PersonalFeishuIdentity("pid", "Owner"))
    monkeypatch.setattr(
        twin_cloud, "read_feishu_revision", lambda *args: (calls.append(args[-1]), "7")[1],
    )
    monkeypatch.setattr(twin_cloud, "enqueue_async_job", lambda _, run, *args: queued.append((run, args)))
    request = TwinCloudSyncRequest(tenant_id=twin.tenant_id, enabled=True)
    owner = db.get(User, "owner")
    agents.set_personal_twin_cloud_sync(twin.id, request, db, owner)

    scheduled = db.get(PersonalTwinCloudSync, twin.id)
    scheduled.next_check_at = utc_now()
    db.add(scheduled)
    db.commit()
    before = db.get(AgentProfile, twin.id).updated_at
    twin_cloud.enqueue_due_cloud_checks()
    twin_cloud.enqueue_due_cloud_checks()
    assert len(queued) == 1
    run, args = queued.pop()
    run(*args)
    db.expire_all()
    assert calls[-2:] == [
        {"tenant_id": twin.tenant_id, "user_id": owner.id, "agent_id": twin.id}, link,
    ]
    assert twin_cloud.cloud_sync_state(db, twin.id)["documents"][link]["revision"] == "7"
    assert db.get(AgentProfile, twin.id).updated_at == before
    assert db.get(AgentProfile, twin.id).metadata_json["personal_twin_learning"]["sources"][1]["revision"] == "6"

    scheduled = db.get(PersonalTwinCloudSync, twin.id)
    scheduled.next_check_at = utc_now()
    db.add(scheduled)
    db.commit()
    twin_cloud.enqueue_due_cloud_checks()
    run, args = queued.pop()
    monkeypatch.setattr(twin_cloud, "personal_feishu_identity", lambda *_: personal.PersonalFeishuIdentity("changed", "Other"))
    count = calls.count(link)
    run(*args)
    db.expire_all()
    assert twin_cloud.cloud_sync_state(db, twin.id)["needs_connection"]
    assert calls.count(link) == count
    agents.set_personal_twin_cloud_sync(twin.id, request.model_copy(update={"enabled": False}), db, owner)
    assert not twin_cloud.cloud_sync_state(db, twin.id)["enabled"]


def test_twin_cloud_worker_distills_changes_once_and_waits_for_review(db: Session, monkeypatch):
    twin = create_twin(db)
    owner = db.get(User, "owner")
    old_link = "https://example.feishu.cn/docx/Abc12345"
    new_link = "https://example.feishu.cn/wiki/Def12345"
    row = db.get(AgentProfile, twin.id)
    row.metadata_json = {**row.metadata_json, "personal_twin_learning": {
        "discover_feishu": True,
        "sources": [{"kind": "feishu", "title": "Old handoff", "url": old_link, "revision": "6"}],
    }}
    db.add(row)
    db.add(ModelConfig(
        tenant_id="tenant_demo", name="Default", model="test-model",
        api_key_encrypted="test", is_default=True,
    ))
    db.commit()
    revisions = {old_link: "7", new_link: "1"}
    calls = []
    queued = []
    monkeypatch.setattr(twin_cloud, "engine", db.get_bind())
    monkeypatch.setattr(twin_cloud, "personal_cli", lambda *_args, **_kw: (Path("lark"), Path("owner"), ""))
    monkeypatch.setattr(twin_cloud, "personal_feishu_identity",
                        lambda *_: personal.PersonalFeishuIdentity("pid", "Owner", True))
    monkeypatch.setattr(twin_cloud, "discover_recent_feishu_documents", lambda *_: list(revisions))
    monkeypatch.setattr(twin_cloud, "read_feishu_revision", lambda *args: revisions[args[-1]])
    monkeypatch.setattr(twin_cloud, "enqueue_async_job", lambda _, run, *args: queued.append((run, args)))

    def read(_db, *, tenant_id, user_id, agent_id, url):
        assert (tenant_id, user_id, agent_id) == (twin.tenant_id, owner.id, twin.id)
        calls.append(url)
        _, token = documents._document_url(url)
        return documents.FeishuDocument("Updated handoff", "Check risk before sending", url, token, revisions[url])

    class Model:
        def __init__(self, _config):
            pass

        def generate_json(self, _prompt, payload):
            assert payload["approved_work_profile"] == twin.persona_prompt
            return {"profile": {"focus": "Review risk before handoff"}, "workflows": [], "skills": []}

    monkeypatch.setattr(twin_learning, "read_feishu_document", read)
    monkeypatch.setattr(twin_learning, "LLMClient", Model)
    agents.set_personal_twin_cloud_sync(
        twin.id, TwinCloudSyncRequest(tenant_id=twin.tenant_id, enabled=True), db, owner,
    )

    def check_cloud():
        scheduled = db.get(PersonalTwinCloudSync, twin.id)
        scheduled.next_check_at = utc_now()
        db.add(scheduled)
        db.commit()
        twin_cloud.enqueue_due_cloud_checks()
        run, args = queued.pop()
        run(*args)
        db.expire_all()

    check_cloud()
    pending = twin_cloud.cloud_sync_state(db, twin.id)["learning_draft"]
    assert pending is not None
    assert pending["profile"]["focus"] == "Review risk before handoff"
    assert [source["url"] for source in pending["sources"]] == [old_link, new_link]
    assert db.get(AgentProfile, twin.id).persona_prompt == twin.persona_prompt
    check_cloud()
    assert calls == [old_link, new_link]

    updated = agents.sync_personal_twin(
        twin.id, TwinSyncRequest(tenant_id=twin.tenant_id, draft=TwinLearningDraft.model_validate(pending)),
        db, owner,
    )
    assert "Review risk before handoff" in updated.persona_prompt
    assert twin_cloud.cloud_sync_state(db, twin.id)["learning_draft"] is None


def test_personal_feishu_device_login_uses_only_the_requesting_users_home(db: Session, monkeypatch):
    monkeypatch.setattr(personal, "personal_cli", lambda _db, **kw: (Path("lark"), Path(kw["user_id"]), ""))
    seen = []

    def run(_binary, home, argv, **_options):
        seen.append((home.name, argv))
        if "--no-wait" in argv:
            return LarkCliResult(0, "", "", {"ok": True, "data": {
                "device_code": "proof", "verification_url": "https://accounts.feishu.cn/device",
            }})
        if "--device-code" in argv:
            assert home == Path("owner") and argv[3] == "proof"
            return LarkCliResult(0, "", "", {"ok": True})
        return LarkCliResult(0, "", "", {"appId": "app", "identities": {"user": {
            "available": True, "openId": "owner-feishu-id", "userName": "Owner",
        }}})

    monkeypatch.setattr(personal, "run_lark_cli", run)
    url = personal.start_feishu_login(db, "tenant_demo", "owner")
    with pytest.raises(LarkCliRunError):
        personal.finish_feishu_login(db, "tenant_demo", "reader")
    assert personal.finish_feishu_login(db, "tenant_demo", "owner").name == "Owner"
    assert url == "https://accounts.feishu.cn/device"
    assert {item[0] for item in seen} == {"owner"}


def test_feishu_discovery_searches_only_recent_personal_documents(monkeypatch):
    calls = []
    link = "https://example.feishu.cn/docx/Abc12345"

    def search(_binary, _home, args, **_options):
        calls.append(args)
        return LarkCliResult(0, "", "", {"ok": True, "data": {
            "has_more": len(calls) == 1, "page_token": "next",
            "results": [
                {"result_meta": {"url": link + "?from=search"}},
                {"result_meta": {"url": "https://example.org/docx/Abc12345"}},
            ],
        }})

    monkeypatch.setattr(documents, "run_lark_cli", search)
    assert documents.discover_recent_feishu_documents(Path("lark"), Path("owner"), "") == [link]
    assert "--created-by-me" in calls[0]
    assert calls[0][calls[0].index("--as") + 1] == "user"
    assert "--edited-since" in calls[0] and "--edited-until" in calls[0]
    assert calls[1] == [*calls[0], "--page-token", "next"]


def test_twin_learns_discovered_feishu_without_pasted_links(db: Session, monkeypatch):
    db.add(ModelConfig(
        tenant_id="tenant_demo", name="Default", model="test-model",
        api_key_encrypted="test", is_default=True,
    ))
    db.commit()
    owner = db.get(User, "owner")
    link = "https://example.feishu.cn/docx/Abc12345"
    sent = []
    profile = (Path("lark"), Path("owner-home"), "")
    monkeypatch.setattr(twin_learning, "personal_cli", lambda *_args, **_kw: profile)
    monkeypatch.setattr(twin_learning, "personal_feishu_identity",
                        lambda *_: personal.PersonalFeishuIdentity("owner-account", "Owner", True))
    monkeypatch.setattr(twin_learning, "discover_recent_feishu_documents", lambda *_: [link])

    def read(_db, *, tenant_id, user_id, agent_id, url):
        assert (tenant_id, user_id, agent_id, url) == ("tenant_demo", "owner", None, link)
        return documents.FeishuDocument("Learned handoff", "Check the next owner", link, "Abc12345", "7")

    class Model:
        def __init__(self, _config):
            pass

        def generate_json(self, _prompt, payload):
            sent.append(payload)
            return {"profile": {"focus": "Handoffs"}, "workflows": [], "skills": []}

    monkeypatch.setattr(twin_learning, "read_feishu_document", read)
    monkeypatch.setattr(twin_learning, "LLMClient", Model)
    request = TwinLearningRequest(tenant_id="tenant_demo", discover_feishu=True, auto_sync_cloud=True)
    draft = agents.prepare_personal_twin(request, None, db, owner)
    assert draft.discover_feishu and draft.auto_sync_cloud
    assert [source.url for source in draft.sources] == [link]
    assert sent[0]["work_materials"] == [{"title": "Learned handoff", "text": "Check the next owner"}]
    assert db.exec(select(AgentProfile)).all() == []

    monkeypatch.setattr(twin_learning, "personal_feishu_identity",
                        lambda *_: personal.PersonalFeishuIdentity("owner-account", "Owner"))
    with pytest.raises(HTTPException) as missing:
        agents.prepare_personal_twin(request, None, db, owner)
    assert missing.value.detail == "TWIN_FEISHU_DISCOVERY_REQUIRED"
    assert len(sent) == 1


def test_personal_feishu_setup_can_start_before_any_staff_or_channel_exists(db: Session, monkeypatch):
    owner = db.get(User, "owner")
    calls = []
    monkeypatch.setattr(personal, "ensure_lark_cli", lambda: Path("/cli"))
    monkeypatch.setattr(personal, "user_home_dir", lambda tenant_id, user_id: Path("/home", tenant_id, user_id))

    def setup(binary, home):
        calls.append((binary, home))
        return {
            "status": "pending_user",
            "verification_url": "https://open.feishu.cn/app/mock",
            "next_step": "Internal CLI detail",
        }

    monkeypatch.setattr(personal, "config_init_new_status", setup)
    with pytest.raises(HTTPException) as denied:
        agents.setup_personal_twin_feishu("another-tenant", owner)
    assert denied.value.status_code == 403
    assert not calls

    assert agents.setup_personal_twin_feishu(owner.tenant_id, owner) == {
        "status": "pending_user",
        "verification_url": "https://open.feishu.cn/app/mock",
    }
    assert calls == [(Path("/cli"), Path("/home/tenant_demo/owner"))]
    assert db.exec(select(AgentProfile)).all() == []


def test_personal_feishu_setup_reports_a_missing_cli_separately_from_authorization(db: Session, monkeypatch):
    def missing_cli():
        raise LarkCliProvisionError("private install stderr")

    monkeypatch.setattr(personal, "ensure_lark_cli", missing_cli)
    with pytest.raises(HTTPException) as error:
        agents.setup_personal_twin_feishu("tenant_demo", db.get(User, "owner"))
    assert error.value.detail["code"] == "LARK_CLI_NOT_INSTALLED"
    assert "本地工具路径" in error.value.detail["message"]
    assert "private install stderr" not in error.value.detail["message"]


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


def test_dingtalk_twin_creates_and_syncs_without_links_even_when_feishu_disabled(db: Session, monkeypatch):
    from types import SimpleNamespace
    from app.dingtalk_cli.documents import DingTalkDocument
    from app.dingtalk_cli.personal import DingTalkIdentity, DwsProfile

    owner = db.get(User, "owner")
    member = db.get(User, "reader")
    source = "https://alidocs.dingtalk.com/i/nodes/DingtalkFixture123"
    profile = DwsProfile(Path("dws"), Path("owner"))
    identity = DingTalkIdentity("dingtalk-owner-key", "org:owner", "Owner")
    revision = "v1"
    reads = []
    queued = []
    for module in (twin_learning, twin_cloud):
        monkeypatch.setattr(module, "personal_dws", lambda *_: profile)
        monkeypatch.setattr(module, "personal_dingtalk_identity", lambda *_: identity)
        monkeypatch.setattr(module, "discover_recent_dingtalk_documents", lambda *_: [source])

    def read(active, account, url):
        assert (active, account, url) == (profile, identity, source)
        reads.append(revision)
        return DingTalkDocument("Handoff", f"Read work steps {revision}", url, revision)

    class Model:
        def __init__(self, _config):
            pass

        def generate_json(self, _prompt, payload):
            assert payload["work_materials"][0]["text"] == f"Read work steps {revision}"
            return {"profile": {"focus": f"Work habits {revision}"}, "workflows": [], "skills": []}

    monkeypatch.setattr(twin_learning, "LLMClient", Model)
    monkeypatch.setattr(twin_learning, "read_dingtalk_document", read)
    monkeypatch.setattr(twin_cloud, "engine", db.get_bind())
    monkeypatch.setattr(twin_cloud, "read_dingtalk_revision", lambda *_: revision)
    monkeypatch.setattr(twin_cloud, "get_settings", lambda: SimpleNamespace(
        lark_cli_enabled=False, dingtalk_cli_enabled=True,
    ))
    monkeypatch.setattr(twin_cloud, "enqueue_async_job", lambda _, run, *args: queued.append((run, args)))
    db.add(ModelConfig(
        tenant_id="tenant_demo", name="Default", model="test-model",
        api_key_encrypted="test", is_default=True,
    ))
    db.commit()

    draft = agents.prepare_personal_twin(
        TwinLearningRequest(tenant_id="tenant_demo", cloud_provider="dingtalk", auto_sync_cloud=True),
        None, db, owner,
    )
    assert draft.cloud_provider == "dingtalk" and draft.auto_sync_cloud
    assert draft.sources[0].url == source and draft.sources[0].kind == "dingtalk"
    twin = agents.create_agent(AgentProfileCreateRequest(
        tenant_id="tenant_demo", name="Handoff notes", personal_twin=True,
        personal_twin_learning=draft,
    ), db, owner)

    with pytest.raises(HTTPException) as denied:
        agents.personal_twin_dingtalk("tenant_demo", twin.id, db, member)
    assert denied.value.status_code == 403

    def sync_due():
        row = db.get(PersonalTwinCloudSync, twin.id)
        row.next_check_at = utc_now()
        db.commit()
        twin_cloud.enqueue_due_cloud_checks()
        job, args = queued.pop()
        job(*args)
        db.expire_all()

    sync_due()
    assert reads == ["v1"]
    revision = "v2"
    sync_due()
    state = twin_cloud.cloud_sync_state(db, twin.id)
    pending = state["learning_draft"]
    assert pending["profile"]["focus"] == "Work habits v2"
    assert "v1" in db.get(AgentProfile, twin.id).persona_prompt
    sync_due()
    assert reads == ["v1", "v2"]
    applied = agents.sync_personal_twin(
        twin.id, TwinSyncRequest(tenant_id="tenant_demo", draft=TwinLearningDraft.model_validate(pending)),
        db, owner,
    )
    assert "v2" in applied.persona_prompt

    revision = "v3"
    monkeypatch.setattr(twin_cloud, "personal_dingtalk_identity", lambda *_: DingTalkIdentity(
        "other-account", "org:other", None,
    ))
    sync_due()
    assert twin_cloud.cloud_sync_state(db, twin.id)["needs_connection"]
    assert reads == ["v1", "v2"]
