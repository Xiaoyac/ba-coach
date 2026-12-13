"""Acceptance tests for M2->M4 transition, draft/confirmed separation, idempotent M4 closure,
card review sync status, extraction retry/recovery, and risk-gate context + telemetry.
"""
import dataclasses
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clinical_extraction import assess_risk_detailed
from app.database_v2_schema import metadata as schema
from app.graph.nodes import _extract_and_persist_module, _extract_module_data, risk_gate_node
from app.models import AccountSettings, AIExecutionEvent, AssessmentEntry, Conversation, ConversationMessage, UserAccount
from app.models_business import InteractionStatus
from app.pa_lifecycle import read_pa_cards
from app.program_confirmation import commit_confirmation
from app.providers.base import Completion
from app.router_agent import RouterDecision
from app.routing_modes import ROUTER_ONLY, apply_router_only_decision
from app.v2_workflow import clinical_context


@pytest_asyncio.fixture
async def acceptance_db(context):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(schema.create_all)
        for model in (Conversation, ConversationMessage, AIExecutionEvent, AssessmentEntry, UserAccount, AccountSettings, InteractionStatus):
            await connection.run_sync(model.__table__.create)
    async with maker() as db:
        await db.execute(insert(schema.tables["user_profile"]), {
            "uuid": "u-acc", "module1_done_flag": True,
        })
        await db.execute(insert(UserAccount), {"id": 1, "username": "member1", "password_hash": "x", "profile_uuid": "u-acc"})
        await db.execute(insert(AccountSettings), {"account_id": 1, "role": "user", "preferred_provider": "deepseek"})
        conv = Conversation(id=1, subject_id="u-acc", session_id="s-acc", title="Test")
        db.add(conv)
        await db.flush()
        db.add_all([
            ConversationMessage(id=10, conversation_id=1, role="user", content="确认今天下午在家跟练拉伸", position=1),
            ConversationMessage(id=11, conversation_id=1, role="assistant", content="好的，下午见", position=2),
            ConversationMessage(id=12, conversation_id=1, role="user", content="我上午已经做完拉伸了", position=3),
        ])
        await db.execute(insert(schema.tables["pa_goals"]), {
            "id": "g-1", "user_id": "u-acc", "title": "在家拉伸", "status": "active",
            "current_plan_record_id": 100, "created_from_conversation_id": 1,
        })
        await db.execute(insert(schema.tables["pa_cycles"]), {
            "id": "c-1", "user_id": "u-acc", "goal_id": "g-1", "ordinal": 1,
            "status": "waiting_execution", "module_two_record_id": 100,
        })
        await db.execute(insert(schema.tables["module_two_record"]), {
            "id": 100, "user_id": "u-acc", "goal_id": "g-1", "version_no": 1,
            "record_status": "confirmed", "confirmation_status": "confirmed",
            "confirmation_message_id": 10, "activity_content": "在家跟练拉伸",
            "schedule_text": "11月17日下午", "timezone": "Asia/Shanghai",
        })
        await db.execute(insert(schema.tables["conversation_runtime_states"]), {
            "conversation_id": 1, "current_module": "module_2", "active_goal_id": "g-1",
            "active_cycle_id": "c-1", "flow_status": "waiting_execution",
            "memory": {"routing_mode": ROUTER_ONLY}, "row_version": 5,
        })
        await db.commit()
    try:
        ctx = dataclasses.replace(
            context,
            sessionmaker=maker,
            settings=context.settings.model_copy(update={"database_schema_version": "v2", "risk_gate_enabled": True}),
        )
        yield maker, ctx
    finally:
        await engine.dispose()


async def test_m4_to_m2_held_when_stage_owned_by_tools_and_cycle_open(acceptance_db):
    maker, ctx = acceptance_db
    async with maker() as db:
        rt = schema.tables["conversation_runtime_states"]
        await db.execute(update(rt).where(rt.c.conversation_id == 1).values(current_module="module_4"))
        await db.commit()
    state = {
        "subject_id": "u-acc", "session_id": "s-acc", "user_message_id": 12,
        "routing_state": {
            "current_module": "module_4", "row_version": 5,
            "active_goal_id": "g-1", "active_cycle_id": "c-1",
        },
    }
    decision = RouterDecision(target_module="module_2", completed_steps=[], usage={}, reasoning_content="", model="deepseek-v4-1-flash")
    result = await apply_router_only_decision(state, ctx, decision, stage_owned_by_tools=True)
    assert result["current_module"] == "module_4"
    assert result["diagnostics"]["reason_code"] == "stage_owned_by_tools_m4_closure_pending"


async def test_clinical_context_separates_confirmed_plan_from_new_draft(acceptance_db):
    maker, _ = acceptance_db
    async with maker() as db:
        await db.execute(insert(schema.tables["module_two_record"]), {
            "id": 101, "user_id": "u-acc", "goal_id": "g-1", "version_no": 2,
            "record_status": "draft", "confirmation_status": "unconfirmed",
            "activity_content": "慢速拉伸", "schedule_text": "11月18日上午",
            "timezone": "Asia/Shanghai",
        })
        await db.commit()
    lines = await clinical_context(maker, "u-acc", "s-acc")
    joined = "\n".join(lines)
    assert "已确认的当前周期计划" in joined
    assert "11月17日下午" in joined
    assert "正在协商的新计划草稿" in joined
    assert "11月18日上午" in joined


