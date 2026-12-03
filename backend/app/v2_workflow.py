"""V2 workflow authority, scoped by user and execution cycle."""
import json
import re
from sqlalchemy import select, update, insert, func
from .database_v2_schema import metadata as schema
from .models import Conversation, ConversationMessage
from .v2_repository import new_id, now, owned_goal, reply_memories, create_goal, start_cycle
from .workflow_contract import MODULE_STEP_KEYS
from .temporal_evidence import normalize_plan_time


async def runtime_for(db, session_id):
    conversation = (await db.execute(select(Conversation).where(Conversation.session_id == session_id))).scalar_one_or_none()
    if not conversation:
        return None, None
    rt = schema.tables["conversation_runtime_states"]
    state = (await db.execute(select(rt).where(rt.c.conversation_id == conversation.id))).mappings().one_or_none()
    from .goal_scope import scoped_runtime
    return conversation, await scoped_runtime(db, conversation, state)


def fresh_m1(state):
    """An explicit new M1 run owns its evidence until its first confirmation."""
    return bool(state and state.get("current_module") == "module_1"
                and (state.get("memory") or {}).get("fresh_m1") is True)


async def m1_draft(db, user_id, *, state, session_id=None):
    """Keep an administrator's new M1 separate from earlier draft evidence."""
    records = schema.tables["module_one_record"]
    rows = (await db.execute(select(records).where(records.c.user_id == user_id,
        records.c.record_status == "draft").order_by(
            records.c.created_at.desc(), records.c.id.desc()))).mappings().all()
    from .m1_contract import contract_for
    if session_id is None and state:
        session_id = await db.scalar(select(Conversation.session_id).where(
            Conversation.id == state["conversation_id"]))
    from .goal_scope import isolated
    if fresh_m1(state) or await isolated(db, user_id):
        return next((row for row in rows if contract_for(row).get("session_id") == session_id), None)
    for row in rows:
        source = contract_for(row).get("session_id")
        if source and source != session_id:
            _, owner_state = await runtime_for(db, source)
            if fresh_m1(owner_state):
                continue  # An old tab cannot borrow or overwrite a new M1 draft.
        return row
    return None


async def load_workflow(maker, session_id):
    async with maker() as db:
        conversation, state = await runtime_for(db, session_id)
        steps = {module: [] for module in MODULE_STEP_KEYS}
        if not conversation or not state:
            return steps, None
        m1 = schema.tables["user_module_one_state"]
        from .goal_scope import m1_state
        one = await m1_state(db, conversation.subject_id, conversation.id)
        if fresh_m1(state):
            from .m1_contract import contract_for
            pending = await m1_draft(db, conversation.subject_id, state=state, session_id=session_id)
            steps["module_1"] = contract_for(pending).get("completed_steps", [])
        elif one:
            steps["module_1"] = one["completed_steps"]
        progress = schema.tables["pa_cycle_progress"]
        row = (await db.execute(select(progress).where(progress.c.cycle_id == state["active_cycle_id"]))).mappings().one_or_none()
        if row:
            for n in (2, 3, 4):
                steps[f"module_{n}"] = row[f"module_{n}_steps"]
        if steps["module_4"]:
            from .m4_contract import previous_attempt
            reviews = schema.tables["module_four_record"]
            review = (await db.execute(select(reviews).where(
                reviews.c.cycle_id == state["active_cycle_id"]))).mappings().one_or_none()
            if review and await previous_attempt(db, review, conversation.id):
                steps["module_4"] = []
        return steps, state["active_cycle_id"]


async def current_cycle(db, session_id):
    _, state = await runtime_for(db, session_id)
    return state["active_cycle_id"] if state else None


async def module_extraction_is_current(
    db, *, conversation_id, state, module, assistant_message_id=None,
    following_user_message_id=None, following_assistant_message_id=None,
):
    """Whether source-validated extraction belongs to the current boundary."""
    if module not in {"module_2", "module_3", "module_4"}:
        return True
    freshness = (state["memory"] or {}).get("module_extraction_freshness", {}).get(module, {})
    source_message_id = freshness.get("assistant_message_id")
    if source_message_id is None or freshness.get("cycle_id") != state["active_cycle_id"]:
        return False
    latest_row = (await db.execute(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conversation_id).order_by(
        ConversationMessage.position.desc(), ConversationMessage.id.desc()).limit(1))).scalar_one_or_none()
    if latest_row is None:
        return False
    if following_assistant_message_id is not None:
        # A detached confirmation may run after this turn's own reply is
        # durable. Only that exact adjacent pair is authorized, never merely
        # the latest user somewhere in the transcript.
        if (latest_row.id != following_assistant_message_id or latest_row.role != "assistant"
                or following_user_message_id is None):
            return False
        following_user = await db.get(ConversationMessage, following_user_message_id)
        if (not following_user or following_user.conversation_id != conversation_id
                or following_user.role != "user" or latest_row.position != following_user.position + 1):
            return False
        latest_row = following_user
    if latest_row.id == source_message_id:
        source_user_id = freshness.get("user_message_id")
        if source_user_id is not None and source_user_id != source_message_id:
            source_user = await db.get(ConversationMessage, source_user_id)
            return bool(latest_row.role == "assistant" and source_user
                and source_user.conversation_id == conversation_id and source_user.role == "user"
                and latest_row.position == source_user.position + 1
                and (assistant_message_id is None or assistant_message_id == source_message_id))
        expected_role = "user" if source_user_id is not None else "assistant"
        return bool(latest_row.role == expected_role
                    and (assistant_message_id is None or assistant_message_id == source_message_id)
                    and (freshness.get("user_message_id") is None
                         or freshness["user_message_id"] == source_message_id))
    # A confirmation command is submitted by the user immediately after the
    # assistant card that produced the fresh extraction.  At that point the
    # latest transcript row is necessarily the user message, so the ordinary
    # "latest == assistant" check would reject a valid pre-generation commit.
    if following_user_message_id is None or latest_row.id != following_user_message_id:
        return False
    source_row = (await db.execute(select(ConversationMessage).where(
        ConversationMessage.id == source_message_id,
        ConversationMessage.conversation_id == conversation_id,
        ConversationMessage.role == "assistant"))).scalar_one_or_none()
    return bool(source_row and latest_row.role == "user"
                and latest_row.position == source_row.position + 1
                and (assistant_message_id is None or assistant_message_id == source_message_id))


def _background_evidence_boundary(messages, *, user_message_id, assistant_message_id):
    """Return semantic sources through the user of an exact durable turn."""
    if len(messages) < 2:
        return None
    user, assistant = messages[-2:]
    if (user.id != user_message_id or user.role != "user"
            or assistant.id != assistant_message_id or assistant.role != "assistant"
            or assistant.conversation_id != user.conversation_id
            or assistant.position != user.position + 1):
        return None
    return messages[:-1]


