from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from time import sleep
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import update
from staffdeck_harness.contracts.directory import DirectoryScope
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import Session, select

from app.agents.schema import (
    AgentModelsUpdateRequest,
    AgentAPICredentialCreateRequest,
    AgentAPICredentialCreated,
    AgentAPICredentialRead,
    AgentProfileCreateRequest,
    AgentProfileRead,
    AgentProfileUpdateRequest,
    AgentResourceBindingInput,
    AgentResourceImportRequest,
    AgentResourceBindingRead,
    AgentResourcesUpdateRequest,
    AgentScopeRead,
    AgentSkillRollbackRequest,
    AgentWorkRecordEventRead,
    AgentWorkRecordRead,
    AgentWorkRecordReplyStatsRead,
)
from app.agents.branching import (
    agent_private_metadata,
    binding_metadata_preserving_provenance,
    branch_versions,
    copy_overall_scope_to_agent,
    ensure_agent_skill_branch,
    ensure_knowledge_base_version,
    get_overall_agent,
    is_bound_resource_visible_for_agent,
    is_open_gallery_resource,
    promote_branch_to_overall,
    promote_knowledge_branch_to_overall,
    rollback_branch,
    sync_branch_from_overall,
    visible_skill_rows,
)
from app.agents.twin_cloud import cloud_account_key, cloud_sync_state, require_cloud_account, save_cloud_sync
from app.agents.twin_learning import TWIN_LEARNING_KEY, apply_twin_learning, learn_personal_twin
from app.agents.twin_schema import (
    TwinCloudSyncRequest, TwinLearningDraft, TwinLearningRequest, TwinSharingRequest, TwinSyncRequest,
)
from app.api.skills import validate_published_sop
from app.db import get_session
from app.db.models import (
    APIClient,
    APICredential,
    AgentModelBinding,
    AgentKnowledgeBranch,
    AgentProfile,
    AgentResourceBinding,
    AgentSkillBranch,
    AgentSkillBranchVersion,
    AgentUsage,
    ChannelBinding,
    ChannelBindingAgent,
    ChatSession,
    GeneralSkill,
    HumanHandoffRequest,
    KnowledgeBase,
    KnowledgeBucket,
    KnowledgeChunk,
    KnowledgeDocument,
    Message,
    ModelConfig,
    PersonalTwinOwner,
    ScheduledTask,
    Skill,
    TeamMember,
    Tool,
    utc_now,
    User,
)
from app.dingtalk_cli.personal import DingTalkCliError, connection_status, start_dingtalk_login
from app.public_api.auth import generate_api_key
from app.lark_cli.documents import personal_cli
from app.lark_cli.personal import (
    finish_feishu_login, personal_feishu_identity, setup_personal_feishu, start_feishu_login,
)
from app.lark_cli.runner import LarkCliRunError
from app.public_api.credential_profiles import (
    AGENT_KEY_ALLOWED_SCOPES,
    agent_access_for_scopes,
    scopes_for_agent_access,
)
from app.security.auth import get_current_user
from app.security.permissions import agent_owned_by_user as _agent_owned_by_user
from app.security.permissions import is_admin_user as _is_admin_user
from app.security.permissions import personal_twin_shared_with
from app.security.tenant import ensure_tenant
from app.session.cleanup import (
    purge_chat_session_records,
    remove_chat_session_workspace,
)

IMPORT_LOCK_RETRY_ATTEMPTS = 2
IMPORT_LOCK_RETRY_DELAY_SECONDS = 0.5

enterprise_router = APIRouter(prefix="/api/enterprise/agents", tags=["enterprise:agents"])
chat_router = APIRouter(prefix="/api/chat/agents", tags=["chat:agents"])
scope_router = APIRouter(prefix="/api/enterprise/agent-scope", tags=["enterprise:agent-scope"])

STAFFDECK_AGENT_API_CLIENT_NAME = "StaffDeck 员工 API 密钥"


@scope_router.get("", response_model=AgentScopeRead)
def get_agent_scope(
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    request: Request = None,
) -> AgentScopeRead:
    ensure_tenant(db, tenant_id)
    _ensure_request_tenant(tenant_id, current_user)
    return AgentScopeRead(tenant_id=tenant_id, agents=list_agents(tenant_id, db, current_user, request))


@enterprise_router.get("", response_model=list[AgentProfileRead])
def list_agents(
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    request: Request = None,
    scope: DirectoryScope = 'visible',
) -> list[AgentProfileRead]:
    from staffdeck_harness.runtime.directory import employee_directory
    return employee_directory(db, tenant_id, current_user, scope=scope,
        authorization=request.headers.get('authorization', '') if request else '',
        summary=bool(request and request.query_params.get('view') == 'summary'))


