"""A coping plan saved as one object instead of a list (production, 2026-12-18).

The model sent barrier_coping_plan as a lone object. The save stored it, the
completeness check (lists only) then reported the coping plan missing on every
later check, and the card could never reach the confirmation step.
"""
from types import SimpleNamespace

import pytest

from app.plan_contract import coping_items_as_list, missing_plan_fields, normalize_coping_evidence
from test_goal_card_interaction import (enable_form, invoke, message, open_primary,  # noqa: F401
    review, submit_form, tools)
from test_goal_overview import goal_api  # noqa: F401

BARRIER = "室外空地人多，有小孩在人群里穿梭，容易撞着"


def plan_with(coping):
    return {"activity_content": "散步", "schedule_text": "12.19", "difficulty_rating": 2,
        "difficulty_evidence": {"rating": {"value": 2, "message_id": 7, "quote": "难度2"}},
        "potential_barriers": [BARRIER], "barrier_coping_plan": coping}


@pytest.mark.parametrize("lone", [
    {"plan": "注意避让", "quote": "我想到的应对方式：注意避让", "barrier": BARRIER, "message_id": 10448},
    {"plan": "注意避让", "quote": "注意避让", "coping": "注意避让", "barrier": BARRIER, "message_id": 10440},
    {"quote": "注意避让", "coping": "注意避让", "barrier": BARRIER, "message_id": 10440},
])
def test_lone_production_shapes_become_the_list_the_check_reads(lone):
    assert missing_plan_fields(plan_with(lone)) == ["barrier_coping_plan"]
    fixed = coping_items_as_list(plan_with(lone))
    assert fixed["barrier_coping_plan"] == [{"barrier": BARRIER, "plan": "注意避让"}]
    assert missing_plan_fields(fixed) == []


@pytest.mark.parametrize("lone", [
    {"barrier": BARRIER, "plan": "注意避让", "coping": "换个时间去"},
    {"plan": "注意避让"},
    {"barrier": BARRIER, "plan": "  "},
    {"barrier": BARRIER, "plan": 3},
    {"barrier": BARRIER, "plan": {"text": "注意避让"}},
    {"barrier": BARRIER, "plan": ["注意避让"], "coping": ["注意避让"]},
    {"barrier": BARRIER},
    {},
])
def test_ambiguous_or_incomplete_lone_object_is_refused(lone):
    with pytest.raises(ValueError, match="^invalid_field_types: barrier_coping_plan$"):
        coping_items_as_list(plan_with(lone))


@pytest.mark.parametrize("coping", [[{"barrier": BARRIER, "plan": "注意避让"}], []])
def test_lists_and_absent_values_pass_through_unchanged(coping):
    values = plan_with(coping)
    assert coping_items_as_list(values) is values
    absent = {"activity_content": "散步"}
    assert coping_items_as_list(absent) is absent


def test_lone_no_barrier_assessment_still_goes_through_its_source_check():
    item = {"status": "not_applicable", "source_message_id": 42, "source_quote": "基本没有什么阻力"}
    values = {**plan_with(item), "potential_barriers": ["基本没有什么阻力"]}
    wrapped = coping_items_as_list(values)
    assert wrapped["barrier_coping_plan"] == [item]
    sources = [SimpleNamespace(id=42, role="user", content="基本没有什么阻力")]
    assert normalize_coping_evidence(wrapped, sources)["barrier_coping_plan"] == [item]
    with pytest.raises(ValueError, match="invalid_no_barrier_source"):
        normalize_coping_evidence(wrapped, [SimpleNamespace(id=42, role="user", content="下雨就不去")])


async def saved_with(client, db, lone):
    _, _, card = await open_primary(db)
    await submit_form(client, db, card, {"activity_content": "散步"})
    await message(db, "散步可以，接下来一起细化。", "assistant")
    text = "我选散步作为核心目标，明天晚饭后在小区走十分钟，先做一次，难度4分，下雨就在室内走。"
    user = await message(db, text)
    executor = tools(db, user.id)
    result = await invoke(executor, "save_pa_card", data={
        "target_activity_content": "散步", "schedule_text": "明天晚饭后", "target_activity_location": "小区",
        "target_activity_duration_minutes": 10, "difficulty_rating": 4,
        "difficulty_evidence": {"rating": {"message_id": user.id, "quote": "难度4分", "score_text": "4"}},
        "potential_barriers": ["下雨"], "barrier_coping_plan": lone,
        "goal_proposal": {"selection_status": "selected", "selection_role": "core", "goal_kind": "primary",
            "selection_message_id": user.id, "selection_quote": text, "activity_quote": "散步"}})
    return executor, result


async def test_save_tool_stores_a_lone_item_as_a_list_and_the_card_reaches_confirmation(goal_api):
    client, db, _ = goal_api
    executor, saved = await saved_with(client, db,
        {"barrier": "下雨", "plan": "室内走", "quote": "下雨就在室内走", "message_id": 1})
    assert saved["status"] == "draft_saved", saved
    snapshot = await invoke(executor, "get_pa_card")
    assert snapshot["draft"]["barrier_coping_plan"] == [{"barrier": "下雨", "plan": "室内走"}]
    checked = await review(executor, saved["goal_card"])
    assert checked["status"] == "ready_to_display", checked
    assert checked["goal_card"]["phase"] == "ready"


async def test_save_tool_refuses_an_unreadable_lone_item_with_the_existing_type_error(goal_api):
    client, db, _ = goal_api
    executor, saved = await saved_with(client, db, {"barrier": "下雨", "quote": "下雨就在室内走"})
    assert saved["status"] == "blocked", saved
    assert "invalid_field_types: barrier_coping_plan" in saved["reason"]
    assert (await invoke(executor, "get_pa_card"))["draft"] is None