async def record_steps(db, *, session_id, user_id, module, requested_target, steps, assistant_message_id,
                       revoked_steps=(), revocation_evidence=None, diagnostics=None, allow_transition=True):
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.update(policy="verified_contract", block_reasons=[])
    conversation, state = await runtime_for(db, session_id)
    if not conversation or conversation.subject_id != user_id or not state:
        raise ValueError("Conversation not found")
    profiles, rt = schema.tables["user_profile"], schema.tables["conversation_runtime_states"]
    await db.execute(select(profiles.c.uuid).where(profiles.c.uuid == user_id).with_for_update())
    state = (await db.execute(select(rt).where(rt.c.conversation_id == conversation.id).with_for_update())).mappings().one()
    from .goal_scope import scoped_runtime
    state = await scoped_runtime(db, conversation, state)
    if state["memory"].get("sandbox_mode") == "true":
        return requested_target, None
    latest_id = (await db.execute(select(ConversationMessage.id).where(
        ConversationMessage.conversation_id == conversation.id).order_by(
            ConversationMessage.position.desc()).limit(1))).scalar_one_or_none()
    if latest_id != assistant_message_id:
        diagnostics["block_reasons"] = ["已有更新轮次，本次路由结果已过期"]
        return state["current_module"], state["active_cycle_id"]
    # Never let a late router overwrite a goal selection or confirmed transition.
    if state["current_module"] != module:
        diagnostics["block_reasons"] = ["对话阶段已被更新，本次路由结果已过期"]
        return state["current_module"], state["active_cycle_id"]
    if state["flow_status"] in {"completed", "paused"}:
        diagnostics["block_reasons"] = ["当前流程已结束或暂停"]
        return module, state["active_cycle_id"]
    table = schema.tables["user_module_one_state"] if module == "module_1" else schema.tables["pa_cycle_progress"]
    key = table.c.user_id == user_id if module == "module_1" else table.c.cycle_id == state["active_cycle_id"]
    row = (await db.execute(select(table).where(key).with_for_update())).mappings().one_or_none()
    if row is None:
        if module != "module_1":
            return module, state["active_cycle_id"]
        await db.execute(insert(table), {"user_id": user_id, "completed_steps": []})
        row = {"completed_steps": [], "row_version": 0}
    column = "completed_steps" if module == "module_1" else module + "_steps"
    allowed = MODULE_STEP_KEYS[module]
    revoked = set(revoked_steps) & set(allowed) if revocation_evidence else set()
    merged = [s for s in allowed if s in (set(row[column] or []) | set(steps)) - revoked]
    m1_missing = []
    extraction_fresh = True
    if module == "module_1":
        from .m1_contract import contract_for, missing_m1_fields, reconcile_router_completion
        records = schema.tables["module_one_record"]
        pending = await m1_draft(db, user_id, state=state, session_id=session_id)
        contract = contract_for(pending)
        fresh = (contract.get("session_id") == session_id and assistant_message_id is not None
                 and contract.get("assistant_message_id") == assistant_message_id)
        if fresh and requested_target == "module_2" and set(allowed).issubset(steps) and not revoked:
            messages = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation.id).order_by(
                ConversationMessage.position, ConversationMessage.id))).scalars().all()
            turns = [(message.role, message.content) for message in messages if message.content]
            reviewed = reconcile_router_completion(contract, turns, session_id=session_id,
                                                   assistant_message_id=assistant_message_id)
            if reviewed:
                contract = reviewed
                values = {"event_experience": {**pending["event_experience"], "_m1_contract": contract},
                          "ba_explanation_status": "explained", "goal_setting_willingness": "willing"}
                await db.execute(update(records).where(records.c.id == pending["id"]).values(**values, updated_at=now()))
                pending = {**pending, **values}
                diagnostics["policy"] = "router_evidence_reconciled"
        # Router steps remain a full current snapshot.  The persistence layer
        # may carry forward individually revalidated M1 evidence, but a failed
        # extraction or a correction still leaves this gate stale/closed.
        merged = [s for s in allowed if s in contract.get("completed_steps", []) and s not in revoked] if fresh else []
        m1_missing = missing_m1_fields(pending, session_id) if fresh else ["m1_evidence_refresh"]
    if module in {"module_2", "module_3", "module_4"}:
        # The draft is intentionally accumulated, but its readiness is not:
        # every confirmation-capable turn needs a source-validated extraction
        # from that exact assistant turn.  If extraction failed after a user
        # correction, the old draft remains visible but cannot carry old
        # router steps or confirmation readiness forward.
        extraction_fresh = await module_extraction_is_current(db, conversation_id=conversation.id,
            state=state, module=module, assistant_message_id=assistant_message_id)
        if not extraction_fresh:
            merged = []
    if module == "module_4":
        from .m4_contract import contract_for, missing_fields
        reviews, followups = schema.tables["module_four_record"], schema.tables["pa_review_details"]
        pending = (await db.execute(select(reviews).where(reviews.c.cycle_id == state["active_cycle_id"],
            reviews.c.record_status == "draft"))).mappings().one_or_none()
        contract = contract_for(pending)
        fresh_contract = (extraction_fresh and contract.get("assistant_message_id") == assistant_message_id
                          and contract.get("session_id") == session_id and contract.get("cycle_id") == state["active_cycle_id"])
        merged = [s for s in allowed if s in contract.get("completed_steps", []) and s not in revoked] if fresh_contract else []
    # Publish the same structured readiness reasons used by the confirmation
    # endpoint.  Router step evidence remains useful for conversation flow,
    # but it no longer silently substitutes for the record's required shape.
    readiness = None
    if module in {"module_2", "module_3", "module_4"}:
        from .workflow_readiness import evaluate_readiness
        readiness_record = pending if module == "module_4" else None
        if readiness_record is None:
            records = schema.tables[TABLES[module]]
            scope = (records.c.cycle_id == state["active_cycle_id"] if module == "module_4"
                     else records.c.goal_id == state["active_goal_id"])
            readiness_record = (await db.execute(select(records).where(
                scope, records.c.record_status == "draft").order_by(
                records.c.created_at.desc()).limit(1))).mappings().one_or_none()
        readiness = evaluate_readiness(module, readiness_record,
            extraction_fresh=extraction_fresh,
            m4_missing_fields=(contract.get("missing_fields") if module == "module_4" and isinstance(contract, dict) else None))
        diagnostics["reason_codes"] = [item["code"] for item in readiness["reasons"]]
        diagnostics["readiness"] = readiness
    # A restarted M1 keeps progress in its sourced draft. Do not erase an
    # account's already-confirmed M1 history while the new discussion is open.
    if not fresh_m1(state):
        await db.execute(update(table).where(key).values(**{column: merged, "row_version": row["row_version"] + 1,
                                                         "updated_at": now()}))
    # Readiness to SHOW/confirm a version is not the confirmation itself.
    # Requiring pa_card_completed / recording_plan_agreed here creates a
    # cycle: a user cannot confirm until the router already calls it confirmed.
    # The commit service records those final steps only after a real consent.
    preparation = set(allowed)
    if module in {"module_2", "module_3"}:
        preparation = set()  # sourced record readiness describes the proposal
    ready = (not m1_missing and preparation.issubset(merged)
             and (readiness is None or readiness["ready"])
             and (requested_target != module or module in {"module_1", "module_2", "module_3", "module_4"}))
    rt = schema.tables["conversation_runtime_states"]
    await db.execute(update(rt).where(rt.c.conversation_id == conversation.id).values(
        last_transition_reason="awaiting_record_confirmation" if ready else "discussion_required",
        row_version=rt.c.row_version + 1))
    # Publish the final outcome, rather than recording the pre-confirmation
    # module as applied_target even when confirmation subsequently succeeded.
    from .dialogue_confirmation import advance_from_dialogue
    advanced = await advance_from_dialogue(db, session_id=session_id, user_id=user_id,
        assistant_message_id=assistant_message_id, allow_transition=allow_transition)
    applied_target = advanced[0] if advanced else module
    if requested_target != applied_target:
        if module == "module_1":
            labels = {"m1_milestone_1": "具体经历或低披露选择的证据尚不完整",
                      "m1_milestone_2": "经历总结认可或缓解方法的证据尚不完整",
                      "ba_understanding": "BA 理解证据尚未通过核验",
                      "goal_setting_consent": "目标设定同意尚未通过核验",
                      "m1_evidence_refresh": "最新一轮证据尚未成功刷新"}
            diagnostics["block_reasons"] = [labels.get(key, key) for key in m1_missing]
            if contract.get("education_missing_topics"):
                diagnostics["block_reasons"].append("待补充的 BA 内容：" + "；".join(contract["education_missing_topics"]))
            if any(issue.get("reason") == "before_new_education" for issue in contract.get("validation_issues", [])):
                diagnostics["block_reasons"].append("引用的理解回答早于后续补充解释，需要核对补充后的回答")
        if not diagnostics["block_reasons"]:
            diagnostics["block_reasons"] = ["当前讨论步骤或用户确认的原话尚未通过核验"]
    await db.execute(insert(schema.tables["ai_decision_logs"]), {
        "conversation_id": conversation.id, "turn_id": str(assistant_message_id),
        "goal_id": state["active_goal_id"], "cycle_id": state["active_cycle_id"],
        "module_name": module, "decision_type": "step_completion",
        "decision_value": {"completed_steps": merged, "requested_target": requested_target,
                           "applied_target": applied_target, "confirmation_required": ready and not bool(advanced),
                           "routing_policy": diagnostics["policy"],
                           "allow_transition": allow_transition,
                           "block_reasons": diagnostics["block_reasons"],
                           "reason_codes": diagnostics.get("reason_codes", []),
                           "readiness": diagnostics.get("readiness"),
                           "evidence_status": "extraction_quote_verified" if module == "module_1" else (
                               "current_extraction_verified" if extraction_fresh else "extraction_refresh_required"),
                           "m1_missing_fields": m1_missing if module == "module_1" else None,
                           "m4_contract_version": contract.get("version") if module == "module_4" else None,
                           "m4_missing_fields": contract.get("missing_fields", ["m4_evidence_refresh"]) if module == "module_4" else None,
                           "revoked_steps": sorted(revoked),
                           "revocation_evidence": revocation_evidence},
        "evidence_message_ids": [assistant_message_id] if assistant_message_id else [],
    })
    if advanced:
        return advanced
    return module, state["active_cycle_id"]


