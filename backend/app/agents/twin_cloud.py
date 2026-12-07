"""Refresh metadata for the Feishu documents a personal twin owner selected."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import update
from sqlmodel import Session, select

from app.agents.twin_learning import TWIN_LEARNING_KEY
from app.agents.twin_schema import TwinLearningDraft
from app.async_jobs import enqueue_async_job
from app.config import get_settings
from app.db import engine
from app.db.models import AgentProfile, PersonalTwinCloudSync, User, utc_now
from app.lark_cli.documents import personal_cli, read_feishu_revision
from app.lark_cli.personal import personal_feishu_identity
from app.lark_cli.runner import LarkCliRunError

CHECK_INTERVAL = timedelta(hours=1)
CHECK_LEASE = timedelta(minutes=15)


def cloud_account_key(
    db: Session, tenant_id: str, owner_id: str, draft: TwinLearningDraft, agent_id: str | None = None,
) -> str | None:
    if not draft.auto_sync_cloud or not any(source.url for source in draft.sources):
        return None
    return require_cloud_account(db, tenant_id, owner_id, agent_id)


def require_cloud_account(
    db: Session, tenant_id: str, owner_id: str, agent_id: str | None = None,
) -> str:
    try:
        profile = personal_cli(db, tenant_id=tenant_id, user_id=owner_id, agent_id=agent_id)
        identity = personal_feishu_identity(*profile)
    except LarkCliRunError as exc:
        raise HTTPException(422, {"code": exc.code, "message": exc.message}) from None
    if identity is None:
        raise HTTPException(422, "TWIN_FEISHU_CONNECTION_REQUIRED")
    return identity.key


def save_cloud_sync(db: Session, agent: AgentProfile, account_key: str | None) -> None:
    row = db.get(PersonalTwinCloudSync, agent.id)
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
    return {
        "enabled": row is not None,
        "checked_at": row.checked_at.isoformat() + "Z" if row and row.checked_at else None,
        "needs_connection": bool(row and row.needs_connection),
        "documents": row.documents_json if row else {},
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
        urls = [source["url"] for source in agent.metadata_json[TWIN_LEARNING_KEY]["sources"]
                if source.get("url")]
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
    needs_connection = not identity or identity.key != account_key
    records = previous
    if profile and not needs_connection:
        binary, home, secret = profile
        records = {}
        for url in urls:
            with Session(engine) as check:
                active = check.get(PersonalTwinCloudSync, agent_id)
                if active is None or active.next_check_at != lease:
                    return
            try:
                revision = read_feishu_revision(binary, home, secret, url)
                records[url] = {"revision": revision, "available": True}
            except (LarkCliRunError, ValueError):
                records[url] = {"revision": None, "available": False}

    with Session(engine) as db:
        checked_at = utc_now()
        db.exec(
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
        db.commit()
