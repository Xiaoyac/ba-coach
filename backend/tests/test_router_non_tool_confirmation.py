"""User evidence commits independently; a Router label never substitutes for it."""
from dataclasses import replace
from sqlalchemy import insert, select, update, delete
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession
from sqlalchemy.exc import OperationalError
import pytest
from app.database_v2_schema import metadata as schema
from app.models import UserAccount, AccountSettings, ConversationMessage
from app.pre_reply_routing import route_before_reply, load_routing_snapshot
from app.v2_workflow import runtime_for
from test_goal_overview import goal_api
from test_turn_confirmation_0924 import setup_turn


async def member(db):
    await db.execute(insert(UserAccount), {'id': 1, 'username': 'member', 'password_hash': 'unused', 'profile_uuid': 'a'})
    await db.execute(insert(AccountSettings), {'account_id': 1, 'role': 'user'})
    await db.commit()


# M2 may only stay or move to M3; a proposed jump to M4 keeps the chat in M2.
@pytest.mark.parametrize('target,applied', [('module_2', 'module_2'), ('module_3', 'module_3'), ('module_4', 'module_2')])
async def test_non_tool_member_accepts_exact_card_before_router_selects_independent_stage(goal_api, context, provider, target, applied):
    client, db, _ = goal_api
    state, _ = await setup_turn(db, '确认，就按这个计划试试。')
    await member(db)
    provider.route_result = target
    ctx = replace(context, sessionmaker=async_sessionmaker(db.bind, expire_on_commit=False),
        settings=context.settings.model_copy(update={'database_schema_version': 'v2',
            'pa_card_tools_enabled': False, 'goal_card_ui_enabled': False}))
    await ctx.store.adopt('chat-a', [], 'module_2', {})
    result = await route_before_reply({**state, 'user_input': '确认，就按这个计划试试。', 'current_module': 'module_2'}, ctx)
    assert result['current_module'] == applied
    assert result['confirmation_receipt']['source'] == 'verified_router_only_card'
    await db.rollback()
    plan = (await db.execute(select(schema.tables['module_two_record']))).mappings().one()
    assert plan['record_status'] == 'confirmed' and plan['confirmation_message_id'] == 21
    overview = (await client.get('/api/program/goals/overview')).json()
    assert any(card['status'] != 'draft' for card in overview['pa_cards'] if card['id'] == 'g1')
    assert provider.route_calls and '确认' in provider.route_calls[-1]


@pytest.mark.parametrize('case', ['correction', 'missing_field', 'changed_version', 'storage_failure'])
async def test_unverified_or_failed_acceptance_has_no_receipt_even_if_router_advances(goal_api, context, provider, monkeypatch, case):
    _, db, _ = goal_api
    text = '改成五分钟，还不要确认。' if case == 'correction' else '确认'
    state, _ = await setup_turn(db, text)
    await member(db)
    plans = schema.tables['module_two_record']
    if case in {'missing_field', 'changed_version'}:
        await db.execute(update(plans).values(duration_minutes=None if case == 'missing_field' else 5))
        await db.commit()
    if case == 'storage_failure':
        async def failed_commit(*args, **kwargs):
            raise OperationalError('test', {}, Exception('storage unavailable'))
        monkeypatch.setattr('app.dialogue_confirmation.commit_confirmation', failed_commit)
    provider.route_result = 'module_3'
    ctx = replace(context, sessionmaker=async_sessionmaker(db.bind, expire_on_commit=False),
        settings=context.settings.model_copy(update={'database_schema_version': 'v2',
            'pa_card_tools_enabled': False, 'goal_card_ui_enabled': False}))
    await ctx.store.adopt('chat-a', [], 'module_2', {})
    result = await route_before_reply({**state, 'user_input': text, 'current_module': 'module_2'}, ctx)
    # Without a verified confirmation the plan binding keeps the chat in M2.
    assert result['current_module'] == 'module_2'
    assert not result.get('confirmation_receipt')
    await db.rollback()
    assert await db.scalar(select(plans.c.record_status)) == 'draft'


async def test_confirmation_hook_rejects_stale_state_and_foreign_owner(goal_api, context):
    from app.router_business_confirmation import settle_confirmation
    _, db, _ = goal_api
    state, _ = await setup_turn(db, '确认')
    await member(db)
    ctx = replace(context, sessionmaker=async_sessionmaker(db.bind, expire_on_commit=False),
        settings=context.settings.model_copy(update={'database_schema_version': 'v2'}))
    snapshot = {**state, **await load_routing_snapshot(state, ctx)}
    stale = {**snapshot, 'routing_state': {**snapshot['routing_state'], 'row_version': -1}}
    assert await settle_confirmation(stale, ctx) is None
    assert await settle_confirmation({**snapshot, 'subject_id': 'b'}, ctx) is None
    await db.rollback()
    assert await db.scalar(select(schema.tables['module_two_record'].c.record_status)) == 'draft'