FIELD_MAP = {
    "module_1": {"abc_event": "event_experience", "ai_depression_cycle_summary": "functional_chain_summary"},
    "module_2": {"target_activity_content": "activity_content", "target_activity_time": "scheduled_start_at",
                 "target_activity_location": "location", "target_activity_duration_minutes": "duration_minutes",
                 "target_activity_companion": "companion"},
    "module_3": {"ai_record_requirement": "record_requirement", "user_acceptance_feeling": "acceptance_feeling",
                 "difficulty_feedback_mechanism": "feedback_mechanism"},
    "module_4": {"ai_abc_chain_summary": "abc_chain_summary"},
}
TABLES = {"module_1": "module_one_record", "module_2": "module_two_record",
          "module_3": "module_three_record", "module_4": "module_four_record"}

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _duration_number(token):
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if "十" in token:
        left, _, right = token.partition("十")
        return (_CN_DIGITS.get(left, 1) * 10) + _CN_DIGITS.get(right, 0)
    return _CN_DIGITS.get(token)


def _synchronize_duration_text(values, existing):
    """Prevent a draft's numeric duration and narrative schedule diverging."""
    from collections.abc import Mapping

    if not isinstance(values, dict) or not isinstance(existing, Mapping):
        return values
    new_duration = values.get("duration_minutes")
    old_duration = existing.get("duration_minutes")
    schedule = values.get("schedule_text") or existing.get("schedule_text")
    if type(new_duration) is not int or type(old_duration) is not int or new_duration == old_duration:
        return values
    if not isinstance(schedule, str) or not schedule.strip():
        return values
    import re as _re
    matches = list(_re.finditer(r"(\d+|[零〇一二两三四五六七八九十]+)\s*分钟", schedule))
    if len(matches) == 1 and _duration_number(matches[0].group(1)) == new_duration:
        # A complete new schedule already agrees with its numeric duration.
        return values
    if len(matches) == 1 and _duration_number(matches[0].group(1)) == old_duration:
        match = matches[0]
        synchronized = schedule[:match.start()] + f"{new_duration}分钟" + schedule[match.end():]
        values["schedule_text"] = synchronized
    elif matches:
        # Several or ambiguous duration statements cannot be safely rewritten;
        # keep the last committed pair together until the user restates it.
        values["duration_minutes"] = old_duration
        values["schedule_text"] = existing.get("schedule_text")
    return values

# Side-channel extraction (activity observations, goal metadata, or a review
# follow-up without its record fields) must never make an old ready draft look
# current.  These are the fields that make the draft itself substantive.
FRESHNESS_FIELDS = {
    "module_3": {"record_requirement", "negotiated_record_plan", "acceptance_feeling", "feedback_mechanism",
                 "recording_status", "recording_evidence"},
    "module_2": {"activity_content", "schedule_text", "scheduled_start_at", "location",
                 "duration_minutes", "frequency_rule", "companion", "potential_barriers",
                 "barrier_coping_plan", "difficulty_rating", "difficulty_original", "difficulty_evidence"},
    "module_4": {"execution_result", "phase_a", "phase_b", "phase_c", "abc_chain_summary",
                 "core_difficulty_type", "difficulty_description", "ba_reeducation_content",
                 "next_coping_strategy", "review_decision", "review_summary"},
}


def record_values(module, data):
    """Map validated extractor output onto writable V2 columns."""
    table = schema.tables[TABLES[module]]
    forbidden = {"id", "user_id", "goal_id", "cycle_id", "version_no", "record_status",
                 "confirmation_status", "confirmation_message_id", "chain_confirmation_status",
                 "confirmed_at", "created_at", "updated_at",
                 "difficulty_rating", "difficulty_original", "difficulty_evidence"}
    if module == "module_3":
        forbidden.update({"recording_status", "recording_evidence"})
    if module == "module_2":
        # Model-produced ISO values and timezone guesses are not evidence.
        # The write boundary derives time from authenticated user messages.
        forbidden.update({"scheduled_start_at", "timezone"})
    values = {}
    for key, value in data.items():
        target = FIELD_MAP[module].get(key, key)
        if target in table.c and target not in forbidden:
            values[target] = value
    if module == "module_2" and isinstance(values.get("core_values"), str):
        values["core_values"] = [values["core_values"]]
    if module == "module_3" and isinstance(values.get("negotiated_record_plan"), str):
        values["negotiated_record_plan"] = {"schema_version": 1, "text": values["negotiated_record_plan"]}
    for key in ("event_experience", "phase_a", "phase_b", "phase_c"):
        if isinstance(values.get(key), dict):
            values[key] = {**values[key], "schema_version": 1}
    if module == "module_1" and isinstance(data.get("m1_contract"), dict):
        contract = data["m1_contract"]
        event = values.get("event_experience")
        values["event_experience"] = {**(event if isinstance(event, dict) else {}),
                                     "schema_version": 2, "_m1_contract": contract}
        values["ba_explanation_status"] = "explained" if "ba_education_completed" in contract["completed_steps"] else "not_recorded"
        values["goal_setting_willingness"] = "willing" if "goal_setting_consent" in contract["completed_steps"] else "unknown"
    return values


