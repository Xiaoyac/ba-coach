"""Administrator-only account directory and role delegation."""

from __future__ import annotations

import hmac
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..account_identity import audit_identity
from ..db import get_db
from ..config import get_settings
from ..identity import CallerIdentity, require_admin
from ..knowledge_references import KnowledgeReferences
from ..request_diagnostics import MessageRequests
from ..models import (
    AccountSettings,
    AIExecutionEvent,
    AssessmentEntry,
    ActivityLog,
    Conversation,
    ConversationMessage,
    ConversationModuleProgress,
    ConversationRuntimeState,
    ConversationReplyEffort,
    DailyMeasurement,
    DailyMeasurementRevision,
    ProfileExtension,
    AccountPhone,
    ResearchParticipant,
    UserAccount,
)
from ..database_v2_schema import metadata as v2_schema
from ..graph import wait_for_pending_routing
from ..graph.nodes import has_pending_routing
from ..session import SessionStore, get_session_store
from ..models_business import (
    InteractionStatus,
    ModuleFourRecord,
    ModuleOneRecord,
    ModuleThreeRecord,
    ModuleTwoRecord,
    RiskMonitoring,
    UserProfile,
)
from ..push_schema import metadata as push_schema
from ..schemas import (
    AdminAccountDelete,
    AdminAccountItem,
    AdminAccountList,
    AdminConversationTimeline,
    AdminResearchIdUpdate,
    AdminRoleGrant,
    AdminShareCreate,
)
from ..security import verify_password
from ..share_schemas import AdminConversationShareSnapshot, ConversationShareCreated

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/accounts", tags=["admin-accounts"])


def _item(row) -> AdminAccountItem:
    account, settings, nickname, research_id, phone = row
    return AdminAccountItem(
        id=account.id,
        username=account.username,
        nickname=nickname,
        role=settings.role if settings else "user",
        created_at=account.created_at,
        last_login_at=account.last_login_at,
        last_active_at=max(filter(None, (account.last_seen_at, account.last_login_at)), default=None),
        research_id=research_id,
        phone=phone,
    )


def _directory_query():
    return (
        select(UserAccount, AccountSettings, UserProfile.nickname, ResearchParticipant.research_id, AccountPhone.phone)
        .outerjoin(AccountSettings, AccountSettings.account_id == UserAccount.id)
        .outerjoin(AccountPhone, AccountPhone.account_id == UserAccount.id)
        .outerjoin(ResearchParticipant, ResearchParticipant.account_id == UserAccount.id)
        .outerjoin(UserProfile, UserProfile.uuid == UserAccount.profile_uuid)
    )