async def test_non_tool_from_zero_goals_to_displayed_confirmed_archive(goal_api, context, provider, monkeypatch):
    from app.graph import nodes
    from app.dialogue_confirmation import render_confirmation_summary
    from app.v2_workflow import record_values
    client, db, _ = goal_api
    await member(db)
    await db.execute(delete(schema.tables['pa_goals']).where(schema.tables['pa_goals'].c.user_id == 'a'))
    runtime = schema.tables['conversation_runtime_states']
    await db.execute(update(runtime).where(runtime.c.conversation_id == 1).values(current_module='module_2'))
    text = '我选饭后散步十分钟作为核心目标，只做今天一次，在小区走，难度2分，下雨就在室内走。'
    data = {'target_activity_content': '饭后散步十分钟', 'schedule_text': '今天晚饭后',
        'target_activity_location': '小区', 'target_activity_duration_minutes': 10,
        'frequency_rule': {'schema_version': 1, 'text': '只做今天一次'},
        'difficulty_rating': 2, 'difficulty_evidence': {'rating': {'message_id': 10, 'quote': '难度2分', 'score_text': '2'}},
        'potential_barriers': ['下雨'], 'barrier_coping_plan': [{'barrier': '下雨', 'plan': '室内走'}],
        'goal_proposal': {'selection_status': 'selected', 'selection_role': 'core', 'goal_kind': 'primary',
            'selection_message_id': 10, 'selection_quote': text, 'activity_quote': '饭后散步十分钟'}}
    from app.goal_contract import difficulty_values
    from types import SimpleNamespace
    values = {**record_values('module_2', data), **difficulty_values(data, [SimpleNamespace(id=10, role='user', content=text, position=0)])}
    rendered = render_confirmation_summary('module_2', values)
    assert rendered
    await db.execute(insert(ConversationMessage), [
        {'id': 10, 'conversation_id': 1, 'position': 0, 'role': 'user', 'content': text},
        {'id': 11, 'conversation_id': 1, 'position': 1, 'role': 'assistant', 'content': rendered}])
    await db.commit()
    async def extract(*args, **kwargs): return dict(data)
    monkeypatch.setattr(nodes, '_extract_module_data', extract)
    ctx = replace(context, sessionmaker=async_sessionmaker(db.bind, expire_on_commit=False),
        settings=context.settings.model_copy(update={'database_schema_version': 'v2',
            'pa_card_tools_enabled': False, 'goal_card_ui_enabled': False}))
    await ctx.store.adopt('chat-a', [], 'module_2', {})
    state = {'session_id': 'chat-a', 'subject_id': 'a', 'user_message_id': 10, 'user_input': text,
        'current_module': 'module_2', 'extracted_intent': 'module_2', 'routing_mode': 'router_only',
        'active_cycle_id': None, 'routing_pending': True, 'final_response': rendered, 'memory': {}}
    nodes.schedule_background_routing(state, ctx, assistant_message_id=11)
    await nodes.wait_for_pending_routing('chat-a')
    await db.rollback()
    _, durable = await runtime_for(db, 'chat-a')
    assert durable['current_module'] == 'module_2'
    assert durable['active_goal_id'] and durable['active_cycle_id']
    assert durable['memory']['dialogue_draft']['summary_verified']
    assert durable['last_transition_reason'] == 'awaiting_record_confirmation'
    await db.execute(insert(ConversationMessage), {'id': 12, 'conversation_id': 1, 'position': 2,
        'role': 'user', 'content': '确认，就按这个计划试试。'})
    await db.commit()
    provider.route_result = 'module_3'
    result = await route_before_reply({**state, 'user_message_id': 12, 'user_input': '确认，就按这个计划试试。'}, ctx)
    assert result['current_module'] == 'module_3' and result['confirmation_receipt']
    await db.rollback()
    plans = schema.tables['module_two_record']
    plan = (await db.execute(select(plans))).mappings().one()
    assert plan['record_status'] == 'confirmed' and plan['confirmation_message_id'] == 12
    assert plan['duration_minutes'] == 10
    assert plan['frequency_rule']['text'] == '只做今天一次'
    for _ in range(2):  # Independent reads match a refresh, with one durable card.
        archive = (await client.get('/api/program/goals/overview')).json()['pa_cards']
        assert len(archive) == 1 and archive[0]['id'] == durable['active_goal_id']
        assert archive[0]['status'] != 'draft'



