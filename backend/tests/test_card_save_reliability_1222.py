"""2026-12-22: three ways the background card save got stuck on goal_proposal.

On 2026-12-20 the model left out or misnamed goal_proposal on every save, was
told only "selection_extraction_missing", and the card the user had submitted
never became a draft. The submitted core form now states the choice, a rejected
call names the wrong fields, and the save has its own model setting.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import Settings
from app.database_v2_schema import metadata as schema
from app.generation_policy import FLASH_MODEL, KIMI_MODEL
from app.goal_card_workspace import submission_text
from app.goal_contract import form_goal_proposal, proposal_evidence
from app.pa_background import background_provider
from app.pa_card_tools import argument_errors, definitions
from app.providers.deepseek import DeepSeekProvider
from test_goal_card_interaction import enable_form, invoke, open_primary, submit_form  # noqa: F401
from test_goal_overview import goal_api  # noqa: F401
from test_model_switch_1221 import ark_settings

SAVE = next(t["function"]["parameters"] for t in definitions("module_2") if t["function"]["name"] == "save_pa_card")
CORRECT = {"selection_status": "selected", "selection_role": "core", "goal_kind": "primary",
           "selection_quote": "活动：散步", "activity_quote": "散步"}


async def rows(db, name):
    await db.rollback()
    return [dict(r) for r in (await db.execute(select(schema.tables[name]))).mappings()]


async def save(executor, activity, proposal):
    return await invoke(executor, "save_pa_card",
                        data={"target_activity_content": activity, "goal_proposal": proposal})


# ---- the submitted form states the choice ---------------------------------

@pytest.mark.parametrize("proposal", [
    None,
    {"activity_content": "散步"},
    {"selection_role": "primary", "kind": "core", "selection_source": "form"},
    {**CORRECT, "selection_quote": "用户没说过的话"},
])
async def test_submitted_core_form_supplies_a_missing_or_misfilled_choice(goal_api, proposal):
    client, db, _ = goal_api
    _, _, card = await open_primary(db)
    submitted, executor, _ = await submit_form(client, db, card, {"activity_content": "散步"})
    form_id = submitted.id
    result = await save(executor, "去散步", proposal)
    assert result["status"] == "draft_saved" and result["confirmed"] is False, result
    plan, = await rows(db, "module_two_record")
    assert plan["activity_content"] == "散步" and plan["record_status"] == "draft"
    detail = next(d for d in await rows(db, "pa_goal_details") if d["goal_id"] == plan["goal_id"])
    assert detail["source_message_id"] == form_id and detail["goal_kind"] == "primary"
    assert detail["evidence"]["selection_quote"] == "活动：散步"


@pytest.mark.parametrize("answer,status", [
    ({"selection_status": "not_expressed"}, "blocked"),
    ({"selection_status": "ambiguous"}, "blocked"),
    ({"selection_status": "retracted"}, "blocked"),
    ({"selection_role": "secondary"}, "saved_activity_context"),
    ({"selection_role": "trial"}, "saved_activity_context"),
])
async def test_the_models_explicit_answer_beats_the_form(goal_api, answer, status):
    client, db, _ = goal_api
    _, _, card = await open_primary(db)
    _, executor, _ = await submit_form(client, db, card, {"activity_content": "散步"})
    assert (await save(executor, "散步", {**CORRECT, **answer}))["status"] == status
    assert await rows(db, "module_two_record") == []


async def test_a_form_for_another_activity_is_not_used(goal_api):
    client, db, _ = goal_api
    _, _, card = await open_primary(db)
    _, executor, _ = await submit_form(client, db, card, {"activity_content": "羽毛球"})
    result = await save(executor, "平板支撑", {"activity_content": "平板支撑"})
    assert result["status"] == "blocked" and result["reason"] == "selection_extraction_missing"
    assert result["explanation"] == "选择证据需要从已有消息重新抽取"
    assert await rows(db, "module_two_record") == []


def said(message_id, content, role="user"):
    return SimpleNamespace(id=message_id, position=message_id, role=role, conversation_id=1, content=content)


def form(kind="primary", **fields):
    return submission_text("card", 1, kind, fields)


@pytest.mark.parametrize("messages", [
    [said(5, "开始吧")],                                                                 # no form
    [said(5, "开始吧"), said(6, form(schedule_text="明天"))],                              # no activity on it
    [said(5, "开始吧"), said(6, form("secondary", activity_content="散步"))],              # secondary card
    [said(5, "开始吧"), said(6, form(activity_content="散步"), role="assistant")],         # not the user's
    [said(4, form(activity_content="散步")), said(5, "开始吧")],                           # an earlier card's form
    [said(5, "开始吧"), said(6, form(activity_content="散步")), said(8, form(activity_content="骑车"))],  # replaced
])
def test_only_the_latest_core_form_of_the_open_card_counts(messages):
    assert form_goal_proposal(None, messages, "散步", opened_message_id=5) is None


def test_form_choice_passes_the_ordinary_source_check_and_keeps_the_direction():
    messages = [said(5, "开始吧"), said(6, form(activity_content="散步或者慢跑"))]
    choice = form_goal_proposal({"long_term_direction": "睡得好一点"}, messages, "慢跑", opened_message_id=5)
    assert choice["selection_message_id"] == 6 and choice["long_term_direction"] == "睡得好一点"
    assert proposal_evidence(choice, messages, "慢跑")["source_activity"] == "慢跑"


# ---- a rejected call names the wrong fields -------------------------------

@pytest.mark.parametrize("data,expected", [
    ({"goal_proposal": {"activity_content": "秘密", "selection_role": "primary"}}, [
        "data.goal_proposal 缺少 selection_status、goal_kind、selection_quote、activity_quote",
        "data.goal_proposal 里没有这些字段：activity_content",
        "data.goal_proposal.selection_role 只能填 core、secondary、trial"]),
    ({"goal_proposal": None, "barrier_coping_plan": {"text": "秘密"}}, [
        "data.barrier_coping_plan 的类型应为 array、null",
        "data.barrier_coping_plan[0] 缺少 barrier、plan",
        "data.barrier_coping_plan[0] 里没有这些字段：text"]),
    ({"goal_proposal": None, "barrier_coping_plan": [{"status": "not_applicable", "items": ["秘密"]}]}, [
        "data.barrier_coping_plan[0] 缺少 source_message_id、source_quote",
        "data.barrier_coping_plan[0] 里没有这些字段：items"]),
])
def test_argument_errors_name_fields_and_never_repeat_values(data, expected):
    errors = argument_errors({"state_version": 1, "data": {"target_activity_content": "秘密", **data}}, SAVE)
    assert errors == expected and "秘密" not in "".join(errors)


def test_a_correct_call_has_no_argument_errors():
    data = {"target_activity_content": "散步", "goal_proposal": CORRECT,
            "barrier_coping_plan": [{"barrier": "下雨", "plan": "室内走"}], "difficulty_rating": 3}
    assert argument_errors({"state_version": 1, "data": data}, SAVE) == []


async def test_the_rejection_the_model_reads_carries_the_field_names(goal_api):
    _, db, _ = goal_api
    _, executor, _ = await open_primary(db)      # card open, nothing submitted
    result = await save(executor, "散步", {"activity_content": "散步"})
    assert result["status"] == "blocked" and result["reason"] == "selection_extraction_missing"
    assert result["argument_errors"][0] == (
        "data.goal_proposal 缺少 selection_status、selection_role、goal_kind、selection_quote、activity_quote")
    broken = await executor.execute({"id": "x", "function": {"name": "save_pa_card", "arguments": "{"}})
    assert broken["argument_errors"] == ["参数必须是一个 JSON 对象"]
    assert (await invoke(executor, "get_pa_card")).get("argument_errors") is None


# ---- the save has its own model -------------------------------------------

@pytest.mark.parametrize("override,expected", [
    ({}, FLASH_MODEL),
    ({"pa_card_background_model": "deepseek-v4-1-flash"}, FLASH_MODEL),   # older names still request 1214
    ({"pa_card_background_model": KIMI_MODEL}, KIMI_MODEL),
    ({"pa_card_background_model": ""}, KIMI_MODEL),                       # empty follows the router model
])
def test_card_save_model_leaves_replies_and_routing_alone(override, expected):
    settings = ark_settings(**override)
    router = DeepSeekProvider(settings)
    worker = background_provider(SimpleNamespace(router_provider=router, settings=settings))
    assert worker.model == expected and worker.thinking_override is False
    assert router.model == settings.deepseek_model == settings.deepseek_router_model == KIMI_MODEL


def test_card_save_model_never_reaches_another_provider():
    class Other:
        name, model, supports_native_tools = "doubao", "main", True

        def with_thinking(self, enabled):
            return self

    settings = Settings(_env_file=None, doubao_router_model="doubao-router")
    assert background_provider(SimpleNamespace(router_provider=Other(), settings=settings)).model == "doubao-router"


async def test_goal_count_is_one_after_a_repeated_save(goal_api):
    client, db, _ = goal_api
    _, _, card = await open_primary(db)
    _, executor, _ = await submit_form(client, db, card, {"activity_content": "散步"})
    assert (await save(executor, "散步", None))["status"] == "draft_saved"
    again = await invoke(executor, "save_pa_card", data={
        "target_activity_content": "散步", "goal_proposal": None, "target_activity_location": "小区"})
    assert again["status"] == "draft_saved", again
    assert len(await rows(db, "module_two_record")) == 1