@router.get("", response_model=AdminAccountList)
async def list_admin_accounts(
    query: str | None = Query(default=None, max_length=64),
    _caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminAccountList:
    statement = _directory_query()
    if query and query.strip():
        needle = query.strip()
        statement = statement.where(or_(
            UserAccount.username.contains(needle.casefold(), autoescape=True),
            UserProfile.nickname.contains(needle, autoescape=True),
        ))
    rows = (
        await db.execute(statement.order_by(UserAccount.created_at.desc()).limit(100))
    ).all()
    return AdminAccountList(accounts=[_item(row) for row in rows])


async def _directory_row_or_404(db: AsyncSession, account_id: int):
    row = (await db.execute(_directory_query().where(UserAccount.id == account_id))).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该账号")
    return row


class AdminConversationOverviewItem(BaseModel):
    """One chat in the all-accounts overview: who, when and how long, no transcript."""

    session_id: str
    title: str
    account: AdminAccountItem
    first_message_at: datetime
    last_message_at: datetime
    message_count: int
    # Messages inside the requested window; equals message_count without one.
    messages_in_range: int


class AdminConversationOverview(BaseModel):
    conversations: list[AdminConversationOverviewItem]


@router.get("/conversations", response_model=AdminConversationOverview)
async def list_all_conversations(
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminConversationOverview:
    """Every account's chats, newest activity first. Nothing is written.

    With ``since`` and/or ``until`` (``until`` excluded) only chats that have at
    least one message in that window are listed. Naive values are read as UTC.
    """
    since, until = (value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value
                    for value in (since, until))
    if since is not None and until is not None and since >= until:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="开始日期需要早于结束日期")
    sent = ConversationMessage.created_at
    window = [condition for condition in (
        sent >= since if since is not None else None,
        sent < until if until is not None else None,
    ) if condition is not None]
    in_range = func.sum(case((and_(*window), 1), else_=0)) if window else func.count(ConversationMessage.id)
    statement = (
        select(
            Conversation.session_id, Conversation.title, Conversation.subject_id,
            func.count(ConversationMessage.id).label("message_count"),
            func.min(sent).label("first_message_at"),
            func.max(sent).label("last_message_at"),
            in_range.label("messages_in_range"),
        )
        .join(ConversationMessage, ConversationMessage.conversation_id == Conversation.id)
        .group_by(Conversation.id, Conversation.session_id, Conversation.title, Conversation.subject_id)
    )
    if window:
        statement = statement.having(in_range > 0)
    chats = (await db.execute(statement)).all()
    subjects = {chat.subject_id for chat in chats}
    accounts = {
        row[0].profile_uuid: _item(row)
        for row in (await db.execute(
            _directory_query().where(UserAccount.profile_uuid.in_(subjects)))).all()
    } if subjects else {}
    logger.info("administrator %s listed all chats (since=%s, until=%s)",
                await audit_identity(db, caller.account), since, until)
    # A chat whose account is gone cannot be opened from here, so it is not listed.
    items = [
        AdminConversationOverviewItem(
            session_id=chat.session_id, title=chat.title, account=accounts[chat.subject_id],
            first_message_at=chat.first_message_at, last_message_at=chat.last_message_at,
            message_count=chat.message_count, messages_in_range=int(chat.messages_in_range or 0),
        )
        for chat in chats if chat.subject_id in accounts
    ]
    items.sort(key=lambda item: item.last_message_at, reverse=True)
    return AdminConversationOverview(conversations=items)


@router.get("/{account_id}/conversations", response_model=AdminConversationTimeline)
async def read_account_conversations(
    account_id: int,
    caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminConversationTimeline:
    """Read-only transcript of every chat an account has had. Nothing is written."""
    from .conversations import _detail

    row = await _directory_row_or_404(db, account_id)
    target = row[0]
    chats = (await db.execute(
        select(Conversation)
        .where(Conversation.subject_id == target.profile_uuid)
        .order_by(Conversation.created_at, Conversation.id)
    )).scalars().all()
    logger.info("administrator %s read the chats of %s",
                await audit_identity(db, caller.account), await audit_identity(db, target))
    return AdminConversationTimeline(account=_item(row), conversations=[_detail(c) for c in chats])


class AdminMessageDebug(BaseModel):
    """What the 调试详情 panels of one saved reply need beyond the transcript itself."""

    knowledge_references: KnowledgeReferences
    request_records: MessageRequests


@router.get("/{account_id}/messages/{message_id}/debug", response_model=AdminMessageDebug)
async def read_account_message_debug(
    account_id: int,
    message_id: int,
    response: Response,
    _caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminMessageDebug:
    """Saved knowledge chunks, mediator advice and model requests of one reply. Nothing is written."""
    from ..request_records import request_records

    response.headers["Cache-Control"] = "private, no-store"
    target = (await _directory_row_or_404(db, account_id))[0]
    # Join through the account's own chats: a foreign or deleted message reveals nothing.
    conversation = (await db.execute(
        select(Conversation)
        .join(ConversationMessage, ConversationMessage.conversation_id == Conversation.id)
        .where(ConversationMessage.id == message_id,
               ConversationMessage.role == "assistant",
               Conversation.subject_id == target.profile_uuid)
    )).scalar_one_or_none()
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到这条回复")
    metadata = (await db.execute(
        select(AIExecutionEvent.event_metadata)
        .where(AIExecutionEvent.assistant_message_id == message_id,
               AIExecutionEvent.stage == "main_generation",
               AIExecutionEvent.subject_id == target.profile_uuid)
        .order_by(AIExecutionEvent.id.desc()).limit(1)
    )).scalar_one_or_none()
    saved = (metadata or {}).get("knowledge_references")
    return AdminMessageDebug(
        knowledge_references=KnowledgeReferences.model_validate(saved) if saved else KnowledgeReferences(),
        request_records=(await request_records(db, conversation, message_id=message_id))[message_id],
    )


SHARE_BUSY = "这段对话正在生成或保存回复，请稍后再创建分享链接。"


@router.post("/{account_id}/shares", response_model=ConversationShareCreated, status_code=status.HTTP_201_CREATED)
async def share_account_conversation(
    account_id: int,
    payload: AdminShareCreate,
    response: Response,
    caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    store: SessionStore = Depends(get_session_store),
) -> ConversationShareCreated:
    """Freeze a run of one chat's messages, with their debug details, behind a link.

    The same snapshot an administrator gets when sharing a conversation of their
    own, taken from a chat of ``account_id`` and cut down to the picked run.
    Anyone holding the link can read it without signing in.
    """
    from .shares import _admin_messages, _headers, _publish

    _headers(response)
    row = await _directory_row_or_404(db, account_id)
    target, research_id = row[0], row[3]
    actor_name = await audit_identity(db, caller.account)
    target_name = await audit_identity(db, target)
    owned = (Conversation.session_id == payload.session_id, Conversation.subject_id == target.profile_uuid)
    if await db.scalar(select(Conversation.id).where(*owned)) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到这段对话")
    # As when an owner shares: end this read transaction, so the reload under the
    # turn lock sees the newest transcript. Rows loaded above are not used again.
    await db.rollback()
    lock = await store.get_turn_lock(payload.session_id)
    if lock.locked() or has_pending_routing(payload.session_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SHARE_BUSY)
    async with lock:
        if has_pending_routing(payload.session_id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SHARE_BUSY)
        conversation = (await db.execute(
            select(Conversation).where(*owned).with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if conversation is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到这段对话")
        ids = [message.id for message in conversation.messages]
        if payload.first_message_id not in ids or payload.last_message_id not in ids:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到所选的消息，请重新打开聊天记录后再试")
        low, high = sorted((ids.index(payload.first_message_id), ids.index(payload.last_message_id)))
        # Unlike an owner's share, a turn the member left unanswered is no reason to
        # refuse: the administrator cannot finish it, and the run is frozen as saved.
        # The page names the member by research ID only, never by login, nickname or phone.
        title = " · ".join(filter(None, (research_id, conversation.title or "未命名对话")))
        snapshot = AdminConversationShareSnapshot(
            title=title if high - low + 1 == len(ids) else f"{title}（节选）",
            created_at=datetime.now(timezone.utc),
            messages=[message.model_copy(update={"id": index}) for index, message in enumerate(
                (await _admin_messages(db, conversation))[low:high + 1], start=1)],
        )
        created = await _publish(db, conversation, snapshot)
    logger.warning("administrator %s published share %s: %d messages of conversation %s of %s",
                   actor_name, created.id, created.message_count, payload.session_id, target_name)
    return created


@router.patch("/{account_id}/role", response_model=AdminAccountItem)
async def grant_admin_role(
    account_id: int,
    _payload: AdminRoleGrant,
    caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminAccountItem:
    target = (
        await db.execute(select(UserAccount).where(UserAccount.id == account_id))
    ).scalar_one_or_none()
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="找不到该账号"
        )

    settings = (
        await db.execute(
            select(AccountSettings).where(AccountSettings.account_id == target.id)
        )
    ).scalar_one_or_none()
    if settings is None:
        settings = AccountSettings(account_id=target.id, role="admin")
        db.add(settings)
    else:
        settings.role = "admin"
    await db.commit()

    actor_name = await audit_identity(db, caller.account)
    target_name = await audit_identity(db, target)
    logger.warning("administrator %s granted admin role to %s", actor_name, target_name)

    row = (await db.execute(_directory_query().where(UserAccount.id == target.id))).one()
    return _item(row)


@router.put("/{account_id}/research-id", response_model=AdminAccountItem)
async def set_research_id(
    account_id: int,
    payload: AdminResearchIdUpdate,
    caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminAccountItem:
    """Assign, change or clear (null) one account's research ID."""
    if await db.get(UserAccount, account_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该账号")
    current = await db.get(ResearchParticipant, account_id)
    research_id = payload.research_id
    if research_id is None:
        if current is not None:
            await db.delete(current)
    else:
        taken = await db.scalar(select(ResearchParticipant.account_id).where(
            ResearchParticipant.research_id == research_id, ResearchParticipant.account_id != account_id))
        if taken is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"研究编号 {research_id} 已分配给其他账号")
        if current is None:
            db.add(ResearchParticipant(account_id=account_id, research_id=research_id))
        else:
            current.research_id = research_id
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"研究编号 {research_id} 已分配给其他账号") from None
    logger.info("administrator %s set research id for account %s", caller.account.id, account_id)
    row = (await db.execute(_directory_query().where(UserAccount.id == account_id))).one()
    return _item(row)


async def _purge_measurements(db: AsyncSession, profile_uuid: str) -> None:
    ids = select(DailyMeasurement.id).where(DailyMeasurement.subject_id == profile_uuid)
    await db.execute(delete(DailyMeasurementRevision).where(DailyMeasurementRevision.measurement_id.in_(ids)))
    await db.execute(delete(DailyMeasurement).where(DailyMeasurement.subject_id == profile_uuid))


async def _purge_account_business_data(db: AsyncSession, *, profile_uuid: str) -> None:
    """Delete all subject-scoped V2/business rows before the login account.

    ``user_accounts.profile_uuid`` intentionally has no FK to the externally
    owned business schema.  Deleting only the login row would therefore leave
    conversations, targets and clinical records behind.  IDs are collected
    first so the child tables can be deleted in FK order, including goals that
    were shared between chats owned by the same account.
    """
    tables = v2_schema.tables
    from ..goal_card_workspace import delete_user_cards
    await delete_user_cards(db, profile_uuid)
    if get_settings().database_schema_version != "v2":
        # Local/legacy installations do not have the V2 tables.  Keep the
        # same deletion contract there using the externally-owned ORM models.
        conversation_ids = list((await db.execute(select(Conversation.id).where(
            Conversation.subject_id == profile_uuid))).scalars())
        entry_ids = list((await db.execute(select(AssessmentEntry.id).where(
            AssessmentEntry.subject_id == profile_uuid))).scalars())
        telemetry_filters = [AIExecutionEvent.subject_id == profile_uuid]
        if conversation_ids:
            telemetry_filters.append(AIExecutionEvent.conversation_id.in_(conversation_ids))
        await db.execute(delete(AIExecutionEvent).where(or_(*telemetry_filters)))
        if conversation_ids:
            await db.execute(delete(ConversationReplyEffort).where(
                ConversationReplyEffort.conversation_id.in_(conversation_ids)))
            await db.execute(delete(ConversationModuleProgress).where(
                ConversationModuleProgress.conversation_id.in_(conversation_ids)))
            await db.execute(delete(ConversationRuntimeState).where(
                ConversationRuntimeState.conversation_id.in_(conversation_ids)))
            await db.execute(delete(ConversationMessage).where(
                ConversationMessage.conversation_id.in_(conversation_ids)))
            await db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
        for model in (ModuleFourRecord, ModuleThreeRecord, ModuleTwoRecord,
                      ModuleOneRecord, InteractionStatus, RiskMonitoring):
            await db.execute(delete(model).where(model.user_id == profile_uuid))
        if entry_ids:
            await db.execute(delete(ActivityLog).where(ActivityLog.entry_id.in_(entry_ids)))
        await db.execute(delete(AssessmentEntry).where(AssessmentEntry.subject_id == profile_uuid))
        await _purge_measurements(db, profile_uuid)
        await db.execute(delete(ProfileExtension).where(ProfileExtension.profile_uuid == profile_uuid))
        await db.execute(delete(UserProfile).where(UserProfile.uuid == profile_uuid))
        return
    goal_ids = list((await db.execute(select(tables["pa_goals"].c.id).where(
        tables["pa_goals"].c.user_id == profile_uuid))).scalars())
    cycle_ids = list((await db.execute(select(tables["pa_cycles"].c.id).where(
        tables["pa_cycles"].c.goal_id.in_(goal_ids)))).scalars()) if goal_ids else []
    plan_ids = list((await db.execute(select(tables["module_two_record"].c.id).where(
        tables["module_two_record"].c.goal_id.in_(goal_ids)))).scalars()) if goal_ids else []
    review_ids = list((await db.execute(select(tables["module_four_record"].c.id).where(
        tables["module_four_record"].c.cycle_id.in_(cycle_ids)))).scalars()) if cycle_ids else []

    conversations = list((await db.execute(select(Conversation.id, Conversation.session_id).where(
        Conversation.subject_id == profile_uuid))).all())
    conversation_ids = [row.id for row in conversations]
    message_ids = list((await db.execute(select(ConversationMessage.id).where(
        ConversationMessage.conversation_id.in_(conversation_ids)))).scalars()) if conversation_ids else []
    entry_ids = list((await db.execute(select(AssessmentEntry.id).where(
        AssessmentEntry.subject_id == profile_uuid))).scalars())

    from ..activity_attribution import delete_activity_dependencies
    await delete_activity_dependencies(db, user_id=profile_uuid)

    # Logs and review details point at rows that are removed below.  Remove
    # them first; telemetry is account-scoped and must not outlive the account.
    logs = tables["ai_decision_logs"]
    log_filters = []
    if conversation_ids:
        log_filters.append(logs.c.conversation_id.in_(conversation_ids))
    if goal_ids:
        log_filters.append(logs.c.goal_id.in_(goal_ids))
    if cycle_ids:
        log_filters.append(logs.c.cycle_id.in_(cycle_ids))
    if log_filters:
        await db.execute(delete(logs).where(or_(*log_filters)))
    review_details = tables["pa_review_details"]
    review_filters = []
    if review_ids:
        review_filters.append(review_details.c.review_id.in_(review_ids))
    if message_ids:
        review_filters.append(review_details.c.source_message_id.in_(message_ids))
    if review_filters:
        await db.execute(delete(review_details).where(or_(*review_filters)))

    telemetry_filters = [AIExecutionEvent.subject_id == profile_uuid]
    if conversation_ids:
        telemetry_filters.append(AIExecutionEvent.conversation_id.in_(conversation_ids))
    if message_ids:
        telemetry_filters.append(AIExecutionEvent.assistant_message_id.in_(message_ids))
    if conversations:
        telemetry_filters.append(AIExecutionEvent.session_id.in_([row.session_id for row in conversations]))
    await db.execute(delete(AIExecutionEvent).where(or_(*telemetry_filters)))
    if conversation_ids:
        await db.execute(delete(ConversationReplyEffort).where(
            ConversationReplyEffort.conversation_id.in_(conversation_ids)))
        await db.execute(delete(ConversationModuleProgress).where(
            ConversationModuleProgress.conversation_id.in_(conversation_ids)))
        await db.execute(delete(ConversationRuntimeState).where(
            ConversationRuntimeState.conversation_id.in_(conversation_ids)))
        await db.execute(delete(ConversationMessage).where(
            ConversationMessage.conversation_id.in_(conversation_ids)))
        await db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))

    if review_ids:
        await db.execute(delete(tables["module_four_record"]).where(
            tables["module_four_record"].c.id.in_(review_ids)))
    if cycle_ids:
        await db.execute(delete(tables["pa_cycle_progress"]).where(
            tables["pa_cycle_progress"].c.cycle_id.in_(cycle_ids)))
        await db.execute(delete(tables["clinical_record_cycle_links"]).where(
            tables["clinical_record_cycle_links"].c.cycle_id.in_(cycle_ids)))
    if plan_ids:
        await db.execute(delete(tables["pa_plan_details"]).where(
            tables["pa_plan_details"].c.plan_id.in_(plan_ids)))
    if goal_ids:
        await db.execute(delete(tables["module_three_record"]).where(
            tables["module_three_record"].c.goal_id.in_(goal_ids)))
        await db.execute(delete(tables["module_two_record"]).where(
            tables["module_two_record"].c.goal_id.in_(goal_ids)))
        await db.execute(delete(tables["pa_goal_details"]).where(
            tables["pa_goal_details"].c.goal_id.in_(goal_ids)))
        await db.execute(delete(tables["pa_activity_events"]).where(
            or_(tables["pa_activity_events"].c.user_id == profile_uuid,
                tables["pa_activity_events"].c.goal_id.in_(goal_ids))))
        # Self-referential goal links must be cleared before deleting rows.
        await db.execute(update(tables["pa_goals"]).where(
            tables["pa_goals"].c.id.in_(goal_ids)).values(
                replaced_by_goal_id=None, current_plan_record_id=None,
                module_one_record_id=None))
        await db.execute(delete(tables["pa_cycles"]).where(
            tables["pa_cycles"].c.id.in_(cycle_ids)))
        await db.execute(delete(tables["pa_goals"]).where(
            tables["pa_goals"].c.id.in_(goal_ids)))

    await db.execute(delete(tables["pa_activity_events"]).where(
        tables["pa_activity_events"].c.user_id == profile_uuid))
    for name in ("ba_memory", "user_activity_constraints"):
        table = tables[name]
        await db.execute(update(table).where(table.c.user_id == profile_uuid).values(
            supersedes_id=None))

    for name in ("user_activity_constraints", "user_preferences",
                 "user_supporters", "ba_memory",
                 "user_module_one_state", "module_one_record"):
        table = tables[name]
        await db.execute(delete(table).where(table.c.user_id == profile_uuid))
    await db.execute(delete(InteractionStatus).where(InteractionStatus.user_id == profile_uuid))
    await db.execute(delete(RiskMonitoring).where(RiskMonitoring.user_id == profile_uuid))
    for table in (push_schema.tables["pa_push_devices"],
                  push_schema.tables["pa_push_deliveries"],
                  push_schema.tables["pa_push_checks"]):
        await db.execute(delete(table).where(table.c.user_id == profile_uuid))
    if entry_ids:
        await db.execute(delete(ActivityLog).where(ActivityLog.entry_id.in_(entry_ids)))
    await db.execute(delete(AssessmentEntry).where(AssessmentEntry.subject_id == profile_uuid))
    await _purge_measurements(db, profile_uuid)
    await db.execute(delete(ProfileExtension).where(ProfileExtension.profile_uuid == profile_uuid))
    # user_profile is owned by the legacy business schema, but this account is
    # its sole identity owner. Remove the profile after all subject rows.
    await db.execute(delete(tables["user_profile"]).where(
        tables["user_profile"].c.uuid == profile_uuid))


# Accepted in place of the acting admin's own password when deleting an account.
DELETE_MASTER_KEY = "bacoach_delete"


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_account(
    account_id: int,
    payload: AdminAccountDelete,
    caller: CallerIdentity = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    store: SessionStore = Depends(get_session_store),
) -> None:
    """Permanently remove another account and its subject-scoped records."""
    if not (hmac.compare_digest(payload.password.encode(), DELETE_MASTER_KEY.encode())
            or verify_password(caller.account.password_hash, payload.password)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="密码不正确，未删除账号")
    target = (await db.execute(select(UserAccount).where(
        UserAccount.id == account_id).with_for_update())).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该账号")
    if target.id == caller.account.id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="不能删除当前登录的管理员账号")

    # A delayed router can otherwise append a message after the purge. Wait
    # for each known session, then reset its in-memory copy after the commit.
    sessions = list((await db.execute(select(Conversation.session_id).where(
        Conversation.subject_id == target.profile_uuid))).scalars())
    for session_id in sessions:
        await wait_for_pending_routing(session_id)

    actor_name = await audit_identity(db, caller.account)
    target_name = await audit_identity(db, target)
    await _purge_account_business_data(db, profile_uuid=target.profile_uuid)
    # Frees the research ID for reuse even where the FK cascade is not enforced.
    await db.execute(delete(ResearchParticipant).where(ResearchParticipant.account_id == target.id))
    await db.execute(delete(AccountPhone).where(AccountPhone.account_id == target.id))
    await db.delete(target)
    await db.commit()
    for session_id in sessions:
        await store.reset(session_id)
    logger.warning("administrator %s permanently deleted account %s", actor_name, target_name)