@pytest.mark.parametrize('case', ['accepted', 'invented_quote'])
async def test_non_tool_member_sourced_m3_acceptance_reaches_waiting_execution(goal_api, context, provider, monkeypatch, case):
    """Router-only has no pre-reply M3 extraction; the post-reply one commits a sourced acceptance."""
    from app.graph import nodes
    _, db, _ = goal_api
    state, _ = await setup_turn(db, '确认，就按这个计划试试。')
    await member(db)
    provider.route_result = 'module_3'
    ctx = replace(context, sessionmaker=async_sessionmaker(db.bind, expire_on_commit=False),
        settings=context.settings.model_copy(update={'database_schema_version': 'v2',
            'pa_card_tools_enabled': False, 'goal_card_ui_enabled': False}))
    await ctx.store.adopt('chat-a', [], 'module_2', {})
    result = await route_before_reply({**state, 'user_input': '确认，就按这个计划试试。', 'current_module': 'module_2'}, ctx)
    assert result['current_module'] == 'module_3' and result['confirmation_receipt']
    await db.rollback()
    monkeypatch.setattr('app.v2_profile.enabled', lambda: True)
    cycles, records = schema.tables['pa_cycles'], schema.tables['module_three_record']
    agreement = '每天在记录今日填写活动内容和活动后心情'
    card = f'{agreement}，这个记录方式可以吗？遇到困难回来聊'
    shown = {'negotiated_record_plan': agreement, 'ai_record_requirement': agreement,
        'difficulty_feedback_mechanism': '遇到困难回来聊', 'recording_status': 'unknown',
        'recording_evidence': {'requirement': {'message_id': 22, 'quote': agreement},
            'plan': {'message_id': 22, 'quote': agreement},
            'feedback': {'message_id': 22, 'quote': '遇到困难回来聊'}}}
    extracted = [shown]
    async def extract(*args, **kwargs): return dict(extracted[-1])
    monkeypatch.setattr(nodes, '_extract_module_data', extract)

    async def reply(user_id, user_text, assistant_id, text):
        turn = {'session_id': 'chat-a', 'subject_id': 'a', 'user_message_id': user_id, 'user_input': user_text,
            'current_module': 'module_3', 'extracted_intent': 'module_3', 'routing_mode': 'router_only',
            'active_cycle_id': 'm2-cycle', 'routing_pending': True, 'final_response': text, 'memory': {}}
        await db.execute(insert(ConversationMessage), {'id': assistant_id, 'conversation_id': 1,
            'position': assistant_id - 19, 'role': 'assistant', 'content': text})
        await db.commit()
        nodes.schedule_background_routing(turn, ctx, assistant_message_id=assistant_id)
        await nodes.wait_for_pending_routing('chat-a')
        await db.rollback()
        return turn

    turn = await reply(21, '确认，就按这个计划试试。', 22, card)
    assert await db.scalar(select(records.c.record_status)) == 'draft'
    assert await db.scalar(select(cycles.c.status).where(cycles.c.id == 'm2-cycle')) == 'planning'

    acceptance = '我同意这样记录。'
    await db.execute(insert(ConversationMessage), {'id': 23, 'conversation_id': 1, 'position': 4,
        'role': 'user', 'content': acceptance})
    await db.commit()
    result = await route_before_reply({**turn, 'user_message_id': 23, 'user_input': acceptance}, ctx)
    assert result['current_module'] == 'module_3'
    await db.rollback()
    quote = acceptance if case == 'accepted' else '我已经确认了'
    extracted.append({**shown, 'recording_status': 'accepted', 'recording_evidence': {
        **shown['recording_evidence'], 'decision': {'message_id': 23, 'quote': quote,
            'status': 'accepted', 'scope': 'current_arrangement'}}})
    await reply(23, acceptance, 24, '好，记录约定就这样定了。')
    _, durable = await runtime_for(db, 'chat-a')
    assert durable['current_module'] == 'module_3'
    cycle = await db.scalar(select(cycles.c.status).where(cycles.c.id == 'm2-cycle'))
    if case == 'accepted':
        record = (await db.execute(select(records))).mappings().one()
        assert record['record_status'] == 'confirmed' and record['confirmation_message_id'] == 23
        assert cycle == 'waiting_execution' and durable['flow_status'] == 'waiting_execution'
    else:
        assert await db.scalar(select(records.c.record_status)) == 'draft'
        assert cycle == 'planning' and durable['flow_status'] != 'waiting_execution'
