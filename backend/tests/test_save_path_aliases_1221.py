"""2026-12-21: key aliases and the card form as a difficulty source.

On 2026-12-20 every save in one conversation was rejected because the model
sent a form-typed score with no source, wrote source_quote for quote, or
wrote message_id/quote for source_message_id/source_quote. These keep every
source check: the quote must still be in that user's own message.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

from app.database_v2_schema import metadata as schema
from app.goal_card_workspace import submission_text
from app.goal_contract import difficulty_values
from app.models import ConversationMessage
from test_m2_time_and_card_readiness_1007 import (  # noqa: F401  (card_db is a fixture)
    SCHEDULE, call, card_db, executor, review, save_no_barrier)


def form(message_id, position, score, revision=2):
    fields = {"activity_content": "羽毛球", "schedule_text": "12.21", "difficulty_rating": score}
    return SimpleNamespace(id=message_id, position=position, role="user", conversation_id=1,
                           content=submission_text("card", revision, "primary", fields))


def said(message_id, position, content, role="user"):
    return SimpleNamespace(id=message_id, position=position, role=role, conversation_id=1, content=content)


def test_form_score_without_a_source_uses_the_latest_submitted_form():
    values = difficulty_values({"difficulty_rating": 4}, [said(1, 0, "我想打羽毛球"), form(2, 1, 4)])
    assert values["difficulty_rating"] == 4
    assert values["difficulty_evidence"]["rating"] == {
        "value": 4, "message_id": 2, "quote": "我评估的执行难度（0–10）：4", "score_text": "4"}


@pytest.mark.parametrize("messages", [
    [form(2, 1, 4)],                               # the form says 4, not 3
    [form(2, 1, 3), form(5, 4, 4)],                # a newer form changed it to 4
    [said(2, 1, "我评估的执行难度（0–10）：3")],      # typed in chat, not a form submission
    [said(2, 1, form(2, 1, 3).content, role="assistant")],   # the assistant's copy of a form
])
def test_form_fallback_needs_the_same_number_in_the_users_latest_form(messages):
    assert difficulty_values({"difficulty_rating": 3}, messages)["difficulty_rating"] is None


def test_flattened_source_quote_counts_as_the_quote():
    values = difficulty_values({"difficulty_rating": 2, "difficulty_evidence": {
        "score_text": "2", "source_quote": "2分吧"}}, [said(1, 0, "嗯"), said(7, 1, "2分吧")])
    assert values["difficulty_rating"] == 2
    assert values["difficulty_evidence"]["rating"]["message_id"] == 7


def test_source_prefixed_keys_inside_rating_count():
    values = difficulty_values({"difficulty_rating": 4, "difficulty_evidence": {"rating": {
        "source_message_id": 7, "source_quote": "难度4吧", "score_text": "4"}}}, [said(7, 0, "难度4吧")])
    assert values["difficulty_evidence"]["rating"]["message_id"] == 7


@pytest.mark.parametrize("evidence", [
    {"score_text": "2", "source_quote": "我说过2分"},                       # not in any user message
    {"rating": {"source_message_id": 8, "source_quote": "2分吧", "score_text": "2"}},  # assistant's words
])
def test_aliases_keep_the_source_check(evidence):
    messages = [said(7, 0, "嗯"), said(8, 1, "那就2分吧", role="assistant")]
    assert difficulty_values({"difficulty_rating": 2, "difficulty_evidence": evidence}, messages)["difficulty_rating"] is None


@pytest.mark.asyncio
async def test_review_accepts_message_id_and_quote_for_the_schedule_source(card_db):
    tools = executor(card_db)
    assert (await save_no_barrier(tools))["status"] == "draft_saved"
    result = await review(tools, schedule_source={"message_id": 101, "quote": SCHEDULE})
    assert result["status"] == "ready_to_display", result
    async with card_db() as db:
        card = (await db.execute(select(schema.tables["goal_card_workspaces"]))).mappings().one()
    assert card["review"]["schedule_source"] == {"source_message_id": 101, "source_quote": SCHEDULE}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [{"message_id": 201, "quote": SCHEDULE}, {"message_id": 102, "quote": "已了解"},
                                    {"message_id": 101, "quote": "不存在的时间原话"}])
async def test_schedule_alias_cannot_borrow_or_invent_a_source(card_db, source):
    assert (await review(executor(card_db), schedule_source=source))["status"] == "blocked"


@pytest.mark.asyncio
async def test_save_tool_stores_a_form_score_sent_without_a_source(card_db):
    async with card_db() as db:
        await db.execute(insert(ConversationMessage), {"id": 103, "conversation_id": 1, "position": 2,
            "role": "user", "content": form(103, 2, 4).content})
        await db.commit()
    tools = executor(card_db, boundary=103, assistant=None)
    snapshot = await call(tools, "get_pa_card", {})
    result = await call(tools, "save_pa_card", {"state_version": snapshot["state_version"],
        "data": {"target_activity_content": "打羽毛球", "goal_proposal": None, "difficulty_rating": 4}})
    assert result["status"] == "draft_saved", result
    async with card_db() as db:
        plan = (await db.execute(select(schema.tables["module_two_record"]))).mappings().one()
    assert plan["difficulty_rating"] == 4
    assert plan["difficulty_evidence"]["rating"]["message_id"] == 103