async def create_goal_from_agent_dialogue(db, *, session_id, user_id, data,
                                           completed_steps, assistant_message_id,
                                           diagnostics=None, source_user_message_id=None):
    """Atomically bind a new goal after source-validated user selection.

    The web client cannot call this path. Router evidence alone is insufficient
    because an assistant may merely list candidates; extracted activity content
    alone is also insufficient because it may come from an unchosen suggestion.
    """
    def blocked(code, message, *, detail=None):
        if diagnostics is not None:
            entry = {"status": "blocked", "reason_code": code, "message": message}
            if detail is not None:
                entry["detail"] = detail
            diagnostics["goal_creation"] = entry
        return None

    values = record_values("module_2", data)
    raw_choice = data.get("core_goal_choice")
    raw_choice = raw_choice if isinstance(raw_choice, dict) else {}
    activity = values.get("activity_content")
    if (not isinstance(activity, str) or not activity.strip()) and raw_choice.get("action") != "keep":
        return blocked("activity_missing", "没有识别到可创建目标的具体活动")
    conversation, state = await runtime_for(db, session_id)
    if not conversation or conversation.subject_id != user_id or not state:
        return blocked("conversation_or_state_missing", "会话、用户或流程状态不存在")
    profiles, runtime = schema.tables["user_profile"], schema.tables["conversation_runtime_states"]
    await db.execute(select(profiles.c.uuid).where(profiles.c.uuid == user_id).with_for_update())
    state = (await db.execute(select(runtime).where(
        runtime.c.conversation_id == conversation.id).with_for_update())).mappings().one()
    from .goal_scope import scoped_runtime
    state = await scoped_runtime(db, conversation, state)
    if (state["current_module"] != "module_2" or state["flow_status"] == "completed"
            or state["memory"].get("sandbox_mode") == "true"):
        if state["memory"].get("sandbox_mode") == "true":
            return blocked("sandbox_blocked", "沙盒会话不写入目标")
        return blocked("goal_creation_window_closed", "当前流程已有目标、已结束或不在目标设定阶段")

    from .goal_contract import (evidence_messages, proposal_evidence, difficulty_values,
                                save_goal_details, save_plan_context)
    messages = await evidence_messages(db, conversation.id, user_id)
    if not messages or messages[-1].id != assistant_message_id:
        return blocked("assistant_evidence_stale", "当前助手消息不是会话最新证据，拒绝用旧轮次创建目标")
    if source_user_message_id is not None:
        messages = _background_evidence_boundary(messages, user_message_id=source_user_message_id,
            assistant_message_id=assistant_message_id)
        if messages is None:
            return blocked("assistant_evidence_stale", "当前回复不属于指定用户轮次")
    from .pa_lifecycle import (unfinished_core_goals, reviewed_goal, core_choice,
        keep_reviewed_goal, replace_core_goal)
    candidates = await unfinished_core_goals(db, user_id=user_id, conversation_id=state["conversation_id"])
    previous = await reviewed_goal(db, user_id=user_id, memory=state["memory"], conversation_id=state["conversation_id"])
    if previous and previous["id"] not in {item["id"] for item in candidates}:
        candidates.append(previous)
    choice = core_choice(data.get("core_goal_choice"), candidates, messages)
    if choice and choice["action"] == "additional":
        return blocked("secondary_only", "新增次要活动保留原核心，未修改核心计划")
    if state["active_cycle_id"] and not (choice and choice["action"] == "replace"
            and choice["goal"]["id"] == state["active_goal_id"]):
        return blocked("goal_creation_window_closed", "本轮已有目标，不能从普通抽取新建核心")
    if candidates and not choice:
        return blocked("core_choice_required", "保留已有核心，等待真实选择证据；抽取失败不等于用户没有表达")
    if choice and choice["action"] == "keep":
        if not previous or previous["id"] != choice["goal"]["id"]:
            return blocked("unfinished_core_retained", "原核心尚未收尾，不建立重复周期")
        result = await keep_reviewed_goal(db, user_id=user_id, conversation_id=conversation.id,
            goal=previous, values={})
        memory = {k:v for k,v in (state["memory"] or {}).items() if k != "last_reviewed_cycle"}
        await db.execute(update(runtime).where(runtime.c.conversation_id == conversation.id).values(
            active_goal_id=result["goal_id"], active_cycle_id=result["cycle_id"], memory=memory,
            current_module="module_2", flow_status="active", row_version=state["row_version"] + 1,
            last_transition_reason="user_kept_reviewed_goal"))
        await db.execute(insert(schema.tables["ai_decision_logs"]), {
            "conversation_id": conversation.id, "turn_id": str(assistant_message_id),
            "goal_id": result["goal_id"], "cycle_id": result["cycle_id"], "module_name": "module_2",
            "decision_type": "core_goal_kept", "decision_value": {"source_quote": choice["quote"]},
            "evidence_message_ids": [choice["message_id"]]})
        return result
    proposal = data.get("goal_proposal")
    if not isinstance(proposal, dict) or "selection_status" not in proposal:
        return blocked("selection_extraction_missing", "选择证据需要从已有消息重新抽取")
    selection_status = proposal.get("selection_status")
    if selection_status != "selected":
        codes = {"not_expressed": "selection_not_expressed", "ambiguous": "selection_semantics_ambiguous",
                 "retracted": "selection_retracted"}
        return blocked(codes.get(selection_status, "selection_extraction_missing"), "当前没有可提交的明确活动选择")
    if proposal.get("selection_role") != "core":
        if proposal.get("selection_role") in {"secondary", "trial"}:
            return blocked("selection_not_core", "次要活动或临时体验保留活动记录，不自动生成核心目标")
        return blocked("selection_extraction_missing", "需从已有消息抽取本次选择是核心目标还是次要/临时体验")
    evidence = proposal_evidence(proposal, messages, activity)
    if not evidence:
        return blocked("selection_source_invalid", "选择或活动引用无法与当前会话的真实消息核对")
    values.update(difficulty_values(data, messages))
    from .plan_contract import normalize_coping_evidence
    values = normalize_coping_evidence(values, messages)
    values = normalize_plan_time(values, messages, timezone_name="Asia/Shanghai")
    if "schedule_text" in values:
        from .schedule_dates import date_schedule_from_messages
        values["schedule_text"] = date_schedule_from_messages(values["schedule_text"], messages)
    # The extractor may decorate the chosen activity with an assistant's
    # wording. Persist the source-backed user choice, not an expanded activity
    # the user never selected. Schedule/location keep their separate fields.
    activity = evidence.get("source_activity") or activity
    values["activity_content"] = activity
    # Router step output is advisory evidence, not the only way a goal may be
    # created. A complete, source-validated goal proposal can arrive while a
    # router response omits one step (as happened in live DeepSeek runs). Do
    # not create from a mere suggestion: proposal_evidence still requires a
    # user's explicit choice and literal source quote.
    router_complete = {"activity_selected", "values_or_intention_explored"}.issubset(completed_steps)
    creation_reason = "router_and_extractor_evidence"
    if not router_complete:
        creation_reason = "extractor_evidence_fallback_router_step_missing"
    goal_id = await create_goal(db, user_id=user_id, title=activity,
                                conversation_id=conversation.id)
    if choice and choice["action"] == "replace":
        await replace_core_goal(db, user_id=user_id, old_goal_id=choice["goal"]["id"],
            new_goal_id=goal_id, conversation_id=conversation.id, choice=choice)
    await save_goal_details(db, goal_id, evidence)
    cycle_id = await start_cycle(db, user_id=user_id, goal_id=goal_id,
                                 conversation_id=conversation.id)
    plans = schema.tables["module_two_record"]
    plan_id = new_id()
    await db.execute(insert(plans), {"id": plan_id, "goal_id": goal_id, "version_no": 1,
                                    "timezone": "Asia/Shanghai", **values})
    await save_plan_context(db, plan_id, data.get("plan_context"), messages)
    freshness = dict((state["memory"] or {}).get("module_extraction_freshness") or {})
    freshness["module_2"] = {
        "assistant_message_id": assistant_message_id,
        "cycle_id": cycle_id,
    }
    if source_user_message_id is not None:
        freshness["module_2"]["user_message_id"] = source_user_message_id
    await db.execute(update(runtime).where(runtime.c.conversation_id == conversation.id).values(
        active_goal_id=goal_id, active_cycle_id=cycle_id,
        last_transition_reason="agent_created_goal_from_dialogue",
        memory={**{k:v for k,v in (state["memory"] or {}).items() if k != "last_reviewed_cycle"}, "module_extraction_freshness": freshness},
        row_version=state["row_version"] + 1, updated_at=now()))

    user_message_id = evidence["source_message_id"]
    await db.execute(insert(schema.tables["ai_decision_logs"]), {
        "conversation_id": conversation.id,
        "turn_id": str(assistant_message_id),
        "goal_id": goal_id,
        "cycle_id": cycle_id,
        "module_name": "module_2",
        "decision_type": "agent_goal_created",
        "decision_value": {"activity_content": activity,
                           "router_completed_steps": list(completed_steps),
                           "creation_rule": creation_reason, "goal_kind": evidence["goal_kind"]},
        "reason_summary": "用户在 M2 对话中明确选择具体活动，由 Agent 创建目标草稿。",
        "evidence_message_ids": [user_message_id] if user_message_id else [],
    })
    if diagnostics is not None:
        diagnostics["goal_creation"] = {
            "status": "created", "reason_code": creation_reason,
            "goal_id": goal_id, "cycle_id": cycle_id,
        }
    return {"goal_id": goal_id, "cycle_id": cycle_id, "plan_id": plan_id}


