"""Validate an explicit resend; never silently replay unknown or completed turns."""
from datetime import datetime
from typing import NamedTuple

from fastapi import HTTPException
from sqlalchemy import select
from .models import Conversation, ConversationMessage


class ResumeTarget(NamedTuple):
    message_id: int
    conversation_id: int
    created_at: datetime
    # The reply cut off by a failure, which the new reply replaces.
    interrupted_reply_id: int | None = None


async def _last_message(db, conversation_id):
    return await db.scalar(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conversation_id)
        .order_by(ConversationMessage.position.desc()).limit(1))


async def _unanswered_tail(db, conversation_id):
    """``(user message, cut-off reply or None)`` when the chat ends unanswered.

    A reply the user stopped partway counts as an answer; one cut off by an
    error, timeout or lost connection does not.
    """
    from .conversation_store import RESUMABLE_REPLY_CODES
    last = await _last_message(db, conversation_id)
    if last is None:
        return None, None
    if last.role == "user":
        return last, None
    if last.role != "assistant" or last.error_code not in RESUMABLE_REPLY_CODES:
        return None, None
    user = await db.scalar(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conversation_id,
        ConversationMessage.position == last.position - 1, ConversationMessage.role == "user"))
    return (user, last) if user is not None else (None, None)


async def resume_target(db, request, subject_id):
    """The user's last message, still without a full reply, that this stream answers."""
    if request.resume_of_message_id is None:
        return None
    if (not subject_id or not request.session_id or request.metadata or request.module
            or request.retry_of_message_id is not None):
        raise HTTPException(400, "无法补上这条消息的回复，请重新打开对话。")
    conversation = await db.scalar(select(Conversation).where(
        Conversation.session_id == request.session_id, Conversation.subject_id == subject_id))
    if conversation is None:
        raise HTTPException(404, "对话不存在。")
    user, interrupted = await _unanswered_tail(db, conversation.id)
    if user is None or user.id != request.resume_of_message_id or user.content != request.message:
        raise HTTPException(409, "这条消息已经有回复，或后面已有新消息。")
    return ResumeTarget(user.id, conversation.id, user.created_at, interrupted.id if interrupted else None)


async def still_unanswered(db, target):
    """Re-read under the turn lock: another tab may have answered meanwhile."""
    user, _ = await _unanswered_tail(db, target.conversation_id)
    return user is not None and user.id == target.message_id


async def validate_retry(db, request, subject_id):
    if request.retry_of_message_id is None:
        return
    if not subject_id or not request.session_id or request.metadata or request.module:
        raise HTTPException(400, "无法重试这条消息，请重新核对对话记录。")
    conversation = await db.scalar(select(Conversation).where(
        Conversation.session_id == request.session_id, Conversation.subject_id == subject_id))
    if conversation is None:
        raise HTTPException(404, "对话不存在。")
    messages = (await db.scalars(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conversation.id).order_by(ConversationMessage.position))).all()
    users = [m for m in messages if m.role == "user"]
    if not users or users[-1].id != request.retry_of_message_id or users[-1].content != request.message:
        raise HTTPException(409, "对话已有新消息，请查看最新记录，不要重复重试旧问题。")
    target = users[-1]
    if any(m.role == "assistant" and m.position == target.position + 1 and m.content.strip()
           and not m.error_code for m in messages):
        raise HTTPException(409, "这条问题已经有完整回复，请查看最新记录。")
