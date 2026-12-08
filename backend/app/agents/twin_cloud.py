"""Track a personal twin's Feishu sources and prepare updates for the owner to review."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import update
from sqlmodel import Session, select

from app.agents.twin_learning import TWIN_LEARNING_KEY, learn_personal_twin
from app.agents.twin_schema import TwinLearningDraft, TwinLearningRequest
from app.async_jobs import enqueue_async_job
from app.config import get_settings
from app.db import engine
from app.db.models import AgentProfile, PersonalTwinCloudDraft, PersonalTwinCloudSync, User, utc_now
from app.lark_cli.documents import discover_recent_feishu_documents, personal_cli, read_feishu_revision
from app.lark_cli.personal import personal_feishu_identity
from app.lark_cli.runner import LarkCliRunError

CHECK_INTERVAL = timedelta(hours=1)
CHECK_LEASE = timedelta(minutes=15)


def cloud_account_key(
    db: Session, tenant_id: str, owner_id: str, draft: TwinLearningDraft, agent_id: str | None = None,
) -> str | None:
    if not draft.auto_sync_cloud or not any(source.url for source in draft.sources):
        return None
    return require_cloud_account(db, tenant_id, owner_id, agent_id, discover=draft.discover_feishu)


def require_cloud_account(
    db: Session, tenant_id: str, owner_id: str, agent_id: str | None = None,
    *, discover: bool = False,
) -> str:
    try:
        profile = personal_cli(db, tenant_id=tenant_id, user_id=owner_id, agent_id=agent_id)
        identity = personal_feishu_identity(*profile)
    except LarkCliRunError as exc:
        raise HTTPException(422, {"code": exc.code, "message": exc.message}) from None
    if identity is None:
        raise HTTPException(422, "TWIN_FEISHU_CONNECTION_REQUIRED")
    if discover and not identity.can_discover:
        raise HTTPException(422, "TWIN_FEISHU_DISCOVERY_REQUIRED")
    return identity.key


def save_cloud_sync(db: Session, agent: AgentProfile, account_key: str | None) -> None:
    row = db.get(PersonalTwinCloudSync, agent.id)
    pending = db.get(PersonalTwinCloudDraft, agent.id)
    if pending is not None:
        db.delete(pending)
    if account_key is None:
        if row is not None:
            db.delete(row)
        return
    now = utc_now()
    if row is None:
        row = PersonalTwinCloudSync(
            agent_id=agent.id, tenant_id=agent.tenant_id, account_key=account_key,
            next_check_at=now + CHECK_INTERVAL,
        )
    row.account_key = account_key
    row.next_check_at = now + CHECK_INTERVAL
    row.checked_at = now
    row.documents_json = {
        source["url"]: {"revision": source.get("revision"), "available": True}
        for source in agent.metadata_json[TWIN_LEARNING_KEY]["sources"] if source.get("url")
    }
    row.needs_connection = False
    db.add(row)


def cloud_sync_state(db: Session, agent_id: str) -> dict:
    row = db.get(PersonalTwinCloudSync, agent_id)
    pending = db.get(PersonalTwinCloudDraft, agent_id) if row else None
    agent = db.get(AgentProfile, agent_id) if pending else None
    current_draft = bool(
        pending and agent
        and pending.tenant_id == agent.tenant_id
        and pending.learning_json.get("based_on") == agent.updated_at.isoformat()
    )
    return {
        "enabled": row is not None,
        "checked_at": row.checked_at.isoformat() + "Z" if row and row.checked_at else None,
        "needs_connection": bool(row and row.needs_connection),
        "documents": row.documents_json if row else {},
        "learning_draft": pending.learning_json if pending and current_draft else None,
    }


def enqueue_due_cloud_checks() -> None:
    if not get_settings().lark_cli_enabled:
        return
    now = utc_now()
    lease = now + CHECK_LEASE
    with Session(engine) as db:
        due = db.exec(
            select(PersonalTwinCloudSync.agent_id)
            .join(AgentProfile, AgentProfile.id == PersonalTwinCloudSync.agent_id)
            .where(PersonalTwinCloudSync.next_check_at <= now, AgentProfile.status == "active")
            .order_by(PersonalTwinCloudSync.next_check_at)
            .limit(4)
        ).all()
        for agent_id in due:
            result = db.exec(
                update(PersonalTwinCloudSync)
                .where(
                    PersonalTwinCloudSync.agent_id == agent_id,
                    PersonalTwinCloudSync.next_check_at <= now,
                )
                .values(next_check_at=lease)
            )
            db.commit()
            if result.rowcount:
                enqueue_async_job("personal-twin.cloud-metadata", _refresh_cloud_metadata, agent_id, lease)


def _refresh_cloud_metadata(agent_id: str, lease: datetime) -> None:
    with Session(engine) as db:
        row = db.get(PersonalTwinCloudSync, agent_id)
        agent = db.get(AgentProfile, agent_id)
        if (row is None or row.next_check_at != lease or agent is None
                or agent.tenant_id != row.tenant_id or not agent.is_personal_twin
                or agent.status != "active"):
            return
        owner_id = agent.metadata_json.get("owner_user_id")
        owner = db.get(User, owner_id) if owner_id else None
        learning = agent.metadata_json[TWIN_LEARNING_KEY]
        approved_revisions = {
            source["url"]: source.get("revision")
            for source in learning["sources"] if source.get("url")
        }
        urls = list(approved_revisions)
        discover = learning.get("discover_feishu") is True
        locale = "en-US" if learning.get("locale") == "en-US" else "zh-CN"
        version = agent.updated_at.isoformat()
        pending = db.get(PersonalTwinCloudDraft, agent_id) if discover else None
        seen_revisions = approved_revisions
        if pending and pending.learning_json.get("based_on") == version:
            seen_revisions = {
                source["url"]: source.get("revision")
                for source in pending.learning_json.get("sources", []) if source.get("url")
            }
        account_key = row.account_key
        previous = row.documents_json
        tenant_id = row.tenant_id
        profile = None
        if owner and owner.tenant_id == tenant_id:
            try:
                profile = personal_cli(db, tenant_id=tenant_id, user_id=owner.id, agent_id=agent_id)
            except LarkCliRunError:
                pass
        db.rollback()
    identity = None
    if profile:
        try:
            identity = personal_feishu_identity(*profile)
        except LarkCliRunError:
            pass
    needs_connection = (
        not identity or identity.key != account_key or (discover and not identity.can_discover)
    )
    records = previous
    if profile and not needs_connection:
        binary, home, secret = profile
        if discover:
            try:
                found = discover_recent_feishu_documents(binary, home, secret)
                urls = list(dict.fromkeys([*found, *urls]))
            except LarkCliRunError as exc:
                needs_connection = exc.code == "TWIN_FEISHU_DISCOVERY_REQUIRED"
        records = {}
        for url in urls if not needs_connection else ():
            with Session(engine) as check:
                active = check.get(PersonalTwinCloudSync, agent_id)
                if active is None or active.next_check_at != lease:
                    return
            try:
                revision = read_feishu_revision(binary, home, secret, url)
                records[url] = {"revision": revision, "available": True}
            except (LarkCliRunError, ValueError):
                records[url] = {"revision": None, "available": False}

    proposal = None
    if discover and not needs_connection and owner_id:
        changed = {
            url: info["revision"] for url, info in records.items()
            if info["available"]
            and (
                url not in approved_revisions
                or (info["revision"] is not None and info["revision"] != approved_revisions[url])
            )
        }
        has_new_changes = any(
            url not in seen_revisions or seen_revisions[url] != revision
            for url, revision in changed.items()
        )
        if changed and has_new_changes:
            with Session(engine) as db:
                current = db.get(AgentProfile, agent_id)
                sync = db.get(PersonalTwinCloudSync, agent_id)
                if (
                    sync and sync.next_check_at == lease and current
                    and current.status == "active" and current.updated_at.isoformat() == version
                ):
                    try:
                        proposal = learn_personal_twin(
                            db, TwinLearningRequest(
                                tenant_id=tenant_id, discover_feishu=True,
                                auto_sync_cloud=True, locale=locale,
                            ),
                            owner_id, current, changed_feishu_urls=list(changed),
                        )
                    except HTTPException:
                        pass
    with Session(engine) as db:
        checked_at = utc_now()
        claimed = db.exec(
            update(PersonalTwinCloudSync)
            .where(
                PersonalTwinCloudSync.agent_id == agent_id,
                PersonalTwinCloudSync.next_check_at == lease,
            )
            .values(
                next_check_at=checked_at + CHECK_INTERVAL,
                checked_at=checked_at,
                documents_json=records,
                needs_connection=needs_connection,
            )
        )
        current = db.get(AgentProfile, agent_id)
        if (
            claimed.rowcount and proposal and current and current.status == "active"
            and current.updated_at.isoformat() == proposal.based_on
        ):
            db.merge(PersonalTwinCloudDraft(
                agent_id=agent_id, tenant_id=tenant_id,
                learning_json=proposal.model_dump(mode="json"),
            ))
        db.commit()