async def persist_record(maker, *, module, user_id, data, cycle_id, db_session=None,
                         tool_closing_summary=None):
    table = schema.tables[TABLES[module]]
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def borrowed():
        yield db_session
    async with (maker() if db_session is None else borrowed()) as db:
        profiles = schema.tables["user_profile"]
        await db.execute(select(profiles.c.uuid).where(profiles.c.uuid == user_id).with_for_update())
        values = record_values(module, data)
        messages, source_state = [], None
        if module == "module_1" and isinstance(data.get("m1_contract"), dict):
            # A slow M1 extraction has the same ownership/freshness boundary
            # as later modules. Never replace a draft with evidence computed
            # before a newer user turn or a completed module transition.
            contract = data["m1_contract"]
            source_session = contract.get("session_id")
            # begin_turn serializes user-message insertion on Conversation;
            # share that lock so a new boundary cannot race the write below.
            conversation = (await db.execute(select(Conversation).where(
                Conversation.session_id == source_session).with_for_update()
                .execution_options(populate_existing=True))).scalar_one_or_none() if source_session else None
            if not conversation or conversation.subject_id != user_id:
                return None
            rt = schema.tables["conversation_runtime_states"]
            source_state = (await db.execute(select(rt).where(
                rt.c.conversation_id == conversation.id).with_for_update())).mappings().one_or_none()
            if (not source_state or source_state["current_module"] != module
                    or source_state["flow_status"] in {"completed", "paused"}
                    or (source_state["memory"] or {}).get("sandbox_mode") == "true"):
                return None
            latest = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation.id).order_by(
                    ConversationMessage.position.desc(), ConversationMessage.id.desc()).limit(1))).scalar_one_or_none()
            if (not latest or latest.id != contract.get("assistant_message_id")
                    or latest.role not in {"user", "assistant"}):
                return None
        if module in {"module_2", "module_3", "module_4"} and data.get("_source_session_id"):
            from .goal_contract import evidence_messages, capture_activities
            # Serialize freshness checks and record writes with begin_turn,
            # which locks the owning Conversation before adding a user row.
            conversation = (await db.execute(select(Conversation).where(
                Conversation.session_id == data["_source_session_id"]).with_for_update()
                .execution_options(populate_existing=True))).scalar_one_or_none()
            rt = schema.tables["conversation_runtime_states"]
            source_state = ((await db.execute(select(rt).where(
                rt.c.conversation_id == conversation.id).with_for_update())).mappings().one_or_none()
                if conversation else None)
            if (not conversation or conversation.subject_id != user_id or not source_state
                or source_state["active_cycle_id"] != cycle_id or source_state["current_module"] != module
                or (source_state["memory"] or {}).get("sandbox_mode") == "true" or source_state["flow_status"] in {"completed", "paused"}):
                return None
            from .goal_scope import require_goal
            if source_state["active_goal_id"]:
                await require_goal(db, user_id, source_state["active_goal_id"], conversation.id)
            messages = await evidence_messages(db, conversation.id, user_id)
            source_user_id = data.get("_source_user_message_id")
            source_assistant_id = data.get("_source_assistant_message_id")
            source_id = source_user_id if source_user_id is not None else source_assistant_id
            expected_role = "user" if source_user_id is not None else "assistant"
            if source_user_id is not None and source_assistant_id is not None:
                messages = _background_evidence_boundary(messages, user_message_id=source_user_id,
                    assistant_message_id=source_assistant_id)
                if messages is None:
                    return None
            elif not messages or messages[-1].id != source_id or messages[-1].role != expected_role:
                return None
            if module in {"module_2", "module_4"}:
                await capture_activities(db, user_id=user_id, conversation=conversation, state=source_state,
                    raw=data.get("activity_observations"), messages=messages, corrections=data.get("activity_corrections"))
        from .goal_scope import isolated
        isolated_conversation = await isolated(db, user_id)
        if isolated_conversation and source_state is None:
            return None
        if module == "module_1":
            scope = table.c.user_id == user_id
            defaults = {"user_id": user_id}
        else:
            cycles, goals = schema.tables["pa_cycles"], schema.tables["pa_goals"]
            cycle = (await db.execute(select(cycles).join(goals, goals.c.id == cycles.c.goal_id).where(
                cycles.c.id == cycle_id, goals.c.user_id == user_id))).mappings().one_or_none()
            if not cycle or cycle["status"] in {"completed", "cancelled"}:
                return None
            # Late extraction must not amend a confirmed execution plan, or
            # recreate the unique review row after that cycle has been closed.
            if module == "module_2" and cycle["status"] != "planning":
                return None
            if module == "module_3" and cycle["status"] not in {"planning", "waiting_execution"}:
                return None
            if module == "module_4":
                scope, defaults = table.c.cycle_id == cycle_id, {"cycle_id": cycle_id}
            else:
                scope, defaults = table.c.goal_id == cycle["goal_id"], {"goal_id": cycle["goal_id"]}
                if module == "module_2":
                    defaults["timezone"] = "Asia/Shanghai"
                if module == "module_3":
                    if not cycle["module_two_record_id"]:
                        return None
                    defaults["module_two_record_id"] = cycle["module_two_record_id"]
                    scope = scope & (table.c.module_two_record_id == cycle["module_two_record_id"])
        existing = (await db.execute(select(table).where(scope, table.c.record_status == "draft")
            .order_by(table.c.created_at.desc()).limit(1))).mappings().one_or_none()
        if module == "module_1" and source_state is not None:
            existing = await m1_draft(db, user_id, state=source_state,
                                      session_id=data["m1_contract"]["session_id"])
        if module == "module_3":
            from .m3_contract import contract_for
            # A continued cycle may reuse the confirmed M2 plan. Its old M3
            # draft is still historical evidence, not an editable new-cycle
            # record or fresh recording consent.
            candidates = (await db.execute(select(table).where(scope, table.c.record_status == "draft")
                .order_by(table.c.created_at.desc(), table.c.id.desc()))).mappings().all()
            existing = next((row for row in candidates if contract_for(row).get("cycle_id") == cycle_id), None)
        if module == "module_1" and existing and isinstance(data.get("m1_contract"), dict):
            # M1 facts remain a fresh snapshot, but already authenticated
            # education/understanding/consent evidence must not disappear just
            # because a later assistant turn omitted one topic.  Reconcile
            # only against the same session's owned transcript and the exact
            # current assistant boundary; merge_verified_evidence itself
            # validates every old role/turn/literal reference and withdrawals.
            from .m1_contract import contract_for, merge_verified_evidence
            contract = data["m1_contract"]
            source_session = contract.get("session_id")
            conversation, source_state = await runtime_for(db, source_session) if source_session else (None, None)
            assistant_id = contract.get("assistant_message_id")
            rows = []
            if conversation and conversation.subject_id == user_id:
                rows = list((await db.execute(select(ConversationMessage).where(
                    ConversationMessage.conversation_id == conversation.id
                ).order_by(ConversationMessage.position, ConversationMessage.id))).scalars())
            if (rows and assistant_id is not None and rows[-1].id == assistant_id):
                turns = [(row.role, row.content) for row in rows if row.content]
                merged_contract = merge_verified_evidence(
                    contract_for(existing), contract, turns, session_id=source_session)
                if merged_contract is not contract:
                    data = {**data, "m1_contract": merged_contract}
                    values["event_experience"] = {
                        **(values.get("event_experience") if isinstance(values.get("event_experience"), dict) else {}),
                        "schema_version": 2, "_m1_contract": merged_contract,
                    }
                    values["ba_explanation_status"] = (
                        "explained" if "ba_education_completed" in merged_contract.get("completed_steps", [])
                        else "not_recorded")
                    values["goal_setting_willingness"] = (
                        "willing" if "goal_setting_consent" in merged_contract.get("completed_steps", [])
                        else "unknown")
        if module == "module_2" and source_state and messages:
            from .pa_lifecycle import unfinished_core_goals
            pending_cores = await unfinished_core_goals(db, user_id=user_id, conversation_id=source_state["conversation_id"])
            proposal = data.get("goal_proposal")
            role = proposal.get("selection_role") if isinstance(proposal, dict) else None
            raw_choice = data.get("core_goal_choice")
            choice_action = raw_choice.get("action") if isinstance(raw_choice, dict) else None
            if choice_action in {"replace", "additional"} or (pending_cores and role in {"secondary", "trial"}):
                # Activity capture has its own source checks. Do not let those
                # observations overwrite the focused core's editable version.
                if db_session is None:
                    await db.commit()
                return None
        if module == "module_2":
            from .goal_contract import difficulty_values
            from .plan_contract import normalize_coping_evidence
            values.update(difficulty_values(data, messages, existing=existing))
            values = normalize_coping_evidence(values, messages, existing=existing)
            if existing:
                values = _synchronize_duration_text(values, existing)
            values = normalize_plan_time(values, messages, existing=existing,
                timezone_name=existing["timezone"] if existing else defaults["timezone"])
            if "schedule_text" in values:
                # Dated after the timestamp derivation, which needs the user's wording.
                from .schedule_dates import date_schedule_from_messages
                values["schedule_text"] = date_schedule_from_messages(values["schedule_text"], messages,
                    timezone_name=existing["timezone"] if existing else defaults["timezone"])
        # A short affirmative turn confirms the card just displayed. The
        # extractor still runs over the full transcript, but it may rewrite
        # narrative fields or re-parse an already-known date. Preserve the
        # executable plan fields only when the immediately preceding assistant
        # card has a complete, verified structured marker. An affirmative
        # utterance cannot freeze an empty draft or a card that was never
        # verified as containing the contract.
        if module == "module_2" and existing and messages:
            latest_user = next((m for m in reversed(messages) if m.role == "user"), None)
            if latest_user:
                from .dialogue_confirmation import affirmative, confirmation_fields_complete
                clean = re.sub(r"[\s，。！!,.、~～]", "", latest_user.content)
                previous_assistant = next((m for m in reversed(messages)
                    if m.position < latest_user.position and m.role == "assistant"), None)
                confirmation_only = (
                    affirmative(latest_user.content)
                    and not re.search(r"改成|换成|调整|修改|但是|不过|如果|除非|重新安排|不做了|先不", clean)
                    and previous_assistant is not None)
                # Keep the established M2 compatibility path; its final gate
                # still verifies the displayed plan and its confirmation.
                confirmation_only = confirmation_only and confirmation_fields_complete(module, existing)
                if confirmation_only:
                    fields = ("pa_understanding_status", "pa_willingness_status", "core_values",
                               "core_values_impact", "activity_content", "schedule_text",
                               "scheduled_start_at", "timezone", "location", "duration_minutes",
                               "frequency_rule", "companion", "potential_barriers",
                               "barrier_coping_plan", "difficulty_rating", "difficulty_original",
                               "difficulty_evidence")
                    for field in fields:
                        if field in existing:
                            values[field] = existing[field]
        if module == "module_3":
            from .m3_contract import normalize, cycle_messages, contract_for
            if not messages or source_state is None:
                return None
            messages = await cycle_messages(db, messages, cycle_id=cycle_id)
            baseline = None
            if cycle["status"] == "waiting_execution":
                baseline = (await db.execute(select(table).where(
                    table.c.id == cycle["module_three_record_id"], table.c.goal_id == cycle["goal_id"],
                    table.c.module_two_record_id == cycle["module_two_record_id"],
                    table.c.record_status == "confirmed"))).mappings().one_or_none()
                if not baseline:
                    return None
            values = normalize(data, messages, session_id=data["_source_session_id"], cycle_id=cycle_id,
                assistant_message_id=data.get("_source_assistant_message_id"),
                user_message_id=data.get("_source_user_message_id"), existing=existing or baseline)
            if baseline:
                decision = (contract_for(values).get("evidence") or {}).get("decision") or {}
                current_user = next((m for m in messages if m.id == decision.get("message_id") and m.role == "user"), None)
                prior_user = await db.get(ConversationMessage, baseline["confirmation_message_id"])
                if not current_user or not prior_user:
                    return None
                if current_user.conversation_id == prior_user.conversation_id:
                    newer = current_user.position > prior_user.position
                else:
                    newer = (current_user.created_at, current_user.id) > (prior_user.created_at, prior_user.id)
                if not newer:
                    return None  # Never replay the old consent into a new version.
                def arrangement(row):
                    plan = row.get("negotiated_record_plan") or {}
                    scope = ((contract_for(row).get("evidence") or {}).get("decision") or {}).get("scope")
                    return (row.get("recording_status"), scope, row.get("record_requirement"),
                        plan.get("text") if isinstance(plan, dict) else plan, row.get("feedback_mechanism"))
                if arrangement(values) == arrangement(baseline):
                    return None  # A repeated acknowledgement has no new arrangement to commit.
        if module == "module_2" and existing:
            from .goal_contract import invalidate_stale_difficulty
            values = invalidate_stale_difficulty(values, existing, messages)
        if module == "module_4":
            from .m4_contract import normalize, cycle_messages
            # No trusted source session -> no model-controlled confirmation evidence.
            if not messages or source_state is None:
                return None
            messages = await cycle_messages(db, messages)
            from .activity_attribution import review_execution_binding
            from .m4_contract import (contract_for as m4_contract_for, previous_attempt,
                                      attempt_snapshot, NEW_ATTEMPT_RESET)
            # One draft per cycle: after a return to planning, or a review of a
            # different execution, the stored ABC belongs to an earlier attempt.
            new_attempt = bool(existing) and await previous_attempt(
                db, existing, source_state["conversation_id"])
            binding = await review_execution_binding(db, user_id=user_id, state=source_state,
                data=data, existing=None if new_attempt else existing)
            if not binding["ready"]:
                # Activity facts were independently captured above; a different
                # or unresolved occasion cannot rewrite this core review.
                if db_session is None:
                    await db.commit()
                return None
            old_contract = m4_contract_for(existing)
            old_execution = (old_contract.get("execution_ref") or {}).get("execution_id")
            if existing and not new_attempt and old_execution and old_execution != binding["execution_id"]:
                new_attempt = True
                anchor = await db.get(ConversationMessage, old_contract.get("assistant_message_id")) \
                    if type(old_contract.get("assistant_message_id")) is int else None
                if anchor and anchor.conversation_id == source_state["conversation_id"]:
                    messages = [m for m in messages if m.position > anchor.position]
            if new_attempt:
                await db.execute(insert(schema.tables["ai_decision_logs"]), {
                    "conversation_id": source_state["conversation_id"],
                    "turn_id": str(data.get("_source_assistant_message_id") or data.get("_source_user_message_id")),
                    "goal_id": cycle["goal_id"], "cycle_id": cycle_id, "module_name": "module_4",
                    "decision_type": "m4_attempt_archived", "decision_value": {
                        "record_id": existing["id"], "execution_id": old_execution,
                        "next_execution_id": binding["execution_id"], "snapshot": attempt_snapshot(existing)}})
            values = normalize(data, messages, session_id=data["_source_session_id"], cycle_id=cycle_id,
                assistant_message_id=(data.get("_source_assistant_message_id") or data.get("_source_user_message_id")),
                existing=None if new_attempt else existing,
                cycle_status=cycle["status"], tool_closing_summary=tool_closing_summary)
            if new_attempt:
                values = {**NEW_ATTEMPT_RESET, **values}
            values["phase_c"]["_m4_contract"]["execution_ref"] = {"execution_id": binding["execution_id"]}
            progress, rt = schema.tables["pa_cycle_progress"], schema.tables["conversation_runtime_states"]
            await db.execute(update(progress).where(progress.c.cycle_id == cycle_id).values(
                module_4_scenario=values["scenario_type"], module_4_steps=values["phase_c"]["_m4_contract"]["completed_steps"],
                row_version=progress.c.row_version + 1, updated_at=now()))
            await db.execute(update(rt).where(rt.c.active_cycle_id == cycle_id, rt.c.current_module == "module_4").values(
                last_transition_reason="m4_snapshot_updated", row_version=rt.c.row_version + 1))
            if values.get("scenario_type") in {"A", "B", "C"} and values.get("execution_result"):
                # Waiting ends when this cycle has verified execution feedback,
                # including an honest report of not starting. Review completion
                # is still governed by the separate ABC/education/decision gates.
                await db.execute(update(cycles).where(cycles.c.id == cycle_id,
                    cycles.c.status == "waiting_execution").values(status="reviewing"))
                await db.execute(update(rt).where(rt.c.active_cycle_id == cycle_id,
                    (rt.c.conversation_id == source_state["conversation_id"]) if isolated_conversation else True,
                    rt.c.current_module == "module_4", rt.c.flow_status == "waiting_execution").values(
                        flow_status="active"))
        if existing:
            if module == "module_1" and "m1_contract" in data and not fresh_m1(source_state):
                m1, rt = schema.tables["user_module_one_state"], schema.tables["conversation_runtime_states"]
                await db.execute(update(m1).where(m1.c.user_id == user_id,
                    m1.c.status != "completed").values(completed_steps=data["m1_contract"]["completed_steps"],
                    row_version=m1.c.row_version + 1, updated_at=now()))
                owned_conversations = select(Conversation.id).where(Conversation.subject_id == user_id)
                from .goal_scope import isolated
                if await isolated(db, user_id):
                    owned_conversations = owned_conversations.where(Conversation.id == source_state["conversation_id"])
                await db.execute(update(rt).where(rt.c.conversation_id.in_(owned_conversations),
                    rt.c.current_module == "module_1").values(last_transition_reason="m1_snapshot_updated",
                    row_version=rt.c.row_version + 1))
            if module == "module_2" and any(existing[k] != v for k, v in values.items()):
                # A changed plan invalidates the old card-completion evidence.
                progress, rt = schema.tables["pa_cycle_progress"], schema.tables["conversation_runtime_states"]
                row = (await db.execute(select(progress).where(progress.c.cycle_id == cycle_id))).mappings().one_or_none()
                if row:
                    await db.execute(update(progress).where(progress.c.cycle_id == cycle_id).values(
                        module_2_steps=[s for s in row["module_2_steps"] if s != "pa_card_completed"],
                        row_version=progress.c.row_version + 1, updated_at=now()))
                await db.execute(update(rt).where(rt.c.active_cycle_id == cycle_id, rt.c.current_module == "module_2",
                    (rt.c.conversation_id == source_state["conversation_id"]) if isolated_conversation else True).values(
                    last_transition_reason="plan_changed_requires_review", row_version=rt.c.row_version + 1))
                await db.execute(insert(schema.tables["ai_decision_logs"]), {
                    "turn_id": "plan-edit-" + existing["id"],
                    "goal_id": cycle["goal_id"], "cycle_id": cycle_id, "module_name": module,
                    "decision_type": "plan_evidence_invalidated", "decision_value": {
                        "record_id": existing["id"], "changed_fields": sorted(values),
                        "revoked_steps": ["pa_card_completed"]}})
            await db.execute(update(table).where(table.c.id == existing["id"]).values(**values, updated_at=now()))
            record_id = existing["id"]
        else:
            record_id = new_id()
            if "version_no" in table.c:
                version_scope = table.c.user_id == user_id if module == "module_1" else table.c.goal_id == defaults["goal_id"]
                defaults["version_no"] = int((await db.execute(select(func.max(table.c.version_no)).where(version_scope))).scalar_one() or 0) + 1
            await db.execute(insert(table), {"id": record_id, **defaults, **values})
        if module == "module_4" and messages:
            from .goal_contract import save_review_followup
            await save_review_followup(db, record_id, data.get("review_followup"), messages,
                values.get("review_decision"), decision_evidence=values.get("phase_c", {}).get(
                    "_m4_contract", {}).get("evidence", {}).get("decision_quote"))
        if module == "module_2" and messages:
            from .goal_contract import save_plan_context, proposal_evidence, save_goal_details, save_goal_direction
            await save_plan_context(db, record_id, data.get("plan_context"), messages)
            evidence = proposal_evidence(data.get("goal_proposal"), messages, values.get("activity_content", ""))
            if evidence:
                await save_goal_details(db, defaults["goal_id"], evidence)
            else:
                await save_goal_direction(db, defaults["goal_id"], data.get("goal_proposal"))
        if (source_state is not None and module in FRESHNESS_FIELDS
                and set(values).intersection(FRESHNESS_FIELDS[module])):
            # This marker is the durable bridge between the source-validated
            # extraction above and record_steps.  It is deliberately written
            # only in this transaction, after all record/follow-up writes
            # have succeeded; an exception leaves the previous turn's marker
            # stale, which makes the later readiness calculation fail closed.
            rt = schema.tables["conversation_runtime_states"]
            freshness = dict((source_state["memory"] or {}).get("module_extraction_freshness") or {})
            freshness[module] = {
                "assistant_message_id": data.get("_source_assistant_message_id") or data.get("_source_user_message_id"),
                "cycle_id": cycle_id,
            }
            if data.get("_source_user_message_id") is not None:
                freshness[module]["user_message_id"] = data["_source_user_message_id"]
            await db.execute(update(rt).where(rt.c.conversation_id == source_state["conversation_id"]).values(
                memory={**(source_state["memory"] or {}), "module_extraction_freshness": freshness},
                row_version=rt.c.row_version + 1, updated_at=now()))
        if db_session is None:
            await db.commit()
        return record_id