@chat_router.get('/{agent_id}/avatar/{digest}')
def get_employee_avatar(agent_id: str, digest: str, tenant_id: str, request: Request,
                        db: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    from fastapi.responses import Response
    from staffdeck_harness.runtime.avatar_assets import read, realm
    from staffdeck_harness.runtime.staff_directory import staff_profile
    from app.security.module_policy import require_resource
    _ensure_request_tenant(tenant_id, current_user)
    profile = staff_profile(db, tenant_id, agent_id, user=current_user)
    require_resource(current_user, profile.ref, 'view', module='staff.avatar')
    value = read(tenant_id, agent_id, digest, namespace=realm(db))
    if value is None:
        # A worker restart/eviction must not break an already-open directory.
        # Refill through the selected source, never through a local shadow table.
        from staffdeck_harness.runtime.directory import employee_directory
        employee_directory(db, tenant_id, current_user, summary=True,
            authorization=request.headers.get('authorization', ''))
        value = read(tenant_id, agent_id, digest, namespace=realm(db))
    if value is None:
        raise HTTPException(404, 'Avatar not found in current employee directory')
    headers = {'ETag':'"'+digest+'"', 'Cache-Control':'private, max-age=60', 'X-Content-Type-Options':'nosniff', 'Vary':'Authorization'}
    if request.headers.get('if-none-match') == headers['ETag']:
        return Response(status_code=304, headers=headers)
    return Response(value[0], media_type=value[1], headers=headers)


def _directory_alias(scope):
    def endpoint(tenant_id: str = Query(...), request: Request = None,
                 db: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
        return list_agents(tenant_id, db, current_user, request, scope)
    return endpoint


from staffdeck_harness.contracts.directory import DIRECTORY_ALIASES
for _path, _scope in DIRECTORY_ALIASES.items():
    enterprise_router.add_api_route(_path.removeprefix('/api/enterprise/agents'), _directory_alias(_scope),
        methods=['GET'], response_model=list[AgentProfileRead], name='employee_directory_' + _scope)


@enterprise_router.post("", response_model=AgentProfileRead)
def create_agent(
    request: AgentProfileCreateRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentProfileRead:
    ensure_tenant(db, request.tenant_id)
    user = current_user
    _ensure_request_tenant(request.tenant_id, user)
    if request.personal_twin and request.is_overall:
        raise HTTPException(400, "个人分身不能作为开放广场")
    if request.personal_twin:
        _ensure_personal_twin_available(db, request.tenant_id, user.id)
    if request.personal_twin_learning and (
        not request.personal_twin or request.personal_twin_learning.based_on is not None
    ):
        raise HTTPException(422, "PERSONAL_TWIN_CREATION_REQUIRED")
    if request.is_overall and not _is_admin_user(user):
        raise HTTPException(status_code=403, detail="Only administrator can create overall agent")
    name = str(request.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Agent name cannot be empty")
    existing = db.exec(
        select(AgentProfile).where(
            AgentProfile.tenant_id == request.tenant_id, AgentProfile.name == name
        )
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="已存在同名数字员工，请换一个名称")
    metadata = _metadata_with_creator(request.metadata, user)
    metadata.pop("personal_twin", None)
    metadata.pop(TWIN_LEARNING_KEY, None)
    if request.personal_twin:
        metadata = _personal_twin_metadata(metadata)
    cloud_key = cloud_account_key(
        db, request.tenant_id, user.id, request.personal_twin_learning,
    ) if request.personal_twin_learning else None
    row = AgentProfile(
        tenant_id=request.tenant_id,
        name=name,
        description=request.description,
        persona_prompt=(
            request.description if request.personal_twin and request.persona_prompt is None
            else request.persona_prompt
        ),
        is_overall=request.is_overall,
        status="active",
        harness_max_actions=request.harness_max_actions,
        metadata_json=metadata,
    )
    if request.personal_twin:
        _claim_personal_twin(db, row, user.id)
    db.add(row)
    db.flush()
    if not row.is_overall:
        copy_from_agent_id = request.copy_from_agent_id
        if request.personal_twin or request.source_mode == "blank":
            pass
        elif copy_from_agent_id:
            source_agent = _get_agent(db, request.tenant_id, copy_from_agent_id)
            _ensure_can_copy_from_agent(source_agent, user)
            if not row.persona_prompt:
                row.persona_prompt = source_agent.persona_prompt
            _copy_agent_scope_from_source(db, request.tenant_id, source_agent, row)
        else:
            overall = get_overall_agent(db, request.tenant_id)
            if overall and not row.persona_prompt:
                row.persona_prompt = overall.persona_prompt
            copy_overall_scope_to_agent(db, request.tenant_id, row)
            if overall:
                _copy_agent_models_from_source(db, request.tenant_id, overall, row)
    if request.personal_twin_learning:
        _apply_reviewed_twin_learning(db, row, request.personal_twin_learning)
        save_cloud_sync(db, row, cloud_key)
    db.commit()
    db.refresh(row)
    return agent_read(row, _bindings_by_agent(db, request.tenant_id).get(row.id, []))


@enterprise_router.post("/personal-twin/prepare", response_model=TwinLearningDraft)
def prepare_personal_twin(
    request: TwinLearningRequest,
    agent_id: str | None = Query(default=None, min_length=1),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> TwinLearningDraft:
    _ensure_request_tenant(request.tenant_id, current_user)
    if not agent_id:
        _ensure_personal_twin_available(db, request.tenant_id, current_user.id)
    row = _manageable_personal_twin(db, request.tenant_id, agent_id, current_user) if agent_id else None
    return learn_personal_twin(db, request, current_user.id, row)


@enterprise_router.get("/personal-twin/feishu")
def personal_twin_feishu(
    tenant_id: str = Query(...),
    agent_id: str | None = Query(default=None),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict:
    _ensure_request_tenant(tenant_id, current_user)
    if agent_id:
        _manageable_personal_twin(db, tenant_id, agent_id, current_user)
    cloud = cloud_sync_state(db, agent_id) if agent_id else None
    try:
        profile = personal_cli(db, tenant_id=tenant_id, user_id=current_user.id, agent_id=agent_id)
        identity = personal_feishu_identity(*profile)
    except LarkCliRunError as exc:
        return {
            "connected": False, "can_connect": False, "code": exc.code,
            "message": exc.message, "cloud": cloud,
        }
    return {
        "connected": identity is not None,
        "name": identity.name if identity else None,
        "can_discover": bool(identity and identity.can_discover),
        "can_connect": True,
        "cloud": cloud,
    }


@enterprise_router.post("/personal-twin/feishu/connect")
def connect_personal_twin_feishu(
    tenant_id: str = Query(...),
    discover_documents: bool = Query(default=False),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    _ensure_request_tenant(tenant_id, current_user)
    try:
        return {"verification_url": start_feishu_login(
            db, tenant_id, current_user.id, discover_documents=discover_documents,
        )}
    except LarkCliRunError as exc:
        raise HTTPException(422, {"code": exc.code, "message": exc.message}) from None


@enterprise_router.post("/personal-twin/feishu/setup")
def setup_personal_twin_feishu(
    tenant_id: str = Query(...),
    current_user: User = Depends(get_current_user),
) -> dict[str, str | None]:
    _ensure_request_tenant(tenant_id, current_user)
    try:
        return setup_personal_feishu(tenant_id, current_user.id)
    except LarkCliRunError as exc:
        raise HTTPException(422, {"code": exc.code, "message": exc.message}) from None


@enterprise_router.post("/personal-twin/feishu/confirm")
def confirm_personal_twin_feishu(
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict:
    _ensure_request_tenant(tenant_id, current_user)
    try:
        identity = finish_feishu_login(db, tenant_id, current_user.id)
    except LarkCliRunError as exc:
        raise HTTPException(422, {"code": exc.code, "message": exc.message}) from None
    return {
        "connected": True, "can_connect": True, "name": identity.name,
        "can_discover": identity.can_discover,
    }


@enterprise_router.get("/personal-twin/dingtalk")
@enterprise_router.post("/personal-twin/dingtalk/confirm")
def personal_twin_dingtalk(
    tenant_id: str = Query(...),
    agent_id: str | None = Query(default=None),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    request: Request = None,
) -> dict:
    _ensure_request_tenant(tenant_id, current_user)
    if agent_id:
        _manageable_personal_twin(db, tenant_id, agent_id, current_user)
    return {
        **connection_status(tenant_id, current_user.id, confirm=request is not None and request.method == "POST"),
        "cloud": cloud_sync_state(db, agent_id) if agent_id else None,
    }


@enterprise_router.post("/personal-twin/dingtalk/connect")
def connect_personal_twin_dingtalk(
    tenant_id: str = Query(...),
    current_user: User = Depends(get_current_user),
) -> dict:
    _ensure_request_tenant(tenant_id, current_user)
    try:
        return start_dingtalk_login(tenant_id, current_user.id)
    except DingTalkCliError as exc:
        raise HTTPException(422, exc.detail()) from None


@enterprise_router.get("/{agent_id}", response_model=AgentProfileRead)
def get_agent(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentProfileRead:
    row = _get_agent(db, tenant_id, agent_id)
    _ensure_can_access_agent(row, current_user)
    return agent_read(row, _bindings_by_agent(db, tenant_id).get(row.id, []))


@enterprise_router.get(
    "/{agent_id}/api-credentials",
    response_model=list[AgentAPICredentialRead],
)
def list_agent_api_credentials(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[AgentAPICredentialRead]:
    agent = _credential_agent(db, tenant_id, agent_id, current_user)
    rows = db.exec(
        select(APICredential)
        .where(
            APICredential.tenant_id == tenant_id,
            APICredential.agent_id == agent_id,
        )
        .order_by(APICredential.created_at.desc())
    ).all()
    return [_agent_api_credential_read(row) for row in rows]


@enterprise_router.post(
    "/{agent_id}/api-credentials",
    response_model=AgentAPICredentialCreated,
)
def create_agent_api_credential(
    agent_id: str,
    request: AgentAPICredentialCreateRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentAPICredentialCreated:
    agent = _credential_agent(db, request.tenant_id, agent_id, current_user)
    if agent.is_overall:
        raise HTTPException(status_code=400, detail="Open gallery cannot own an employee API key")
    client = _ensure_staffdeck_agent_api_client(db, request.tenant_id, current_user)
    token, prefix, digest = generate_api_key()
    row = APICredential(
        tenant_id=request.tenant_id,
        client_id=client.id,
        agent_id=agent_id,
        name=request.name.strip(),
        key_prefix=prefix,
        key_digest=digest,
        scopes_json=scopes_for_agent_access(request.access),
        expires_at=request.expires_at,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return AgentAPICredentialCreated(
        **_agent_api_credential_read(row).model_dump(),
        api_key=token,
    )


@enterprise_router.post(
    "/{agent_id}/api-credentials/{credential_id}/rotate",
    response_model=AgentAPICredentialCreated,
)
def rotate_agent_api_credential(
    agent_id: str,
    credential_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentAPICredentialCreated:
    agent = _credential_agent(db, tenant_id, agent_id, current_user)
    row = _get_agent_api_credential(db, tenant_id, agent_id, credential_id)
    token, prefix, digest = generate_api_key()
    row.key_prefix = prefix
    row.key_digest = digest
    row.status = "active"
    row.revoked_at = None
    row.updated_at = utc_now()
    db.add(row)
    db.commit()
    db.refresh(row)
    return AgentAPICredentialCreated(
        **_agent_api_credential_read(row).model_dump(),
        api_key=token,
    )


@enterprise_router.post(
    "/{agent_id}/api-credentials/{credential_id}/revoke",
    response_model=AgentAPICredentialRead,
)
def revoke_agent_api_credential(
    agent_id: str,
    credential_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentAPICredentialRead:
    agent = _credential_agent(db, tenant_id, agent_id, current_user)
    row = _get_agent_api_credential(db, tenant_id, agent_id, credential_id)
    row.status = "revoked"
    row.revoked_at = utc_now()
    row.updated_at = utc_now()
    db.add(row)
    db.commit()
    db.refresh(row)
    return _agent_api_credential_read(row)


@enterprise_router.get("/{agent_id}/work-record", response_model=AgentWorkRecordRead)
def get_agent_work_record(
    agent_id: str,
    tenant_id: str = Query(...),
    timezone: str = Query("Asia/Shanghai"),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    request: Request = None,
) -> AgentWorkRecordRead:
    from staffdeck_harness.modules.registry import peek_registry
    from staffdeck_harness.runtime.staff_directory import staff_profile, directory_context
    from staffdeck_harness.composition.sources import resolve_source
    from staffdeck_harness.contracts.manifest import SlotName
    from staffdeck_harness.composition.local_sources import LocalStaffSource
    from staffdeck_harness.contracts.staff import StaffResourceAssignment
    _ensure_request_tenant(tenant_id, current_user)
    registry = db.info.get("staffdeck_registry") or peek_registry()
    if registry is None:
        agent = _get_agent(db, tenant_id, agent_id)
        _ensure_can_access_agent(agent, current_user)
    else:
        staff_profile(db, tenant_id, agent_id, user=current_user, action="view")
    try:
        local_timezone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid timezone") from exc

    now = utc_now()
    reply_rows = db.exec(
        select(Message)
        .join(ChatSession, Message.session_id == ChatSession.id)
        .where(
            Message.tenant_id == tenant_id,
            Message.role == "assistant",
            ChatSession.tenant_id == tenant_id,
            ChatSession.agent_id == agent_id,
            ChatSession.user_id == current_user.id,
        )
        .order_by(Message.created_at.asc())
    ).all()
    by_day: dict[str, int] = {}
    events = [
        AgentWorkRecordEventRead(
            id=f"{message.id}:reply",
            kind="chat",
            phase="reply",
            timestamp=_iso_utc(message.created_at),
            label="对话回复",
        )
        for message in reply_rows
    ]
    for message in reply_rows:
        day = _as_utc(message.created_at).astimezone(local_timezone).date().isoformat()
        by_day[day] = by_day.get(day, 0) + 1

    source = resolve_source(registry, SlotName.STAFF_SOURCE, db) if registry else LocalStaffSource(db)
    timeline = getattr(source, "resource_timeline", None)
    if not callable(timeline):
        raise HTTPException(503, "当前员工来源尚不支持资源工作记录")
    from staffdeck_harness.contracts.errors import ModuleSdkError, PermissionDenied
    try:
        rows = timeline(directory_context(db, tenant_id, agent_id, user=current_user),
                        authorization=request.headers.get("authorization", "") if request else "")
        for row in rows:
            if (not isinstance(row, StaffResourceAssignment)
                    or (row.tenant_id, row.staff_id) != (tenant_id, agent_id)
                    or not isinstance(row.timestamp, datetime)
                    or row.kind not in {"sop", "skill", "knowledge", "tool"}):
                raise HTTPException(503, "员工工作记录来源返回了不匹配的数据")
            events.append(AgentWorkRecordEventRead(id=row.id, kind=row.kind, phase="assigned",
                timestamp=_iso_utc(row.timestamp), label=row.label))
    except ModuleSdkError as exc:
        raise HTTPException(403 if isinstance(exc, PermissionDenied) else 503, exc.message) from exc
    events.extend(_agent_scheduled_task_timeline_events(db, tenant_id, agent_id, current_user))
    events.sort(key=lambda item: (item.timestamp, item.id))
    today = _as_utc(now).astimezone(local_timezone).date().isoformat()
    return AgentWorkRecordRead(
        agent_id=agent_id,
        timezone=timezone,
        generated_at=_iso_utc(now),
        reply_stats=AgentWorkRecordReplyStatsRead(
            total=len(reply_rows),
            today=by_day.get(today, 0),
            by_day=dict(sorted(by_day.items())),
        ),
        events=events,
    )


@enterprise_router.put("/{agent_id}", response_model=AgentProfileRead)
def update_agent(
    agent_id: str,
    request: AgentProfileUpdateRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentProfileRead:
    row = _get_agent(db, request.tenant_id, agent_id)
    user = current_user
    _ensure_can_manage_agent(row, user)
    personal_twin = row.is_personal_twin
    twin_shares = (row.metadata_json or {}).get("shared_user_ids") or []
    if request.name is not None:
        name = request.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Agent name cannot be empty")
        conflict = db.exec(
            select(AgentProfile).where(
                AgentProfile.tenant_id == request.tenant_id,
                AgentProfile.name == name,
                AgentProfile.id != row.id,
            )
        ).first()
        if conflict:
            raise HTTPException(status_code=409, detail="已存在同名数字员工，请换一个名称")
        row.name = name
    if request.description is not None:
        row.description = request.description
    if request.persona_prompt is not None:
        row.persona_prompt = request.persona_prompt
    if request.status is not None:
        row.status = request.status
    if request.harness_max_actions is not None:
        row.harness_max_actions = request.harness_max_actions
    if request.metadata is not None:
        from staffdeck_harness.contracts.directory import without_directory_projection
        incoming = dict(request.metadata)
        incoming.pop(TWIN_LEARNING_KEY, None)
        if personal_twin and TWIN_LEARNING_KEY in (row.metadata_json or {}):
            incoming[TWIN_LEARNING_KEY] = row.metadata_json[TWIN_LEARNING_KEY]
        if incoming.get('directory_summary') and 'avatar_image' not in incoming and (row.metadata_json or {}).get('avatar_image'):
            incoming['avatar_image'] = row.metadata_json['avatar_image']
        row.metadata_json = _metadata_preserving_creator(
            row.metadata_json or {}, without_directory_projection(incoming), user
        )
        if personal_twin:
            row.metadata_json = _personal_twin_metadata(row.metadata_json, twin_shares)
        else:
            row.metadata_json.pop("personal_twin", None)
    row.updated_at = utc_now()
    db.add(row)
    if request.metadata is not None and "module_bindings" in request.metadata:
        _validate_module_composition(db, request.tenant_id, row.id)
    db.commit()
    db.refresh(row)
    return agent_read(row, _bindings_by_agent(db, request.tenant_id).get(row.id, []))


@enterprise_router.put("/{agent_id}/personal-twin/sync", response_model=AgentProfileRead)
def sync_personal_twin(
    agent_id: str,
    request: TwinSyncRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentProfileRead:
    row = _manageable_personal_twin(db, request.tenant_id, agent_id, current_user)
    if request.draft.based_on != row.updated_at.isoformat():
        raise HTTPException(409, "PERSONAL_TWIN_CHANGED")
    cloud_key = cloud_account_key(db, row.tenant_id, current_user.id, request.draft, row.id)
    result = db.exec(
        update(AgentProfile)
        .where(
            AgentProfile.id == row.id,
            AgentProfile.tenant_id == row.tenant_id,
            AgentProfile.updated_at == row.updated_at,
        )
        .values(updated_at=utc_now())
    )
    if result.rowcount == 0:
        raise HTTPException(409, "PERSONAL_TWIN_CHANGED")
    _apply_reviewed_twin_learning(db, row, request.draft)
    save_cloud_sync(db, row, cloud_key)
    db.commit()
    db.refresh(row)
    return agent_read(row, _bindings_by_agent(db, request.tenant_id).get(row.id, []))


@enterprise_router.put("/{agent_id}/personal-twin/sharing", response_model=AgentProfileRead)
def set_personal_twin_sharing(
    agent_id: str,
    request: TwinSharingRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentProfileRead:
    from app.security.module_policy import require_resource
    from staffdeck_harness.composition.projection import agent_ref

    row = _manageable_personal_twin(db, request.tenant_id, agent_id, current_user)
    require_resource(current_user, agent_ref(row), "share", module="staff")
    ids = set(request.user_ids) - {current_user.id}
    if ids:
        allowed = db.exec(select(User.id).where(
            User.tenant_id == request.tenant_id, User.source == "web", User.id.in_(ids),
        )).all()
        if set(allowed) != ids:
            raise HTTPException(422, "TWIN_SHARE_USER_UNAVAILABLE")
    row.metadata_json = _personal_twin_metadata(dict(row.metadata_json or {}), sorted(ids))
    row.updated_at = utc_now()
    db.add(row)
    db.commit()
    db.refresh(row)
    return agent_read(row, _bindings_by_agent(db, request.tenant_id).get(row.id, []))


@enterprise_router.put("/{agent_id}/personal-twin/cloud")
def set_personal_twin_cloud_sync(
    agent_id: str,
    request: TwinCloudSyncRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict:
    row = _manageable_personal_twin(db, request.tenant_id, agent_id, current_user)
    learning = dict((row.metadata_json or {}).get(TWIN_LEARNING_KEY) or {})
    account_key = None
    if request.enabled:
        if not any(source.get("url") for source in learning.get("sources", [])):
            raise HTTPException(422, "TWIN_CLOUD_SOURCES_REQUIRED")
        account_key = require_cloud_account(
            db, request.tenant_id, current_user.id, agent_id,
            provider="dingtalk" if learning.get("cloud_provider") == "dingtalk" else "feishu",
            discover=learning.get("discover_feishu") is True,
        )
    learning["auto_sync_cloud"] = request.enabled
    row.metadata_json = {**(row.metadata_json or {}), TWIN_LEARNING_KEY: learning}
    row.updated_at = utc_now()
    db.add(row)
    save_cloud_sync(db, row, account_key)
    db.commit()
    return cloud_sync_state(db, agent_id)


def _manageable_personal_twin(
    db: Session, tenant_id: str, agent_id: str, user: User,
) -> AgentProfile:
    row = _get_agent(db, tenant_id, agent_id)
    _ensure_can_manage_agent(row, user)
    if not row.is_personal_twin:
        raise HTTPException(404, "PERSONAL_TWIN_REQUIRED")
    return row


def _ensure_personal_twin_available(db: Session, tenant_id: str, user_id: str) -> None:
    # The directory may still contain twins created before the one-per-owner rule.
    existing = db.exec(
        select(AgentProfile)
        .where(
            AgentProfile.tenant_id == tenant_id,
            AgentProfile.metadata_json["personal_twin"].as_boolean().is_(True),
            AgentProfile.metadata_json["owner_user_id"].as_string() == user_id,
        )
        .order_by((AgentProfile.status == "active").desc(), AgentProfile.created_at, AgentProfile.id)
    ).first()
    if existing:
        raise HTTPException(409, detail={
            "code": "PERSONAL_TWIN_ALREADY_EXISTS",
            "message": "每个账号只能创建一个个人分身。",
            "agent_id": existing.id,
        })


def _claim_personal_twin(db: Session, row: AgentProfile, user_id: str) -> None:
    db.add(PersonalTwinOwner(tenant_id=row.tenant_id, user_id=user_id, agent_id=row.id))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        _ensure_personal_twin_available(db, row.tenant_id, user_id)
        raise


def _apply_reviewed_twin_learning(db: Session, row: AgentProfile, draft: TwinLearningDraft) -> None:
    for sop_id in apply_twin_learning(db, row, draft):
        validate_published_sop(db, row.tenant_id, row.id, sop_id)


@enterprise_router.post("/{agent_id}/gallery:unpublish", response_model=AgentProfileRead)
def unpublish_agent_from_gallery(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentProfileRead:
    """Remove an employee from the open gallery without deleting the employee itself."""
    _ensure_admin_user(tenant_id, current_user)
    row = _get_agent(db, tenant_id, agent_id)
    if row.is_overall:
        raise HTTPException(status_code=400, detail="Overall agent cannot be unpublished")

    metadata = dict(row.metadata_json or {})
    if metadata.get("published_to_gallery") is not True:
        return agent_read(row, _bindings_by_agent(db, tenant_id).get(row.id, []))

    now = utc_now()
    metadata["published_to_gallery"] = False
    metadata["gallery_unpublished_at"] = now.isoformat()
    metadata["gallery_unpublished_by"] = current_user.username
    metadata.pop("gallery_published_at", None)
    metadata.pop("gallery_published_by", None)
    row.metadata_json = metadata
    row.updated_at = now
    db.add(row)
    db.commit()
    db.refresh(row)
    return agent_read(row, _bindings_by_agent(db, tenant_id).get(row.id, []))


@enterprise_router.delete("/{agent_id}")
def delete_agent(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    row = _get_agent(db, tenant_id, agent_id)
    _ensure_can_manage_agent(row, current_user)
    if row.is_overall:
        raise HTTPException(status_code=400, detail="Overall agent cannot be deleted")
    if row.is_personal_twin:
        save_cloud_sync(db, row, None)
    if row.is_personal_twin:
        ownership = db.get(PersonalTwinOwner, (tenant_id, current_user.id))
        if ownership is not None and ownership.agent_id == row.id:
            db.delete(ownership)
    bindings = db.exec(
        select(AgentResourceBinding).where(AgentResourceBinding.agent_id == row.id)
    ).all()
    for binding in bindings:
        db.delete(binding)
    # 渠道挂载同步清理:否则孤儿挂载行会让 /员工 列出已删除员工的裸 ID,
    # 甚至可被 /切换 路由到。默认挂载被删时把首个剩余挂载提升为默认并同步
    # binding.agent_id,保持存量绑定回退路径有效。会话指针无需处理:
    # resolve_current_agent 发现指针不在挂载集会自动重置默认。
    channel_mounts = db.exec(
        select(ChannelBindingAgent).where(ChannelBindingAgent.agent_id == row.id)
    ).all()
    affected_binding_ids = {mount.binding_id for mount in channel_mounts}
    for mount in channel_mounts:
        db.delete(mount)
    for binding_id in affected_binding_ids:
        channel_binding = db.get(ChannelBinding, binding_id)
        if not channel_binding or channel_binding.agent_id != row.id:
            continue
        remaining = db.exec(
            select(ChannelBindingAgent)
            .where(ChannelBindingAgent.binding_id == binding_id)
            .order_by(ChannelBindingAgent.sort_order, ChannelBindingAgent.created_at)
        ).first()
        if remaining:
            remaining.is_default = True
            channel_binding.agent_id = remaining.agent_id
            channel_binding.updated_at = utc_now()
            db.add(remaining)
            db.add(channel_binding)
    # 会话级联清理:员工删除后其会话若保留,新消息会由租户默认 persona 静默接管,
    # 与删除团队一致,直接清空其全部会话(消息/事件/反馈/Harness 记录与工作区)。
    sessions = db.exec(
        select(ChatSession).where(
            ChatSession.tenant_id == tenant_id, ChatSession.agent_id == row.id
        )
    ).all()
    workspace_keys = [(session.tenant_id, session.id) for session in sessions]
    for session in sessions:
        purge_chat_session_records(db, session)
    # 团队成员关系同步清理,避免花名册/TL 会话悬挂在已删除员工上。
    memberships = db.exec(select(TeamMember).where(TeamMember.agent_id == row.id)).all()
    for membership in memberships:
        db.delete(membership)
    # 定时任务立即暂停,而不是等到下次触发才失败。
    scheduled_tasks = db.exec(
        select(ScheduledTask).where(
            ScheduledTask.tenant_id == tenant_id,
            ScheduledTask.agent_id == row.id,
            ScheduledTask.status == "active",
        )
    ).all()
    for task in scheduled_tasks:
        task.status = "paused"
        task.next_run_at = None
        task.updated_at = utc_now()
        db.add(task)
    # 待处理人工转接直接取消,避免悬挂在已删员工的收件箱里。
    pending_handoffs = db.exec(
        select(HumanHandoffRequest).where(
            HumanHandoffRequest.tenant_id == tenant_id,
            HumanHandoffRequest.agent_id == row.id,
            HumanHandoffRequest.status == "pending",
        )
    ).all()
    for handoff in pending_handoffs:
        handoff.status = "cancelled"
        handoff.updated_at = utc_now()
        db.add(handoff)
    db.delete(row)
    db.commit()
    for session_tenant_id, session_id in workspace_keys:
        remove_chat_session_workspace(tenant_id=session_tenant_id, session_id=session_id, db=db)
    return {"status": "deleted"}


@enterprise_router.get("/{agent_id}/resources", response_model=list[AgentResourceBindingRead])
def get_agent_resources(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[AgentResourceBindingRead]:
    _ensure_can_access_agent(_get_agent(db, tenant_id, agent_id), current_user)
    rows = db.exec(
        select(AgentResourceBinding)
        .where(
            AgentResourceBinding.tenant_id == tenant_id, AgentResourceBinding.agent_id == agent_id
        )
        .order_by(AgentResourceBinding.resource_type, AgentResourceBinding.created_at)
    ).all()
    return [binding_read(row) for row in rows]


@enterprise_router.put("/{agent_id}/resources", response_model=list[AgentResourceBindingRead])
def update_agent_resources(
    agent_id: str,
    request: AgentResourcesUpdateRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[AgentResourceBindingRead]:
    agent = _get_agent(db, request.tenant_id, agent_id)
    _ensure_can_manage_agent(agent, current_user)
    if agent.is_overall:
        raise HTTPException(status_code=400, detail="Overall agent uses the global resource pool")
    existing = db.exec(
        select(AgentResourceBinding).where(
            AgentResourceBinding.tenant_id == request.tenant_id,
            AgentResourceBinding.agent_id == agent_id,
        )
    ).all()
    by_key = {(row.resource_type, row.resource_id): row for row in existing}
    desired_keys: set[tuple[str, str]] = set()
    for item in request.resources:
        _ensure_resource_exists(db, request.tenant_id, item)
        key = (item.resource_type, item.resource_id)
        desired_keys.add(key)
        row = by_key.get(key)
        if row:
            row.status = item.status
            row.metadata_json = binding_metadata_preserving_provenance(
                row.metadata_json, item.metadata
            )
            row.updated_at = utc_now()
        else:
            row = AgentResourceBinding(
                tenant_id=request.tenant_id,
                agent_id=agent_id,
                resource_type=item.resource_type,
                resource_id=item.resource_id,
                status=item.status,
                metadata_json=item.metadata,
            )
        db.add(row)
    for key, row in by_key.items():
        if key not in desired_keys:
            db.delete(row)
    if any(any(key in item.metadata for key in ("slot_bindings", "module_bindings", "provider_module_id", "provider_config")) for item in request.resources):
        _validate_module_composition(db, request.tenant_id, agent_id)
    db.commit()
    return get_agent_resources(agent_id, request.tenant_id, db, current_user)


@enterprise_router.post("/{agent_id}/resources/import")
def import_agent_resources(
    agent_id: str,
    request: AgentResourceImportRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    for attempt in range(IMPORT_LOCK_RETRY_ATTEMPTS):
        try:
            return _import_agent_resources_once(agent_id, request, db, current_user)
        except OperationalError as exc:
            db.rollback()
            if not _is_database_locked_error(exc) or attempt >= IMPORT_LOCK_RETRY_ATTEMPTS - 1:
                raise
            sleep(IMPORT_LOCK_RETRY_DELAY_SECONDS * (attempt + 1))
    raise HTTPException(status_code=503, detail="Resource import is temporarily busy")


def _import_agent_resources_once(
    agent_id: str,
    request: AgentResourceImportRequest,
    db: Session,
    current_user: User | object,
) -> dict[str, object]:
    target_agent = _get_agent(db, request.tenant_id, agent_id)
    source_agent = _get_agent(db, request.tenant_id, request.source_agent_id)
    user = current_user
    _ensure_can_import_to_agent(target_agent, user)
    _ensure_can_copy_from_agent(source_agent, user)
    if source_agent.id == target_agent.id:
        raise HTTPException(status_code=400, detail="Source and target agent cannot be the same")
    if target_agent.is_overall and request.resource_type not in {"skill", "knowledge_base"}:
        raise HTTPException(status_code=400, detail="此导入入口仅支持发布 SOP 和知识库到广场")
    resource_ids = _dedupe_ids(request.resource_ids)
    if not resource_ids:
        raise HTTPException(status_code=400, detail="No resources selected")
    imported: list[dict[str, object]] = []
    missing: list[dict[str, str]] = []
    for identifier in resource_ids:
        resolved = _resolve_resource(db, request.tenant_id, request.resource_type, identifier)
        if not resolved:
            missing.append({"resource_id": identifier, "reason": "resource_not_found"})
            continue
        source_binding = _source_resource_binding(
            db, request.tenant_id, source_agent, request.resource_type, resolved.id
        )
        if not source_agent.is_overall and not source_binding:
            missing.append({"resource_id": identifier, "reason": "not_visible_in_source_agent"})
            continue
        block_reason = _blocked_learning_reason(
            db,
            request.tenant_id,
            source_agent,
            request.resource_type,
            resolved,
            source_binding,
        )
        if block_reason:
            missing.append({"resource_id": identifier, "reason": block_reason})
            continue
        dependency_warning = None
        if target_agent.is_overall:
            if not _import_resource_to_overall(
                db, request.tenant_id, source_agent, request.resource_type, resolved
            ):
                missing.append({"resource_id": identifier, "reason": "sop_branch_not_found"})
                continue
        else:
            resolved = _upsert_imported_resource_binding(
                db,
                request.tenant_id,
                source_agent,
                target_agent,
                request.resource_type,
                resolved,
                source_binding,
            )
            if source_agent.is_overall and isinstance(resolved, Skill):
                dependency_warning = _check_gallery_sop_copy(
                    db, request.tenant_id, target_agent.id, resolved
                )
        imported.append(
            {
                "resource_type": request.resource_type,
                "resource_id": resolved.id,
                "display_id": _resource_display_id(request.resource_type, resolved),
                "name": getattr(resolved, "name", getattr(resolved, "slug", resolved.id)),
                **({"dependency_warning": dependency_warning} if dependency_warning else {}),
            }
        )
    db.commit()
    return {
        "status": "imported",
        "target_agent_id": target_agent.id,
        "source_agent_id": source_agent.id,
        "imported": imported,
        "missing": missing,
    }


@enterprise_router.get("/{agent_id}/skills")
def get_agent_skills(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[dict[str, object]]:
    _ensure_can_access_agent(_get_agent(db, tenant_id, agent_id), current_user)
    return [
        _skill_branch_read(skill)
        for skill in visible_skill_rows(db, tenant_id, agent_id, include_inactive=True)
    ]


@enterprise_router.post("/{agent_id}/skills/{skill_id}/sync-from-overall")
def sync_agent_skill_from_overall(
    agent_id: str,
    skill_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    agent = _get_agent(db, tenant_id, agent_id)
    _ensure_can_manage_agent(agent, current_user)
    if agent.is_overall:
        raise HTTPException(status_code=400, detail="Overall agent is already the trunk")
    skill = _get_global_skill(db, tenant_id, skill_id)
    if skill.status != "published":
        raise HTTPException(
            status_code=400, detail="Disabled SOP cannot be learned from the open gallery"
        )
    branch = sync_branch_from_overall(db, tenant_id, agent_id, skill)
    dependency_warning = _check_gallery_sop_copy(db, tenant_id, agent_id, skill)
    db.commit()
    return {
        "status": "synced", "skill_id": skill_id, "head_version": branch.head_version,
        **({"dependency_warning": dependency_warning} if dependency_warning else {}),
    }


@enterprise_router.post("/{agent_id}/skills/{skill_id}/promote-to-overall")
def promote_agent_skill_to_overall(
    agent_id: str,
    skill_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    _ensure_admin_user(tenant_id, current_user)
    agent = _get_agent(db, tenant_id, agent_id)
    if agent.is_overall:
        raise HTTPException(
            status_code=400, detail="Overall agent does not have a branch to promote"
        )
    branch = db.exec(
        select(AgentSkillBranch).where(
            AgentSkillBranch.tenant_id == tenant_id,
            AgentSkillBranch.agent_id == agent_id,
            AgentSkillBranch.skill_id == skill_id,
        )
    ).first()
    if not branch:
        raise HTTPException(status_code=404, detail="Branch not found")
    skill = _publish_branch_in_gallery(db, tenant_id, branch)
    db.commit()
    return {"status": "promoted", "skill_id": skill_id, "version": skill.version}


@enterprise_router.post("/{agent_id}/skills/{skill_id}/rollback")
def rollback_agent_skill(
    agent_id: str,
    skill_id: str,
    request: AgentSkillRollbackRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    agent = _get_agent(db, request.tenant_id, agent_id)
    _ensure_can_manage_agent(agent, current_user)
    if agent.is_overall:
        raise HTTPException(
            status_code=400, detail="Use the global skill rollback endpoint for overall agent"
        )
    branch = rollback_branch(db, request.tenant_id, agent_id, skill_id, request.version)
    db.commit()
    return {"status": "rolled_back", "skill_id": skill_id, "head_version": branch.head_version}


@enterprise_router.get("/{agent_id}/skills/{skill_id}/versions")
def list_agent_skill_versions(
    agent_id: str,
    skill_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[dict[str, object]]:
    _ensure_can_access_agent(_get_agent(db, tenant_id, agent_id), current_user)
    return [
        {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "agent_id": row.agent_id,
            "skill_id": row.skill_id,
            "version": row.version,
            "base_version": row.base_version,
            "sync_state": row.sync_state,
            "status": row.status,
            "content": row.content_json,
            "change_summary": row.change_summary,
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in branch_versions(db, tenant_id, agent_id, skill_id)
    ]


@enterprise_router.put("/{agent_id}/models")
def update_agent_models(
    agent_id: str,
    request: AgentModelsUpdateRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    _ensure_can_manage_agent(_get_agent(db, request.tenant_id, agent_id), current_user)
    # Employee-specific model selection has been retired. Keep this endpoint as a backwards-
    # compatible reset operation so older clients cannot recreate legacy bindings.
    _delete_agent_model_bindings(db, request.tenant_id, agent_id)
    db.commit()
    return {"status": "updated", "agent_id": agent_id}


@enterprise_router.get("/{agent_id}/models", response_model=list[dict[str, object]])
def get_agent_models(
    agent_id: str,
    tenant_id: str = Query(...),
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[dict[str, object]]:
    agent = _get_agent(db, tenant_id, agent_id)
    _ensure_can_access_agent(agent, current_user)
    default = db.exec(
        select(ModelConfig).where(
            ModelConfig.tenant_id == tenant_id,
            ModelConfig.is_default == True,  # noqa: E712
            ModelConfig.enabled == True,  # noqa: E712
        )
    ).first()
    if default is None:
        return []
    return [{"role": "default", "model_config_id": default.id, "effective": False}]


@chat_router.get("", response_model=list[AgentProfileRead])
def list_chat_agents(
    tenant_id: str = Query(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session),
    request: Request = None,
) -> list[AgentProfileRead]:
    rows = list_agents(tenant_id, db, current_user, request, scope='available')
    # The chat selector is the user's added roster, not the public discovery view.
    return [row for row in rows if not row.metadata['directory_access']['public']
            or row.metadata['directory_access']['owned'] or row.metadata['directory_access']['shared']
            or row.metadata.get('used_by_current_user') is True]


@chat_router.post("/{agent_id}/use", response_model=AgentProfileRead)
def use_chat_agent(
    agent_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> AgentProfileRead:
    if tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Tenant mismatch")
    ensure_tenant(db, tenant_id)
    row = _get_agent(db, tenant_id, agent_id)
    if (
        row.is_overall
        or row.status != "active"
        or not _chat_agent_visible_to_user(row, current_user)
    ):
        raise HTTPException(status_code=403, detail="Cannot access this agent")
    _mark_agent_used(db, tenant_id, current_user, row.id)
    if personal_twin_shared_with(row, current_user.id):
        profile = shared_twin_read(row)
        profile.metadata["used_by_current_user"] = True
        return profile
    bindings = _bindings_by_agent(db, tenant_id)
    return agent_read(row, bindings.get(row.id, []), True)


def _local_agent_resource_timeline_events(
    db: Session,
    tenant_id: str,
    agent_id: str,
) -> list[AgentWorkRecordEventRead]:
    bindings = db.exec(
        select(AgentResourceBinding).where(
            AgentResourceBinding.tenant_id == tenant_id,
            AgentResourceBinding.agent_id == agent_id,
            AgentResourceBinding.status == "active",
        )
    ).all()
    ids_by_type = {
        resource_type: {
            binding.resource_id
            for binding in bindings
            if binding.resource_type == resource_type
        }
        for resource_type in ("skill", "general_skill", "knowledge_base", "tool")
    }
    skills = {
        row.id: row
        for row in db.exec(
            select(Skill).where(
                Skill.tenant_id == tenant_id,
                Skill.id.in_(ids_by_type["skill"]),
            )
        ).all()
    } if ids_by_type["skill"] else {}
    general_skills = {
        row.id: row
        for row in db.exec(
            select(GeneralSkill).where(
                GeneralSkill.tenant_id == tenant_id,
                GeneralSkill.id.in_(ids_by_type["general_skill"]),
            )
        ).all()
    } if ids_by_type["general_skill"] else {}
    knowledge_bases = {
        row.id: row
        for row in db.exec(
            select(KnowledgeBase).where(
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.id.in_(ids_by_type["knowledge_base"]),
            )
        ).all()
    } if ids_by_type["knowledge_base"] else {}
    tools = {
        row.id: row
        for row in db.exec(
            select(Tool).where(
                Tool.tenant_id == tenant_id,
                Tool.id.in_(ids_by_type["tool"]),
            )
        ).all()
    } if ids_by_type["tool"] else {}
    skill_branches = {
        row.skill_id: row
        for row in db.exec(
            select(AgentSkillBranch).where(
                AgentSkillBranch.tenant_id == tenant_id,
                AgentSkillBranch.agent_id == agent_id,
            )
        ).all()
    }
    knowledge_branches = {
        row.knowledge_base_id: row
        for row in db.exec(
            select(AgentKnowledgeBranch).where(
                AgentKnowledgeBranch.tenant_id == tenant_id,
                AgentKnowledgeBranch.agent_id == agent_id,
            )
        ).all()
    }

    events: list[AgentWorkRecordEventRead] = []
    for binding in bindings:
        kind: str
        label: str
        if binding.resource_type == "skill":
            resource = skills.get(binding.resource_id)
            branch = skill_branches.get(resource.skill_id) if resource else None
            if not resource or resource.status != "published" or (branch and branch.status != "active"):
                continue
            kind, label = "sop", resource.name
        elif binding.resource_type == "general_skill":
            resource = general_skills.get(binding.resource_id)
            if not resource or resource.status != "published":
                continue
            kind, label = "skill", resource.name
        elif binding.resource_type == "knowledge_base":
            resource = knowledge_bases.get(binding.resource_id)
            branch = knowledge_branches.get(binding.resource_id)
            if not resource or resource.status != "active" or (branch and branch.status != "active"):
                continue
            kind, label = "knowledge", resource.name
        elif binding.resource_type == "tool":
            resource = tools.get(binding.resource_id)
            if not resource or not resource.enabled:
                continue
            kind, label = "tool", resource.display_name or resource.name
        else:
            continue
        events.append(
            AgentWorkRecordEventRead(
                id=f"{binding.id}:assigned",
                kind=kind,  # type: ignore[arg-type]
                phase="assigned",
                timestamp=_iso_utc(binding.created_at),
                label=label,
            )
        )
    return events


def _agent_scheduled_task_timeline_events(
    db: Session,
    tenant_id: str,
    agent_id: str,
    current_user: User,
) -> list[AgentWorkRecordEventRead]:
    conditions = [
        ScheduledTask.tenant_id == tenant_id,
        ScheduledTask.agent_id == agent_id,
        ScheduledTask.status != "archived",
    ]
    if not _is_admin_user(current_user):
        conditions.append(ScheduledTask.created_by_user_id == current_user.id)
    tasks = db.exec(select(ScheduledTask).where(*conditions)).all()
    events: list[AgentWorkRecordEventRead] = []
    for task in tasks:
        for phase, timestamp in (("last_run", task.last_run_at), ("next_run", task.next_run_at)):
            if not timestamp:
                continue
            events.append(
                AgentWorkRecordEventRead(
                    id=f"{task.id}:{phase}",
                    kind="task",
                    phase=phase,  # type: ignore[arg-type]
                    timestamp=_iso_utc(timestamp),
                    label=task.title,
                )
            )
    return events


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso_utc(value: datetime) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def agent_read(
    row: AgentProfile,
    bindings: list[AgentResourceBinding],
    used_by_current_user: bool | None = None,
) -> AgentProfileRead:
    metadata = dict(row.metadata_json or {})
    if used_by_current_user is not None:
        metadata["used_by_current_user"] = used_by_current_user
        metadata["chat_used_by_current_user"] = used_by_current_user
    return AgentProfileRead(
        id=row.id,
        tenant_id=row.tenant_id,
        name=row.name,
        description=row.description,
        persona_prompt=row.persona_prompt,
        is_overall=row.is_overall,
        status=row.status,
        harness_max_actions=max(1, min(int(row.harness_max_actions or 32), 100)),
        metadata=metadata,
        resources=[binding_read(binding) for binding in bindings],
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


def _is_database_locked_error(exc: OperationalError) -> bool:
    return "database is locked" in str(exc).lower()


def _ensure_request_tenant(tenant_id: str, user: User) -> None:
    if user.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="Tenant mismatch")


def _credential_agent(db, tenant_id, agent_id, user):
    from staffdeck_harness.modules.registry import peek_registry
    registry = peek_registry()
    if registry is None:
        agent = _get_agent(db, tenant_id, agent_id)
        _ensure_can_manage_agent(agent, user)
        return agent
    from staffdeck_harness.composition.sources import resolve_staff
    from staffdeck_harness.contracts.sources import SourceContext
    from staffdeck_harness.security.profile import get_profile, Guard
    from app.config import get_settings
    from types import SimpleNamespace
    profile = get_profile(get_settings())
    staff, identity = resolve_staff(registry, db, SourceContext(tenant_id, agent_id, user_id=user.id), profile)
    Guard("staff", profile).require(identity, "staff.manage/v1", staff.ref)
    return SimpleNamespace(id=staff.staff_id, tenant_id=staff.tenant_id, is_overall=staff.is_overall)


def _ensure_staffdeck_agent_api_client(
    db: Session,
    tenant_id: str,
    current_user: User,
) -> APIClient:
    from app.public_api.runtime import realm_client_name, stamp_client
    name = realm_client_name(db, f"{STAFFDECK_AGENT_API_CLIENT_NAME}:{current_user.id}")
    row = db.exec(
        select(APIClient).where(
            APIClient.tenant_id == tenant_id,
            APIClient.name == name,
        )
    ).first()
    required_scopes = sorted({"credentials:write", *AGENT_KEY_ALLOWED_SCOPES})
    if row:
        if row.status != "active" or not set(required_scopes).issubset(row.scopes_json or []):
            row.status = "active"
            row.scopes_json = sorted(set(row.scopes_json or []) | set(required_scopes))
            row.updated_at = utc_now()
            db.add(row)
            db.flush()
        return row
    row = APIClient(
        tenant_id=tenant_id,
        name=name,
        description="由数字员工设置页管理的单员工运行密钥。",
        scopes_json=required_scopes,
        created_by_user_id=current_user.id,
        metadata_json={"managed_by": "agent_settings"},
    )
    stamp_client(db, row)
    db.add(row)
    db.flush()
    return row


def _get_agent_api_credential(
    db: Session,
    tenant_id: str,
    agent_id: str,
    credential_id: str,
) -> APICredential:
    row = db.get(APICredential, credential_id)
    if not row or row.tenant_id != tenant_id or row.agent_id != agent_id:
        raise HTTPException(status_code=404, detail="Employee API credential not found")
    return row


def _agent_api_credential_read(row: APICredential) -> AgentAPICredentialRead:
    return AgentAPICredentialRead(
        id=row.id,
        agent_id=str(row.agent_id or ""),
        name=row.name,
        access=agent_access_for_scopes(list(row.scopes_json or [])),
        key_prefix=f"{row.key_prefix}…",
        scopes=list(row.scopes_json or []),
        status=row.status,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


def _agent_visible_to_user(row: AgentProfile, user: User) -> bool:
    if _agent_hidden_from_staffdeck(row):
        return False
    if row.is_personal_twin:
        return _agent_owned_by_user(row, user)
    if _is_admin_user(user):
        return True
    if row.is_overall:
        return True
    metadata = row.metadata_json or {}
    return _agent_owned_by_user(row, user) or metadata.get("published_to_gallery") is True


def _agent_hidden_from_staffdeck(row: AgentProfile) -> bool:
    return (row.metadata_json or {}).get("hidden_from_staffdeck") is True


def _agent_published_to_gallery(row: AgentProfile) -> bool:
    return (row.metadata_json or {}).get("published_to_gallery") is True


def _used_agent_ids_for_user(db: Session, tenant_id: str, user: User) -> set[str]:
    usage_rows = db.exec(
        select(AgentUsage.agent_id).where(
            AgentUsage.tenant_id == tenant_id,
            AgentUsage.user_id == user.id,
            AgentUsage.agent_id != None,  # noqa: E711
        )
    ).all()
    session_rows = db.exec(
        select(ChatSession.agent_id).where(
            ChatSession.tenant_id == tenant_id,
            ChatSession.user_id == user.id,
            ChatSession.agent_id != None,  # noqa: E711
        )
    ).all()
    return {str(agent_id) for agent_id in [*usage_rows, *session_rows] if agent_id}


def _mark_agent_used(db: Session, tenant_id: str, user: User, agent_id: str) -> AgentUsage:
    row = db.exec(
        select(AgentUsage).where(
            AgentUsage.tenant_id == tenant_id,
            AgentUsage.user_id == user.id,
            AgentUsage.agent_id == agent_id,
        )
    ).first()
    if row:
        row.updated_at = utc_now()
    else:
        row = AgentUsage(tenant_id=tenant_id, user_id=user.id, agent_id=agent_id)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = db.exec(
            select(AgentUsage).where(
                AgentUsage.tenant_id == tenant_id,
                AgentUsage.user_id == user.id,
                AgentUsage.agent_id == agent_id,
            )
        ).first()
        if not row:
            raise
    db.refresh(row)
    return row


def _chat_agent_selectable_to_user(row: AgentProfile, user: User, used_agent_ids: set[str]) -> bool:
    if row.is_overall:
        return False
    if _agent_owned_by_user(row, user):
        return True
    if row.is_personal_twin:
        return personal_twin_shared_with(row, user.id)
    if _agent_published_to_gallery(row):
        return row.id in used_agent_ids
    return _is_admin_user(user)


def _validate_module_composition(db: Session, tenant_id: str, agent_id: str) -> None:
    from staffdeck_harness.composition.sources import validate_configuration
    from staffdeck_harness.contracts.sources import SourceContext
    from staffdeck_harness.modules.registry import get_registry
    from app.config import get_settings
    from staffdeck_harness.contracts.errors import ModuleSdkError

    db.flush()
    try:
        validate_configuration(get_registry(get_settings()), db, SourceContext(tenant_id, agent_id))
    except (ModuleSdkError, ValueError, LookupError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"模块装配无效：{exc}") from exc


def _ensure_can_access_agent(row: AgentProfile, user: User) -> None:
    _ensure_request_tenant(row.tenant_id, user)
    if not _agent_visible_to_user(row, user):
        raise HTTPException(status_code=403, detail="Cannot access this agent")


def _ensure_can_copy_from_agent(row: AgentProfile, user: User) -> None:
    _ensure_request_tenant(row.tenant_id, user)
    if row.is_personal_twin:
        raise HTTPException(403, "个人分身不能作为数字员工的复制来源。")
    if row.is_overall or _agent_visible_to_user(row, user):
        return
    raise HTTPException(status_code=403, detail="Cannot copy resources from this agent")


def _ensure_can_manage_agent(row: AgentProfile, user: User) -> None:
    _ensure_request_tenant(row.tenant_id, user)
    if row.is_personal_twin and not _agent_owned_by_user(row, user):
        raise HTTPException(403, "只有本人可以管理个人分身")
    if _is_admin_user(user):
        return
    if row.is_overall:
        raise HTTPException(status_code=403, detail="Only administrator can manage overall agent")
    if _agent_owned_by_user(row, user):
        return
    raise HTTPException(
        status_code=403, detail="Only the creator or administrator can manage this staff"
    )


def _ensure_can_import_to_agent(row: AgentProfile, user: User) -> None:
    if row.is_overall:
        _ensure_admin_user(row.tenant_id, user)
        return
    _ensure_can_manage_agent(row, user)


def _ensure_admin_user(tenant_id: str, user: User) -> None:
    _ensure_request_tenant(tenant_id, user)
    if not _is_admin_user(user):
        raise HTTPException(
            status_code=403, detail="Only administrator can update the open gallery"
        )


def _personal_twin_metadata(
    metadata: dict[str, object], shared_user_ids: list[str] | None = None,
) -> dict[str, object]:
    return {
        **metadata,
        "personal_twin": True,
        "published_to_gallery": False,
        "shared_user_ids": shared_user_ids or [],
        "blank_onboarding": False,
    }


def _metadata_with_creator(metadata: dict[str, object], user: User) -> dict[str, object]:
    normalized = dict(metadata or {})
    display_name = user.display_name or user.username
    normalized["owner_user_id"] = user.id
    normalized["owner_username"] = user.username
    normalized["owner_display_name"] = display_name
    normalized["created_by_user_id"] = user.id
    normalized["created_by_username"] = user.username
    normalized["created_by"] = user.username
    normalized["created_by_display_name"] = display_name
    normalized["creator_name"] = user.username
    return normalized


def _metadata_preserving_creator(
    existing_metadata: dict[str, object],
    next_metadata: dict[str, object],
    user: User,
) -> dict[str, object]:
    normalized = dict(next_metadata or {})
    for key in (
        "owner_user_id",
        "owner_username",
        "owner_display_name",
        "created_by_user_id",
        "created_by_username",
        "created_by",
        "created_by_display_name",
        "creator_name",
    ):
        existing_value = existing_metadata.get(key)
        if isinstance(existing_value, str) and existing_value.strip():
            normalized[key] = existing_value
    return normalized


def _chat_agent_visible_to_user(row: AgentProfile, user: User) -> bool:
    return _agent_visible_to_user(row, user) or (
        not _agent_hidden_from_staffdeck(row) and personal_twin_shared_with(row, user.id)
    )


def shared_twin_read(row: AgentProfile) -> AgentProfileRead:
    profile = agent_read(row, [])
    visible_keys = {
        "personal_twin", "owner_user_id", "owner_username", "owner_display_name",
        "avatar_image", "avatar_preset", "role_name", "created_by_username",
    }
    return profile.model_copy(update={
        "persona_prompt": None,
        "metadata": {key: value for key, value in profile.metadata.items() if key in visible_keys},
    })


def binding_read(row: AgentResourceBinding) -> AgentResourceBindingRead:
    return AgentResourceBindingRead(
        id=row.id,
        tenant_id=row.tenant_id,
        agent_id=row.agent_id,
        resource_type=row.resource_type,  # type: ignore[arg-type]
        resource_id=row.resource_id,
        status=row.status,
        metadata=dict(row.metadata_json or {}),
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


def _copy_agent_scope_from_source(
    db: Session, tenant_id: str, source: AgentProfile, target: AgentProfile
) -> None:
    if source.is_overall:
        copy_overall_scope_to_agent(db, tenant_id, target)
    else:
        bindings = db.exec(
            select(AgentResourceBinding).where(
                AgentResourceBinding.tenant_id == tenant_id,
                AgentResourceBinding.agent_id == source.id,
            )
        ).all()
        for binding in bindings:
            _copy_resource_binding(db, tenant_id, source.id, target.id, binding)
    _copy_agent_models_from_source(db, tenant_id, source, target)


def _copy_resource_binding(
    db: Session,
    tenant_id: str,
    source_agent_id: str,
    target_agent_id: str,
    binding: AgentResourceBinding,
) -> None:
    if binding.status != "active":
        return
    resource_id = binding.resource_id
    metadata = dict(binding.metadata_json or {})
    if binding.resource_type == "general_skill":
        general_skill = db.get(GeneralSkill, binding.resource_id)
        if (
            general_skill is not None
            and general_skill.tenant_id == tenant_id
            and not is_open_gallery_resource(db, tenant_id, "general_skill", general_skill)
        ):
            copied_skill = _copy_private_general_skill(
                db,
                tenant_id,
                general_skill,
                target_agent_id,
            )
            resource_id = copied_skill.id
            metadata = agent_private_metadata(target_agent_id, metadata)
    copied_binding = AgentResourceBinding(
        tenant_id=tenant_id,
        agent_id=target_agent_id,
        resource_type=binding.resource_type,
        resource_id=resource_id,
        status=binding.status,
        metadata_json=metadata,
    )
    db.add(copied_binding)
    if binding.resource_type == "skill":
        skill = db.get(Skill, binding.resource_id)
        if skill and skill.tenant_id == tenant_id:
            _copy_skill_branch(db, tenant_id, source_agent_id, target_agent_id, skill)
    elif binding.resource_type == "knowledge_base":
        kb = db.get(KnowledgeBase, binding.resource_id)
        if kb and kb.tenant_id == tenant_id:
            _copy_knowledge_branch(db, tenant_id, source_agent_id, target_agent_id, kb)


def _dedupe_ids(resource_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for raw_id in resource_ids:
        resource_id = str(raw_id or "").strip()
        if not resource_id or resource_id in seen:
            continue
        seen.add(resource_id)
        deduped.append(resource_id)
    return deduped


def _source_resource_binding(
    db: Session,
    tenant_id: str,
    source_agent: AgentProfile,
    resource_type: str,
    resource_id: str,
) -> AgentResourceBinding | None:
    if source_agent.is_overall:
        return None
    return db.exec(
        select(AgentResourceBinding).where(
            AgentResourceBinding.tenant_id == tenant_id,
            AgentResourceBinding.agent_id == source_agent.id,
            AgentResourceBinding.resource_type == resource_type,
            AgentResourceBinding.resource_id == resource_id,
        )
    ).first()


AgentResource = Skill | GeneralSkill | KnowledgeBase | Tool


def _blocked_learning_reason(
    db: Session,
    tenant_id: str,
    source_agent: AgentProfile,
    resource_type: str,
    resolved: AgentResource,
    source_binding: AgentResourceBinding | None,
) -> str | None:
    if source_agent.is_overall:
        return (
            None
            if _open_gallery_resource_enabled(db, tenant_id, resource_type, resolved)
            else "disabled_in_open_gallery"
        )
    if not source_binding or source_binding.status != "active":
        return "inactive_in_source_agent"
    if resource_type == "skill" and isinstance(resolved, Skill):
        branch = db.exec(
            select(AgentSkillBranch).where(
                AgentSkillBranch.tenant_id == tenant_id,
                AgentSkillBranch.agent_id == source_agent.id,
                AgentSkillBranch.skill_id == resolved.skill_id,
            )
        ).first()
        if branch and branch.status != "active":
            return "inactive_in_source_agent"
    if resource_type == "knowledge_base" and isinstance(resolved, KnowledgeBase):
        branch = db.exec(
            select(AgentKnowledgeBranch).where(
                AgentKnowledgeBranch.tenant_id == tenant_id,
                AgentKnowledgeBranch.agent_id == source_agent.id,
                AgentKnowledgeBranch.knowledge_base_id == resolved.id,
            )
        ).first()
        if branch and branch.status != "active":
            return "inactive_in_source_agent"
    return None


def _open_gallery_resource_enabled(
    db: Session,
    tenant_id: str,
    resource_type: str,
    resolved: AgentResource,
) -> bool:
    if not is_open_gallery_resource(db, tenant_id, resource_type, resolved):
        return False
    if resource_type == "skill" and isinstance(resolved, Skill):
        return resolved.status == "published"
    if resource_type == "general_skill" and isinstance(resolved, GeneralSkill):
        return resolved.status == "published"
    if resource_type == "knowledge_base" and isinstance(resolved, KnowledgeBase):
        return resolved.status == "active"
    if resource_type == "tool" and isinstance(resolved, Tool):
        return resolved.enabled
    return False


def _publish_branch_in_gallery(
    db: Session, tenant_id: str, branch: AgentSkillBranch,
) -> Skill:
    from app.api.skills import validate_published_sop

    validate_published_sop(db, tenant_id, branch.agent_id, branch.skill_id)
    skill = promote_branch_to_overall(db, tenant_id, branch)
    validate_published_sop(db, tenant_id, None, skill.skill_id, gallery_template=True)
    return skill


def _check_gallery_sop_copy(
    db: Session, tenant_id: str, agent_id: str, skill: Skill,
) -> str | None:
    from app.config import get_settings
    from app.skills.nesting import SopNestingError
    from staffdeck_harness.composition.sources import validate_configuration
    from staffdeck_harness.contracts.errors import ModuleSdkError, RequiredSlotMissing, SlotNotBound
    from staffdeck_harness.contracts.sources import SourceContext
    from staffdeck_harness.modules.registry import get_registry

    db.flush()
    branch = ensure_agent_skill_branch(db, tenant_id, agent_id, skill)
    if branch.status != "active":
        return None
    # Sync can be called on an explicitly detached SOP. Only check copies
    # that would otherwise run for this employee.
    binding = db.exec(select(AgentResourceBinding).where(
        AgentResourceBinding.tenant_id == tenant_id,
        AgentResourceBinding.agent_id == agent_id,
        AgentResourceBinding.resource_type == "skill",
        AgentResourceBinding.resource_id == skill.id,
        AgentResourceBinding.status == "active",
    )).first()
    if binding is None:
        return None
    try:
        validate_configuration(
            get_registry(get_settings()), db, SourceContext(tenant_id, agent_id),
            sop_id=skill.skill_id,
        )
    except (RequiredSlotMissing, SlotNotBound, SopNestingError) as exc:
        branch.status = "inactive"
        db.add(branch)
        _ensure_copied_skill_branch_version(db, branch, "从广场复制，等待配置资源")
        if isinstance(exc, SlotNotBound) and (resource_id := exc.details.get("resource")):
            tool = db.get(Tool, resource_id)
            if tool and tool.tenant_id == tenant_id:
                return f"{tool.display_name or tool.name} ({resource_id})"
        return str(exc)
    except (ModuleSdkError, ValueError, LookupError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"SOP 模块装配无效：{exc}") from exc
    return None


def _import_resource_to_overall(
    db: Session,
    tenant_id: str,
    source_agent: AgentProfile,
    resource_type: str,
    resolved: AgentResource,
) -> bool:
    if source_agent.is_overall:
        return False
    if resource_type == "skill" and isinstance(resolved, Skill):
        branch = db.exec(
            select(AgentSkillBranch).where(
                AgentSkillBranch.tenant_id == tenant_id,
                AgentSkillBranch.agent_id == source_agent.id,
                AgentSkillBranch.skill_id == resolved.skill_id,
            )
        ).first()
        if branch is None:
            return False
        _publish_branch_in_gallery(db, tenant_id, branch)
        return True
    if resource_type == "knowledge_base" and isinstance(resolved, KnowledgeBase):
        promote_knowledge_branch_to_overall(db, tenant_id, source_agent.id, resolved.id)
        return True
    return False


def _upsert_imported_resource_binding(
    db: Session,
    tenant_id: str,
    source_agent: AgentProfile,
    target_agent: AgentProfile,
    resource_type: str,
    resolved: AgentResource,
    source_binding: AgentResourceBinding | None,
) -> AgentResource:
    if (
        resource_type == "general_skill"
        and isinstance(resolved, GeneralSkill)
        and not is_open_gallery_resource(db, tenant_id, resource_type, resolved)
    ):
        resolved = _copy_private_general_skill(db, tenant_id, resolved, target_agent.id)
    status = source_binding.status if source_binding else "active"
    metadata = agent_private_metadata(
        target_agent.id,
        dict(source_binding.metadata_json or {}) if source_binding else {},
    )
    existing = db.exec(
        select(AgentResourceBinding).where(
            AgentResourceBinding.tenant_id == tenant_id,
            AgentResourceBinding.agent_id == target_agent.id,
            AgentResourceBinding.resource_type == resource_type,
            AgentResourceBinding.resource_id == resolved.id,
        )
    ).first()
    if source_agent.is_overall and isinstance(resolved, Skill):
        # A template carries the SOP definition. Keep the receiving employee's
        # existing slot configuration instead of copying provider settings.
        metadata = agent_private_metadata(
            target_agent.id, dict(existing.metadata_json or {}) if existing else {},
        )
    if existing:
        existing.status = status
        existing.metadata_json = metadata
        existing.updated_at = utc_now()
        db.add(existing)
    else:
        db.add(
            AgentResourceBinding(
                tenant_id=tenant_id,
                agent_id=target_agent.id,
                resource_type=resource_type,
                resource_id=resolved.id,
                status=status,
                metadata_json=metadata,
            )
        )
    if resource_type == "skill" and isinstance(resolved, Skill):
        if source_agent.is_overall:
            branch = sync_branch_from_overall(db, tenant_id, target_agent.id, resolved)
            _ensure_copied_skill_branch_version(db, branch, "导入自整体智能体")
        else:
            _copy_or_update_skill_branch(db, tenant_id, source_agent.id, target_agent.id, resolved)
    elif resource_type == "knowledge_base" and isinstance(resolved, KnowledgeBase):
        _copy_or_update_knowledge_branch(db, tenant_id, source_agent.id, target_agent.id, resolved)
    return resolved


def _copy_private_general_skill(
    db: Session,
    tenant_id: str,
    source: GeneralSkill,
    target_agent_id: str,
) -> GeneralSkill:
    existing_bindings = db.exec(
        select(AgentResourceBinding).where(
            AgentResourceBinding.tenant_id == tenant_id,
            AgentResourceBinding.agent_id == target_agent_id,
            AgentResourceBinding.resource_type == "general_skill",
            AgentResourceBinding.status != "deleted",
        )
    ).all()
    for existing_binding in existing_bindings:
        existing = db.get(GeneralSkill, existing_binding.resource_id)
        metadata = (
            existing.metadata_json
            if existing is not None and isinstance(existing.metadata_json, dict)
            else {}
        )
        if metadata.get("copied_from_general_skill_id") == source.id:
            return existing

    metadata = agent_private_metadata(target_agent_id, deepcopy(source.metadata_json or {}))
    metadata["copied_from_general_skill_id"] = source.id
    metadata["copied_from_general_skill_slug"] = source.slug
    copied = GeneralSkill(
        tenant_id=tenant_id,
        slug=_unique_general_skill_slug(db, tenant_id, f"{source.slug}-copy"),
        name=source.name,
        description=source.description,
        homepage=source.homepage,
        skill_markdown=source.skill_markdown,
        skill_files_json=deepcopy(source.skill_files_json or []),
        metadata_json=metadata,
        status=source.status,
        capability_scope=source.capability_scope,
        permissions_json=deepcopy(source.permissions_json or {}),
        runtime_config_json=deepcopy(source.runtime_config_json or {}),
    )
    db.add(copied)
    db.flush()
    return copied


def _unique_general_skill_slug(db: Session, tenant_id: str, base_slug: str) -> str:
    candidate = base_slug
    suffix = 2
    while db.exec(
        select(GeneralSkill).where(
            GeneralSkill.tenant_id == tenant_id,
            GeneralSkill.slug == candidate,
        )
    ).first():
        candidate = f"{base_slug}-{suffix}"
        suffix += 1
    return candidate


def _copy_or_update_skill_branch(
    db: Session, tenant_id: str, source_agent_id: str, target_agent_id: str, skill: Skill
) -> None:
    with db.no_autoflush:
        source_branch = db.exec(
            select(AgentSkillBranch).where(
                AgentSkillBranch.tenant_id == tenant_id,
                AgentSkillBranch.agent_id == source_agent_id,
                AgentSkillBranch.skill_id == skill.skill_id,
            )
        ).first()
    if not source_branch:
        branch = sync_branch_from_overall(db, tenant_id, target_agent_id, skill)
        _ensure_copied_skill_branch_version(db, branch, "导入自整体智能体")
        return
    with db.no_autoflush:
        target_branch = db.exec(
            select(AgentSkillBranch).where(
                AgentSkillBranch.tenant_id == tenant_id,
                AgentSkillBranch.agent_id == target_agent_id,
                AgentSkillBranch.skill_id == skill.skill_id,
            )
        ).first()
    if not target_branch:
        target_branch = AgentSkillBranch(
            tenant_id=tenant_id,
            agent_id=target_agent_id,
            skill_id=source_branch.skill_id,
            source_skill_id=source_branch.source_skill_id,
        )
    target_branch.base_version = source_branch.base_version
    target_branch.head_version = source_branch.head_version
    target_branch.content_json = dict(source_branch.content_json or {})
    target_branch.status = source_branch.status
    target_branch.sync_state = source_branch.sync_state
    target_branch.metadata_json = dict(source_branch.metadata_json or {})
    target_branch.updated_at = utc_now()
    db.add(target_branch)
    db.flush()
    _ensure_copied_skill_branch_version(db, target_branch, f"导入自 {source_agent_id}")


def _ensure_copied_skill_branch_version(
    db: Session, branch: AgentSkillBranch, change_summary: str
) -> None:
    existing = db.exec(
        select(AgentSkillBranchVersion).where(
            AgentSkillBranchVersion.tenant_id == branch.tenant_id,
            AgentSkillBranchVersion.agent_id == branch.agent_id,
            AgentSkillBranchVersion.skill_id == branch.skill_id,
            AgentSkillBranchVersion.version == branch.head_version,
        )
    ).first()
    if existing:
        existing.content_json = dict(branch.content_json or {})
        existing.status = branch.status
        existing.sync_state = branch.sync_state
        existing.updated_at = utc_now()
        db.add(existing)
        return
    db.add(
        AgentSkillBranchVersion(
            tenant_id=branch.tenant_id,
            agent_id=branch.agent_id,
            skill_id=branch.skill_id,
            source_skill_id=branch.source_skill_id,
            version=branch.head_version,
            base_version=branch.base_version,
            content_json=dict(branch.content_json or {}),
            status=branch.status,
            sync_state=branch.sync_state,
            change_summary=change_summary,
        )
    )


def _copy_or_update_knowledge_branch(
    db: Session,
    tenant_id: str,
    source_agent_id: str,
    target_agent_id: str,
    kb: KnowledgeBase,
) -> None:
    with db.no_autoflush:
        source_branch = db.exec(
            select(AgentKnowledgeBranch).where(
                AgentKnowledgeBranch.tenant_id == tenant_id,
                AgentKnowledgeBranch.agent_id == source_agent_id,
                AgentKnowledgeBranch.knowledge_base_id == kb.id,
            )
        ).first()
        target_branch = db.exec(
            select(AgentKnowledgeBranch).where(
                AgentKnowledgeBranch.tenant_id == tenant_id,
                AgentKnowledgeBranch.agent_id == target_agent_id,
                AgentKnowledgeBranch.knowledge_base_id == kb.id,
            )
        ).first()
    if source_branch:
        base_version = source_branch.base_version
        head_version = source_branch.head_version
        status = source_branch.status
        sync_state = source_branch.sync_state
        metadata = dict(source_branch.metadata_json or {})
    else:
        version = ensure_knowledge_base_version(db, kb).version
        base_version = version
        head_version = version
        status = "active"
        sync_state = "synced"
        metadata = {}
    if not target_branch:
        target_branch = AgentKnowledgeBranch(
            tenant_id=tenant_id,
            agent_id=target_agent_id,
            knowledge_base_id=kb.id,
        )
    target_branch.base_version = base_version
    target_branch.head_version = head_version
    target_branch.status = status
    target_branch.sync_state = sync_state
    target_branch.metadata_json = metadata
    target_branch.updated_at = utc_now()
    db.add(target_branch)


def _resource_display_id(resource_type: str, resolved: AgentResource) -> str:
    if resource_type == "skill" and isinstance(resolved, Skill):
        return resolved.skill_id
    if resource_type == "general_skill" and isinstance(resolved, GeneralSkill):
        return resolved.slug
    if resource_type == "tool" and isinstance(resolved, Tool):
        return resolved.name
    return resolved.id


def _copy_agent_models_from_source(
    db: Session, tenant_id: str, source: AgentProfile, target: AgentProfile
) -> None:
    # Model bindings are intentionally not copied. Every employee inherits the tenant default.
    _ = source
    _delete_agent_model_bindings(db, tenant_id, target.id)


def _delete_agent_model_bindings(db: Session, tenant_id: str, agent_id: str) -> None:
    bindings = db.exec(
        select(AgentModelBinding).where(
            AgentModelBinding.tenant_id == tenant_id,
            AgentModelBinding.agent_id == agent_id,
        )
    ).all()
    for binding in bindings:
        db.delete(binding)


def _copy_skill_branch(
    db: Session, tenant_id: str, source_agent_id: str, target_agent_id: str, skill: Skill
) -> None:
    source_branch = db.exec(
        select(AgentSkillBranch).where(
            AgentSkillBranch.tenant_id == tenant_id,
            AgentSkillBranch.agent_id == source_agent_id,
            AgentSkillBranch.skill_id == skill.skill_id,
        )
    ).first()
    if not source_branch:
        ensure_agent_skill_branch(db, tenant_id, target_agent_id, skill)
        return
    target_branch = AgentSkillBranch(
        tenant_id=tenant_id,
        agent_id=target_agent_id,
        skill_id=source_branch.skill_id,
        source_skill_id=source_branch.source_skill_id,
        base_version=source_branch.base_version,
        head_version=source_branch.head_version,
        content_json=dict(source_branch.content_json or {}),
        status=source_branch.status,
        sync_state=source_branch.sync_state,
        metadata_json=dict(source_branch.metadata_json or {}),
    )
    db.add(target_branch)
    db.flush()
    db.add(
        AgentSkillBranchVersion(
            tenant_id=tenant_id,
            agent_id=target_agent_id,
            skill_id=target_branch.skill_id,
            source_skill_id=target_branch.source_skill_id,
            version=target_branch.head_version,
            base_version=target_branch.base_version,
            content_json=dict(target_branch.content_json or {}),
            status=target_branch.status,
            sync_state=target_branch.sync_state,
            change_summary=f"复制自 {source_agent_id}",
        )
    )


def _copy_knowledge_branch(
    db: Session, tenant_id: str, source_agent_id: str, target_agent_id: str, kb: KnowledgeBase
) -> None:
    source_branch = db.exec(
        select(AgentKnowledgeBranch).where(
            AgentKnowledgeBranch.tenant_id == tenant_id,
            AgentKnowledgeBranch.agent_id == source_agent_id,
            AgentKnowledgeBranch.knowledge_base_id == kb.id,
        )
    ).first()
    if not source_branch:
        return
    db.add(
        AgentKnowledgeBranch(
            tenant_id=tenant_id,
            agent_id=target_agent_id,
            knowledge_base_id=source_branch.knowledge_base_id,
            base_version=source_branch.base_version,
            head_version=source_branch.head_version,
            status=source_branch.status,
            sync_state=source_branch.sync_state,
            metadata_json=dict(source_branch.metadata_json or {}),
        )
    )


def _resolve_resource(
    db: Session, tenant_id: str, resource_type: str, identifier: str
) -> AgentResource | None:
    if resource_type == "skill":
        return (
            db.get(Skill, identifier)
            or db.exec(
                select(Skill).where(Skill.tenant_id == tenant_id, Skill.skill_id == identifier)
            ).first()
        )
    if resource_type == "general_skill":
        return (
            db.get(GeneralSkill, identifier)
            or db.exec(
                select(GeneralSkill).where(
                    GeneralSkill.tenant_id == tenant_id, GeneralSkill.slug == identifier
                )
            ).first()
        )
    if resource_type == "knowledge_base":
        return (
            db.get(KnowledgeBase, identifier)
            or db.exec(
                select(KnowledgeBase).where(
                    KnowledgeBase.tenant_id == tenant_id, KnowledgeBase.name == identifier
                )
            ).first()
        )
    if resource_type == "tool":
        return (
            db.get(Tool, identifier)
            or db.exec(
                select(Tool).where(Tool.tenant_id == tenant_id, Tool.name == identifier)
            ).first()
        )
    return None


def _get_agent(db: Session, tenant_id: str, agent_id: str) -> AgentProfile:
    ensure_tenant(db, tenant_id)
    row = db.get(AgentProfile, agent_id)
    if not row or row.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Agent not found")
    return row


def _bindings_by_agent(db: Session, tenant_id: str) -> dict[str, list[AgentResourceBinding]]:
    rows = db.exec(
        select(AgentResourceBinding)
        .where(AgentResourceBinding.tenant_id == tenant_id)
        .order_by(AgentResourceBinding.created_at.asc())
    ).all()
    agent_ids = {row.agent_id for row in rows}
    agents_by_id = {
        row.id: row
        for row in db.exec(
            select(AgentProfile).where(
                AgentProfile.tenant_id == tenant_id,
                AgentProfile.id.in_(agent_ids) if agent_ids else AgentProfile.id == "__none__",
            )
        ).all()
    }
    grouped: dict[str, list[AgentResourceBinding]] = {}
    from app.agents.summary import summary_facts
    facts = summary_facts(db, tenant_id, rows)
    for row in rows:
        if not _resource_binding_visible_in_agent_summary(
            db, tenant_id, agents_by_id.get(row.agent_id), row, facts=facts
        ):
            continue
        grouped.setdefault(row.agent_id, []).append(row)
    return grouped


def _resource_binding_visible_in_agent_summary(
    db: Session,
    tenant_id: str,
    agent: AgentProfile | None,
    binding: AgentResourceBinding,
    *, facts=None,
) -> bool:
    if not agent or binding.status == "deleted":
        return False

    model_by_type = {
        "skill": Skill,
        "general_skill": GeneralSkill,
        "knowledge_base": KnowledgeBase,
        "tool": Tool,
    }
    model = model_by_type.get(binding.resource_type)
    if model is None:
        return False
    resource = facts['resources'].get((binding.resource_type, binding.resource_id)) if facts is not None else db.get(model, binding.resource_id)
    if not resource or resource.tenant_id != tenant_id:
        return False
    if isinstance(resource, KnowledgeBase):
        meta = resource.metadata_json or {}
        empty = (resource.id not in facts['populated'] and (
            meta.get('created_from_document_upload') and not meta.get('source_document_id') or resource.name == '默认知识库')
        ) if facts is not None else _is_empty_default_knowledge_base(db, tenant_id, resource)
        if empty:
            return False

    if agent.is_overall:
        if not ((binding.resource_type, resource.id) in facts['public'] if facts is not None else is_open_gallery_resource(db, tenant_id, binding.resource_type, resource)):
            return False
    elif not is_bound_resource_visible_for_agent(
        db, tenant_id, binding.resource_type, resource, binding,
        gallery_visibility=(binding.resource_type, resource.id) in facts['public'] if facts is not None else None,
    ):
        return False

    if isinstance(resource, Skill) and not agent.is_overall:
        branch = facts['skill_branches'].get((agent.id, resource.skill_id)) if facts is not None else db.exec(
            select(AgentSkillBranch).where(
                AgentSkillBranch.tenant_id == tenant_id,
                AgentSkillBranch.agent_id == agent.id,
                AgentSkillBranch.skill_id == resource.skill_id,
            )
        ).first()
        if branch and branch.status == "deleted":
            return False
        skill_status = branch.status if branch else resource.status
        if binding.status == "active" and skill_status not in {"active", "published"}:
            return False

    if isinstance(resource, KnowledgeBase) and not agent.is_overall:
        branch = facts['kb_branches'].get((agent.id, resource.id)) if facts is not None else db.exec(
            select(AgentKnowledgeBranch).where(
                AgentKnowledgeBranch.tenant_id == tenant_id,
                AgentKnowledgeBranch.agent_id == agent.id,
                AgentKnowledgeBranch.knowledge_base_id == resource.id,
                AgentKnowledgeBranch.status != "deleted",
            )
        ).first()
        if not branch:
            return False
        if binding.status == "active" and branch.status != "active":
            return False

    if binding.status != "active":
        return True
    if isinstance(resource, Skill):
        return agent.is_overall is False or resource.status == "published"
    if isinstance(resource, GeneralSkill):
        return resource.status == "published"
    if isinstance(resource, KnowledgeBase):
        return resource.status == "active"
    if isinstance(resource, Tool):
        return resource.enabled
    return False


def _is_empty_default_knowledge_base(db: Session, tenant_id: str, kb: KnowledgeBase) -> bool:
    metadata = kb.metadata_json or {}
    has_runtime_rows = any(
        db.exec(
            select(model.id).where(
                model.tenant_id == tenant_id,
                model.knowledge_base_id == kb.id,
            )
        ).first()
        for model in (KnowledgeDocument, KnowledgeBucket, KnowledgeChunk)
    )
    if has_runtime_rows:
        return False
    if metadata.get("created_from_document_upload") and not metadata.get("source_document_id"):
        return True
    return kb.name == "默认知识库"


def _ensure_resource_exists(db: Session, tenant_id: str, item: AgentResourceBindingInput) -> None:
    model = {
        "skill": Skill,
        "general_skill": GeneralSkill,
        "knowledge_base": KnowledgeBase,
        "tool": Tool,
    }[item.resource_type]
    row = db.get(model, item.resource_id)
    if not row or row.tenant_id != tenant_id:
        raise HTTPException(
            status_code=404, detail=f"Resource not found: {item.resource_type}:{item.resource_id}"
        )


def _get_global_skill(db: Session, tenant_id: str, skill_id: str) -> Skill:
    row = db.exec(
        select(Skill).where(Skill.tenant_id == tenant_id, Skill.skill_id == skill_id)
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Skill not found")
    return row


def _skill_branch_read(skill: Skill) -> dict[str, object]:
    metadata = getattr(skill, "agent_branch_meta", {}) or {}
    content = skill.content_json or {}
    if not metadata and isinstance(content.get("metadata"), dict):
        metadata = content.get("metadata", {}).get("agent_branch", {}) or {}
    return {
        "id": skill.id,
        "tenant_id": skill.tenant_id,
        "skill_id": skill.skill_id,
        "version": skill.version,
        "name": skill.name,
        "business_domain": skill.business_domain,
        "description": skill.description,
        "content": skill.content_json,
        "status": skill.status,
        "agent_id": metadata.get("agent_id"),
        "branch_status": metadata.get("status"),
        "branch_sync_state": metadata.get("sync_state"),
        "branch_base_version": metadata.get("base_version"),
        "branch_head_version": metadata.get("head_version"),
        "metadata": dict(metadata.get("metadata") or {}),
        "created_at": skill.created_at.isoformat(),
        "updated_at": skill.updated_at.isoformat(),
    }