async def test_read_pa_cards_shows_feedback_recorded_review_pending(acceptance_db):
    maker, _ = acceptance_db
    async with maker() as db:
        await db.execute(insert(schema.tables["module_four_record"]), {
            "id": 200, "user_id": "u-acc", "goal_id": "g-1", "cycle_id": "c-1",
            "record_status": "draft", "execution_result": 1, "scenario_type": "A",
        })
        await db.commit()
        goals = (await db.execute(select(schema.tables["pa_goals"]).where(schema.tables["pa_goals"].c.user_id == "u-acc"))).mappings().all()
        cards = await read_pa_cards(db, user_id="u-acc", goals=[dict(g) for g in goals])
    assert len(cards) == 1
    assert cards[0]["status"] == "active"
    assert cards[0]["review_sync_status"] == "feedback_recorded_review_pending"
    assert cards[0]["review_sync_label"] == "已反馈执行，复盘待完成/待保存"


async def test_idempotent_m4_closure_does_not_double_count(acceptance_db):
    maker, _ = acceptance_db
    async with maker() as db:
        rt = schema.tables["conversation_runtime_states"]
        await db.execute(update(rt).where(rt.c.conversation_id == 1).values(current_module="module_4"))
        await db.execute(insert(schema.tables["module_four_record"]), {
            "id": 201, "user_id": "u-acc", "goal_id": "g-1", "cycle_id": "c-1",
            "record_status": "draft", "execution_result": 1, "scenario_type": "A",
            "confirmation_message_id": 12,
        })
        await db.commit()
        conv = await db.get(Conversation, 1)
        msg = await db.get(ConversationMessage, 12)
        state = dict((await db.execute(select(rt).where(rt.c.conversation_id == 1))).mappings().one())
        pending = dict((await db.execute(select(schema.tables["module_four_record"]).where(schema.tables["module_four_record"].c.id == 201))).mappings().one())
        await commit_confirmation(db, conversation=conv, state=state, user_id="u-acc", pending=pending,
            message=msg, review_action=None, snapshot_hash="h1", source="native_pa_tool", boundary_message_id=12)
        await commit_confirmation(db, conversation=conv, state=state, user_id="u-acc", pending=pending,
            message=msg, review_action=None, snapshot_hash="h1", source="native_pa_tool", boundary_message_id=12)
        await db.commit()
        interaction = (await db.execute(select(InteractionStatus).where(InteractionStatus.user_id == "u-acc"))).scalar_one()
    assert interaction.full_m2_m3_m4_cycle_count == 1


async def test_extraction_empty_completion_retries_and_marks_recovery(acceptance_db):
    maker, _ = acceptance_db

    class EmptyOnceProvider:
        name = "deepseek"
        model = "kimi-k3"
        def __init__(self):
            self.calls = 0
        async def route_detailed(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return Completion(text="", model="kimi-k3", finish_reason=None)
            return Completion(text='{"execution_result": 1}', model="kimi-k3", finish_reason="stop")

    p1 = EmptyOnceProvider()
    data = await _extract_module_data(p1, maker, subject_id="u-acc", module="module_4",
        transcript="user: 我做完了", max_tokens=512, session_id="s-acc")
    assert p1.calls == 2
    assert data == {"execution_result": 1}

    class AlwaysEmptyProvider:
        name = "deepseek"
        model = "kimi-k3"
        async def route_detailed(self, **kwargs):
            return Completion(text="", model="kimi-k3", finish_reason=None)

    await _extract_and_persist_module(AlwaysEmptyProvider(), maker, subject_id="u-acc", module="module_4",
        transcript="user: 我做完了", max_tokens=512, reuse_latest=True, cycle_id="c-1",
        session_id="s-acc", evidence_turn_id=12)
    async with maker() as db:
        rt = schema.tables["conversation_runtime_states"]
        mem = await db.scalar(select(rt.c.memory).where(rt.c.conversation_id == 1))
    assert mem["pending_extraction_recovery"]["status"] == "failed_pending_recovery"
    assert mem["pending_extraction_recovery"]["module"] == "module_4"


async def test_risk_gate_passes_context_and_logs_raw_verdict(acceptance_db):
    maker, ctx = acceptance_db

    class CapturingScreener:
        name = "deepseek"
        model = "deepseek-v4-1-flash"
        def __init__(self):
            self.prompts = []
        async def route_detailed(self, **kwargs):
            self.prompts.append((kwargs.get("system"), kwargs.get("user")))
            return Completion(text='{"risk_status": 0}', model="deepseek-v4-1-flash", finish_reason="stop", request_id="req-rg-1")

    screener = CapturingScreener()
    local_ctx = dataclasses.replace(ctx, router_provider=screener)
    runtime = SimpleNamespace(context=local_ctx)
    state = {
        "subject_id": "u-acc", "session_id": "s-acc", "user_message_id": 12,
        "user_input": "今晚吧，等下就去",
        "history": [
            {"role": "assistant", "content": "你打算什么时候去河边散步呢？"},
            {"role": "user", "content": "今天有点累"},
        ],
    }
    res = await risk_gate_node(state, runtime)
    assert res["risk"] is None
    assert "河边散步" in screener.prompts[0][1]
    assert "教练（仅作语境参考，非用户意图）" in screener.prompts[0][1]
    async with maker() as db:
        ev = (await db.execute(select(AIExecutionEvent).where(AIExecutionEvent.provider_request_id == "req-rg-1"))).scalar_one()
    assert ev.event_metadata["raw_risk_status"] == 0
    assert ev.event_metadata["diverted"] is False
    assert ev.event_metadata["context_turn_count"] == 2