async def clinical_context(maker, user_id, session_id):
    """Project source-labelled facts, not extraction diagnostics or coaching tasks."""
    lines = []
    async with maker() as db:
        context_conversation, state = await runtime_for(db, session_id) if session_id else (None, None)
        if context_conversation and context_conversation.subject_id != user_id:
            # A supplied session must not lend another account's workflow
            # state to this user's otherwise account-scoped context.
            context_conversation, state = None, None
        if context_conversation:
            from .activity_attribution import attribution_context
            observations = await attribution_context(db, user_id=user_id, conversation_id=context_conversation.id)
            if observations:
                lines.append("活动事实及归属（不等于当前核心完成；归属未知需结合本轮自然澄清）：" + json.dumps(observations, ensure_ascii=False))
        one = schema.tables["module_one_record"]
        m1 = schema.tables["user_module_one_state"]
        from .goal_scope import m1_state
        completion = await m1_state(db, user_id, context_conversation.id if context_conversation else None)
        if state and state["current_module"] == "module_1":
            from .m1_contract import contract_for, EDUCATION_TOPICS, OPTIONAL_EDUCATION_TOPICS
            pending = await m1_draft(db, user_id, state=state, session_id=session_id)
            contract = contract_for(pending)
            if contract.get("session_id") == session_id:
                evidence = contract.get("evidence") or {}
                # Missing evidence is an extraction diagnostic, not evidence
                # that the user has not answered or needs another question.
                lines.append("M1 已记录的对话事实与抽取状态：" + json.dumps({
                    "source": "module_one_record", "record_id": pending["id"],
                    "version_no": pending["version_no"], "record_status": pending["record_status"],
                    "evidence_version": contract.get("version"), "session_id": contract.get("session_id"),
                    "path": contract.get("path"),
                    "explained_contents": [
                        {"topic": topic, "source": evidence[f"education_{i}"]}
                        for i, topic in enumerate(EDUCATION_TOPICS + OPTIONAL_EDUCATION_TOPICS)
                        if f"education_{i}" in evidence],
                    "summary_approval": contract.get("user_approval_level"),
                    "understanding_verified": contract.get("understanding_verified"),
                    "core_questions_resolved": contract.get("core_questions_resolved"),
                    "goal_consent_expressed": contract.get("goal_consent_expressed"),
                    "disclosure_declined": contract.get("disclosure_declined"),
                    "limitation_explained": contract.get("limitation_explained"),
                    "limitation_acknowledged": contract.get("limitation_acknowledged"),
                    "user_expressions": {k: evidence[k] for k in (
                        "approval", "understanding", "consent", "refusal", "limitation_acknowledged")
                        if k in evidence},
                }, ensure_ascii=False))
                lines.append("M1 事实草稿（draft）：" + json.dumps({
                    "source": "module_one_record", "record_id": pending["id"],
                    "version_no": pending["version_no"], "record_status": pending["record_status"],
                    "values": {k: pending[k] for k in ("chief_complaint", "trigger_situation", "coping_behavior",
                        "coping_consequence", "functional_chain_summary", "attempted_relief_methods")},
                    "sources": {k: evidence[k] for k in (
                        "trigger", "feeling", "behavior", "consequence", "summary", "methods") if k in evidence},
                }, ensure_ascii=False))
        if fresh_m1(state):
            # Previous confirmed records remain saved, but are not evidence
            # that this newly opened discussion has already been completed.
            completion = None
        if completion and completion["confirmed_formulation_id"]:
            record = (await db.execute(select(one).where(one.c.id == completion["confirmed_formulation_id"], one.c.user_id == user_id))).mappings().one_or_none()
            if record:
                lines.append("问题理解记录：" + json.dumps({
                    "source": "module_one_record", "record_id": record["id"],
                    "version_no": record["version_no"], "record_status": record["record_status"],
                    "confirmation_status": record["confirmation_status"],
                    "confirmation_message_id": record["confirmation_message_id"],
                    "summary": record["functional_chain_summary"] or record["chief_complaint"],
                }, ensure_ascii=False))
        elif completion and completion["completion_source"] == "legacy_imported":
            lines.append("M1 历史状态：" + json.dumps({
                "source": "user_module_one_state", "completion_source": "legacy_imported",
                "status": completion["status"], "evidence_status": completion["evidence_status"],
                "confirmed_formulation_id": completion["confirmed_formulation_id"],
            }, ensure_ascii=False))
        if state and state["current_module"] == "module_4":
            from .pa_lifecycle import M4_CLOSURE_POLICY
            lines.append(M4_CLOSURE_POLICY)
        if state and state["current_module"] == "module_2":
            from .pa_lifecycle import unfinished_core_goals, reviewed_goal, CORE_CHOICE_POLICY, M2_REVIEW_POLICY
            candidates = await unfinished_core_goals(db, user_id=user_id, conversation_id=state["conversation_id"])
            previous = await reviewed_goal(db, user_id=user_id, memory=state["memory"], conversation_id=state["conversation_id"])
            if candidates:
                lines.extend([CORE_CHOICE_POLICY, "未结束核心 PA 记录：" + json.dumps(candidates, ensure_ascii=False)])
            if previous:
                lines.extend([M2_REVIEW_POLICY, "上一轮已结束 PA 记录：" + json.dumps(previous, ensure_ascii=False)])
        if state and state["active_goal_id"]:
            goal = await owned_goal(db, user_id, state["active_goal_id"])
            lines.append("后台绑定目标记录（名称用于识别既有目标，不代表本轮讨论内容或计划已确认）：" + json.dumps({
                "source": "pa_goals", "goal_id": goal["id"],
                "stored_title": goal["title"], "status": goal["status"],
                "created_from_conversation_id": goal["created_from_conversation_id"],
                "updated_at": goal["updated_at"].isoformat() if goal["updated_at"] else None,
            }, ensure_ascii=False))
            from .goal_contract import public_goal_details, public_activities
            details = (await public_goal_details(db, user_id)).get(goal["id"], {"goal_kind": "unclassified", "long_term_direction": None})
            lines.append("目标分类记录：" + json.dumps(details, ensure_ascii=False))
            activities = await public_activities(db, user_id, conversation_id=context_conversation.id)
            if activities:
                lines.append("本聊天用户自述活动及关联状态：" + json.dumps(activities[:12], ensure_ascii=False))
            cycles = schema.tables["pa_cycles"]
            cycle = (await db.execute(select(cycles).where(cycles.c.id == state["active_cycle_id"], cycles.c.goal_id == goal["id"]))).mappings().one_or_none()
            plan = None
            if cycle and cycle["module_two_record_id"]:
                plans = schema.tables["module_two_record"]
                plan = (await db.execute(select(plans).where(plans.c.id == cycle["module_two_record_id"], plans.c.goal_id == goal["id"]))).mappings().one_or_none()
                if plan:
                    is_confirmed = plan["record_status"] == "confirmed" and plan["confirmation_status"] == "confirmed"
                    label = ("已确认的当前周期计划（后台已存版本，不自动代表正在讨论的新修改）："
                        if is_confirmed else
                        "本周期计划草稿（未确认，不等于已确认计划）：")
                    lines.append(label + json.dumps({
                        "source": "module_two_record", "record_id": plan["id"],
                        "goal_id": goal["id"], "cycle_id": cycle["id"],
                        "binding_source": "pa_cycles.module_two_record_id",
                        "confirmed": is_confirmed,
                        "version_no": plan["version_no"], "record_status": plan["record_status"],
                        "confirmation_status": plan["confirmation_status"],
                        "confirmation_message_id": plan["confirmation_message_id"],
                        "updated_at": plan["updated_at"].isoformat() if plan["updated_at"] else None,
                        "values": {k: plan[k] for k in ("activity_content", "schedule_text", "location",
                            "duration_minutes", "companion", "potential_barriers", "barrier_coping_plan")},
                    }, ensure_ascii=False))
                # Surface any newer unconfirmed draft on the same goal separately
                # so the model never confuses a new proposal with the old confirmed plan.
                newer_draft = (await db.execute(select(plans).where(
                    plans.c.goal_id == goal["id"], plans.c.record_status == "draft",
                    plans.c.id != cycle["module_two_record_id"])
                    .order_by(plans.c.version_no.desc(), plans.c.id.desc()).limit(1))).mappings().one_or_none()
                if newer_draft:
                    lines.append("正在协商的新计划草稿（未确认，不能借用旧计划的确认状态）：" + json.dumps({
                        "source": "module_two_record", "record_id": newer_draft["id"],
                        "goal_id": goal["id"], "confirmed": False, "saved": True,
                        "version_no": newer_draft["version_no"], "record_status": newer_draft["record_status"],
                        "values": {k: newer_draft[k] for k in ("activity_content", "schedule_text", "location",
                            "duration_minutes", "companion", "potential_barriers", "barrier_coping_plan")},
                    }, ensure_ascii=False))
            # Check for any unsaved/confirming goal card draft on this conversation.
            if context_conversation:
                from .goal_card_interaction import current_card
                from .pa_card_tools import ToolRejected
                try:
                    card = await current_card(db, context_conversation)
                except ToolRejected:
                    card = None
                if card and card.get("phase") in ("formulating", "confirming") and card.get("fields"):
                    lines.append("当前会话卡片表单草稿（未确认，以真实确认状态为准）：" + json.dumps({
                        "source": "goal_card_interaction", "card_id": card["id"],
                        "phase": card["phase"], "confirmed": False,
                        "goal_id": card.get("goal_id"), "plan_id": card.get("plan_id"),
                        "fields": card["fields"],
                    }, ensure_ascii=False))
            pending_recovery = (state.get("memory") or {}).get("pending_extraction_recovery")
            if isinstance(pending_recovery, dict):
                lines.append("后台抽取待恢复提示（上轮结构化保存未完成，不得声称已保存或已确认）："
                    + json.dumps(pending_recovery, ensure_ascii=False))
            if not plan:
                lines.append("后台计划绑定状态：" + json.dumps({
                    "source": "conversation_runtime_states/pa_cycles", "goal_id": goal["id"],
                    "cycle_id": cycle["id"] if cycle else None, "bound_plan_available": False,
                }, ensure_ascii=False))
            lines.append("后台记录与当前讨论分别理解：用户最新提出的修改仍是讨论中的意愿，不能因旧名称或旧版本而忽略；"
                         "也不能仅凭对话声称新计划已保存或已确认。未展示草稿不代表用户没有表达。")
            if state["current_module"] == "module_4" and cycle:
                from .m4_contract import contract_for, previous_attempt
                reviews = schema.tables["module_four_record"]
                review = (await db.execute(select(reviews).where(reviews.c.cycle_id == cycle["id"]))).mappings().one_or_none()
                # An earlier attempt's review is not this attempt's status; it
                # stays visible to the model only as conversation history.
                if review and await previous_attempt(db, review, state["conversation_id"]):
                    review = None
                if review:
                    contract = contract_for(review)
                    outcomes = contract.get("outcomes") or {}
                    outcome_evidence = contract.get("evidence") or {}
                    lines.append("当前周期 M4 记录状态：" + json.dumps({
                        "source": "module_four_record", "record_id": review["id"],
                        "cycle_id": cycle["id"], "record_status": review["record_status"],
                        "evidence_version": contract.get("version"),
                        "scenario_type": review["scenario_type"], "execution_result": review["execution_result"],
                        "outcomes": outcomes or None,
                        "outcome_sources": {key: outcome_evidence[key] for key, flag in (
                            ("emotion_quote", "emotion_improved"),
                            ("positive_feedback_quote", "positive_feedback"))
                            if type(outcomes.get(flag)) is bool and key in outcome_evidence},
                        "chain_confirmation_status": review["chain_confirmation_status"],
                        "confirmation_message_id": review["confirmation_message_id"],
                        "review_decision": review["review_decision"],
                    }, ensure_ascii=False))
                    lines.append("M4 执行情况、情绪变化和其他积极反馈分别理解；情境 A 不等于情绪一定改善。"
                                 "outcomes 缺失、null 或 legacy_mood_only 表示旧记录未完整区分，不补造效果，"
                                 "也不因此逐项追问或要求用户重复确认已核对的事实。")
        elif state and state["current_module"] != "module_1":
            lines.append("本聊天目标绑定状态：" + json.dumps({"active_goal_id": None}, ensure_ascii=False))
        for memory in await reply_memories(db, user_id=user_id, conversation_id=context_conversation.id if context_conversation else None):
            lines.append(f"长期记忆（{memory['confirmation_status']} / {memory['source_kind']}）：{memory['content']}")
        from .daily_record_context import daily_record_line
        records = await daily_record_line(db, user_id)
        if records:
            lines.append(records)
    return lines
