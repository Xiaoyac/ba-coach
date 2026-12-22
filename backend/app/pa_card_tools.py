"""Owned PA-card operations. Native calls are proposals, never trusted state.

No account/session IDs, SQL, completion flags or module setters are exposed to
models. Existing source, version, plan-time and clinical validators own writes.
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
import logging
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

from sqlalchemy import select, update, insert
from fastapi import HTTPException

from .database_v2_schema import metadata as schema
from .models import Conversation, ConversationMessage
from .v2_workflow import runtime_for
from .v2_repository import V2Conflict

POLICY = '''PA 卡片通过工具操作，不从普通回复推测数据库写入。
先查询 get_pa_card 获取真实版本、卡片和可用来源；只有需要保存/确认/收尾时调用写工具。
save_pa_card 只保存用户真实表达的草稿；完整目标卡用 present_pa_card 展示，展示不等于确认。
用户对展示版本明确同意才 confirm_pa_card；用户修改时先更新草稿并重新展示，不确认旧版。
M4 按原模块 Prompt 完成必要复盘；save_pa_review 保存已知事实，close_pa_card 才结束本轮。
执行前暂时犹豫不等于最终未执行；保持/更换目标仍由下一轮 M2 与用户讨论。
工具返回 blocked/failed 不等于用户没说，先检查已有消息或版本，不机械重复提问。
只有工具返回成功才可声称保存/确认/结束。工具失败不得用普通文本假装成功。
present_pa_card/close_pa_card 返回的 display_text 由界面自动展示，不要重复抄写。
查询、修正参数和保存工具调用期间不输出面向用户的操作解说；待结果返回后自然回应。不得声称blocked操作成功，不得把未通过present_pa_card的草稿手工冒充正式确认卡。工具字段不是干预清单，不为填满参数增设流程。
'''


def enabled(settings, state):
    return bool(getattr(settings, "pa_card_tools_enabled", False) and settings.database_schema_version == 'v2'
        and state.get('subject_id') and state.get('user_message_id')
        and not (state.get('memory') or {}).get('sandbox_mode') and not state.get('forced_module'))


def form_ui_enabled(settings, state):
    return bool(getattr(settings, 'goal_card_ui_enabled', False)
        and settings.database_schema_version == 'v2' and state.get('subject_id')
        and state.get('user_message_id') and not (state.get('memory') or {}).get('sandbox_mode')
        and not state.get('forced_module'))


def specs_for(module):
    from .clinical_fields import MODULE_SPECS
    from .goal_contract import GOAL_SPEC, CHOICE_SPEC, PLAN_SPEC, M2_CONTEXT_SPEC, ACTIVITY_SPEC, CORRECTION_SPEC
    from .m4_contract import SPEC
    return MODULE_SPECS[module] + (ACTIVITY_SPEC, CORRECTION_SPEC) + ((GOAL_SPEC, CHOICE_SPEC, PLAN_SPEC, M2_CONTEXT_SPEC)
        if module == 'module_2' else (SPEC,))


def definitions(module):
    def tool(name, description, properties=None, required=()):
        return {'type':'function','function':{'name':name,'description':description,
            'parameters':{'type':'object','properties':properties or {},
                          'required':list(required),'additionalProperties':False}}}
    version = {'state_version': {'type':'integer','description':'get_pa_card 最近返回的 state_version；禁止猜测。'}}
    defs=[tool('continue_pa_conversation','本轮无需改卡片/确认/收尾，继续当前模块自然对话。用户已有需要保存的明确安排、已确认展示版本或复盘已达收尾时不能用它代替写操作。'),tool('get_pa_card','查询本用户当前 PA 卡、版本、历史核心和真实消息来源。无副作用。')]
    defs.append(tool('get_pa_activity_candidates', '按目标ID、活动线索或下一页查询本用户可访问的历史目标/计划/执行及来源。只读；候选匹配不等于归属。候选提示omitted时可继续查找，不把遗漏的旧活动强绑当前目标。',
        {'goal_id': {'type': ['string','null']}, 'activity_query': {'type': ['string','null']},
         'offset': {'type':'integer','minimum':0}, 'history_offset': {'type':'integer','minimum':0}}))
    if module not in {'module_2','module_4'}:
        return defs
    properties={}
    for spec in specs_for(module):
        types = {'text':['string','null'],'varchar':['string','null'],'datetime':['string','null'],
                 'int':['integer','null'],'level':['integer','null'],'flag':['boolean','null'],
                 'json':['object','array','null']}
        properties[spec.name]={'type':types[spec.kind],'description':spec.prompt}
    if module=='module_2':
        score_source={'type':['object','null'],'properties':{
            'message_id':{'type':'integer'},'quote':{'type':'string','minLength':1},
            'score_text':{'type':'string','enum':[str(n) for n in range(11)]+list('零〇一二两三四五六七八九十'),
                          'description':'只填原文中的数字，例如4或四；不含“分”。'}},
            'required':['quote','score_text'],'additionalProperties':False}
        properties['difficulty_evidence']={'type':['object','null'],'properties':{
            'rating':score_source,'original':score_source},'additionalProperties':False,
            'description':'用户评分原文来源；不能把助手代评当作来源。'}
        properties['barrier_coping_plan'] = {'type': ['array', 'null'],
            'description': properties['barrier_coping_plan']['description'],
            'items': {'anyOf': [
                {'type': 'object', 'properties': {'barrier': {'type': 'string'}, 'plan': {'type': 'string'}},
                 'required': ['barrier', 'plan'], 'additionalProperties': False},
                {'type': 'object', 'properties': {'status': {'type': 'string', 'enum': ['not_applicable']},
                    'source_message_id': {'type': 'integer'}, 'source_quote': {'type': 'string'}},
                 'required': ['status', 'source_message_id', 'source_quote'], 'additionalProperties': False}]}}
        properties['goal_proposal']={'type':['object','null'],'properties':{
            'selection_status':{'type':'string','enum':['selected','ambiguous','not_expressed','retracted']},
            'selection_role':{'type':'string','enum':['core','secondary','trial']},
            'goal_kind':{'type':'string','enum':['primary','secondary']},
            'selection_message_id':{'type':'integer'},'selection_quote':{'type':'string'},
            'activity_quote':{'type':'string'},'long_term_direction':{'type':['string','null']},
            'direction_quote':{'type':['string','null']}},
            'required':['selection_status','selection_role','goal_kind','selection_quote','activity_quote'],
            'additionalProperties':False,'description':properties['goal_proposal']['description']}
    if module=='module_4':
        properties['m4_contract']['description']+=' 工具查询中的证据对象可原样回传（message_id、quote）；后台核对来源后转换。也可直接填写逐字quote字符串。'
    data={'type':'object','properties':properties,'additionalProperties':False,
          'required':['target_activity_content','goal_proposal'] if module=='module_2' else [],
          'description':'创建新核心时必须在同一次调用中同时给target_activity_content和goal_proposal。更新已有草稿时带上现有活动、goal_proposal可null；其他字段只提交有依据的值。未知null不是追问任务。'}
    save='save_pa_card' if module=='module_2' else 'save_pa_review'
    defs.append(tool(save,'保存本轮真实信息到草稿，返回真实保存结果；不代表用户确认或本轮结束。',
                     {**version,'data':data},('state_version','data')))
    if module=='module_2':
        defs.extend([
            tool('present_pa_card','展示当前完整草稿供用户核对。必须先保存；数据不全会返回原因，不会冒充确认。',version,('state_version',)),
            tool('confirm_pa_card','用户明确同意上一条展示的同一版本卡片时确认；修改、提问、拒绝均不能调用确认。',version,('state_version',)),
        ])
    else:
        defs.append(tool('close_pa_card','本轮实际结果已确定、ABC已核对、必要教育和处理完成后结束本轮。下一轮目标选择留给M2。',
            {**version,'data':data,'summary':{'type':'string','minLength':1,'maxLength':2000,
                'description':'依据本轮已确认事实撰写的自然复盘总结。该文本作为助手工具产出显示，不能伪称用户原话。'}},
            ('state_version','data','summary')))
    return defs


class ToolRejected(ValueError):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


_JSON_TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float),
               'boolean': bool, 'null': type(None)}


def _schema_errors(value, schema, path=''):
    """Every (path, problem, name) where a tool argument breaks its own schema."""
    if 'anyOf' in schema:
        return min((_schema_errors(value, option, path) for option in schema['anyOf']), key=len)
    types = schema.get('type', [])
    types = [types] if isinstance(types, str) else types
    if types and not any(isinstance(value, _JSON_TYPES[t]) and (t == 'boolean' or type(value) is not bool)
                         for t in types):
        wrong = [(path, 'type', t) for t in types]
        # One object where a list belongs: also say what is wrong inside it.
        return wrong + (_schema_errors(value, schema['items'], path + '[0]')
                        if isinstance(value, dict) and 'items' in schema else [])
    if 'enum' in schema and value not in schema['enum']:
        return [(path, 'enum', str(option)) for option in schema['enum'] if option is not None]
    errors = []
    if isinstance(value, dict) and 'properties' in schema:
        properties = schema['properties']
        errors += [(path, 'missing', key) for key in schema.get('required', ()) if key not in value]
        if schema.get('additionalProperties') is False:
            errors += [(path, 'unknown', key[:64]) for key in value if key not in properties]
        for key in value:
            if key in properties:
                errors += _schema_errors(value[key], properties[key], f'{path}.{key}' if path else key)
    elif isinstance(value, list) and 'items' in schema:
        for index, item in enumerate(value):
            errors += _schema_errors(item, schema['items'], f'{path}[{index}]')
    return errors


def argument_errors(args, parameters):
    """Say which fields a rejected call got wrong. Names only, never the values."""
    if not isinstance(args, dict):
        return ['参数必须是一个 JSON 对象']
    wording = {'missing': '缺少 ', 'unknown': '里没有这些字段：', 'type': '的类型应为 ', 'enum': '只能填 '}
    grouped = {}
    for path, problem, name in _schema_errors(args, parameters):
        grouped.setdefault((path or '参数', problem), []).append(name)
    return [f"{path} {wording[problem]}{'、'.join(names)}" for (path, problem), names in grouped.items()][:12]


def _json(value):
    return json.loads(json.dumps(value,ensure_ascii=False,default=str))


class PACardTools:
    def __init__(self, *, maker, session_id, user_id, user_message_id, module, provider=None, ui_enabled=False, assistant_message_id=None, parallel_reply=False):
        self.maker,self.session_id,self.user_id=maker,session_id,user_id
        self.boundary,self.module,self.provider=user_message_id,module,provider
        self.assistant_message_id = assistant_message_id
        self.parallel_reply = parallel_reply
        self.definitions=definitions(module)
        self.ui_enabled = ui_enabled and module == 'module_2'
        if self.ui_enabled:
            from .goal_card_interaction import tool_definitions
            self.definitions.extend(tool_definitions())
        self.displays=[]
        self.trace=[]
        self.ui_card = None
        self.ui_action = None

    def available_tools(self):
        if not self.ui_enabled:
            return self.definitions
        # Do not ask the model to save clinical fields before a formulation
        # card exists. An introductory PA question must remain conversation.
        names = {'get_pa_card', 'get_pa_activity_candidates', 'continue_pa_conversation', 'open_goal_card'}
        card = self.ui_card
        if (card and card['phase'] == 'ready' and self.ui_action
                and self.ui_action.get('action') == 'confirm'):
            confirm = 'confirm_pa_card' if card['kind'] == 'primary' else 'confirm_secondary_goal_card'
            return [tool for tool in self.definitions if tool['function']['name'] in {'get_pa_card', confirm}]
        if card and card['phase'] not in {'paused', 'confirmed'}:
            names.update({'review_goal_card', 'pause_goal_card'})
            if card['kind'] == 'primary':
                names.add('save_pa_card')
                names.add('present_pa_card')
                if card['phase'] == 'ready':
                    names.add('confirm_pa_card')
            else:
                names.update({'update_secondary_goal_card', 'present_secondary_goal_card'})
                if card['phase'] == 'ready':
                    names.add('confirm_secondary_goal_card')
        return [tool for tool in self.definitions if tool['function']['name'] in names]

    async def _owned(self, db):
        # Same lock order as the existing persistence/confirmation paths.
        await db.execute(select(schema.tables['user_profile'].c.uuid).where(
            schema.tables['user_profile'].c.uuid==self.user_id).with_for_update())
        conversation=(await db.execute(select(Conversation).where(Conversation.session_id==self.session_id)
            .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if not conversation or conversation.subject_id!=self.user_id:
            raise ToolRejected('owned_conversation_unavailable')
        rt=schema.tables['conversation_runtime_states']
        state=(await db.execute(select(rt).where(rt.c.conversation_id==conversation.id).with_for_update())).mappings().one_or_none()
        from .goal_scope import scoped_runtime
        state = await scoped_runtime(db, conversation, state)
        latest=(await db.execute(select(ConversationMessage).where(ConversationMessage.conversation_id==conversation.id)
            .order_by(ConversationMessage.position.desc(),ConversationMessage.id.desc()).limit(1).with_for_update())).scalar_one_or_none()
        # Only this server-started worker may cross from its current user to
        # that user's immediately following durable reply. A newer user or an
        # extra assistant still invalidates the write window below.
        if self.parallel_reply and self.assistant_message_id is None and latest and latest.role == 'assistant':
            user = await db.get(ConversationMessage, self.boundary)
            if (user and user.conversation_id == conversation.id and user.role == 'user'
                    and latest.position == user.position + 1):
                self.assistant_message_id = latest.id
        if self.assistant_message_id is not None:
            if not latest or latest.id != self.assistant_message_id or latest.role != 'assistant':
                raise ToolRejected('current_user_boundary_changed')
            latest = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation.id,
                ConversationMessage.position < latest.position).order_by(
                    ConversationMessage.position.desc(), ConversationMessage.id.desc())
                .limit(1).with_for_update())).scalar_one_or_none()
        if not state or not latest or latest.id!=self.boundary or latest.role!='user':
            raise ToolRejected('current_user_boundary_changed')
        if (state['memory'] or {}).get('sandbox_mode') or state['flow_status'] in {'paused','completed'}:
            raise ToolRejected('write_window_closed')
        return conversation,dict(state),latest

    async def evidence(self, db, conversation_id):
        from .goal_contract import evidence_messages
        messages = await evidence_messages(db, conversation_id, self.user_id)
        # The newly generated reply is not evidence for the user's PA choices,
        # consent, review, or scores. Ground all tool decisions at their user.
        boundary = next((m for m in messages if m.id == self.boundary and m.role == 'user'), None)
        if boundary is None:
            raise ToolRejected('current_user_boundary_changed')
        return [m for m in messages if m.position <= boundary.position]

    async def snapshot(self, db, conversation, state):
        from .program_confirmation import draft
        from .pa_lifecycle import unfinished_core_goals,reviewed_goal
        from .goal_contract import evidence_messages
        from .activity_attribution import activity_candidates
        pending=await draft(db,state,self.user_id) if state['current_module'] in {'module_2','module_4'} else None
        messages=await self.evidence(db,conversation.id)
        plans,cycles,goals=(schema.tables[k] for k in ('module_two_record','pa_cycles','pa_goals'))
        confirmed=(await db.execute(select(plans).join(cycles,cycles.c.module_two_record_id==plans.c.id)
            .join(goals,goals.c.id==cycles.c.goal_id).where(cycles.c.id==state['active_cycle_id'],
                plans.c.goal_id==goals.c.id,goals.c.user_id==self.user_id,
                plans.c.record_status=='confirmed',plans.c.confirmation_status=='confirmed'))).mappings().one_or_none()
        result = _json({'status':'ok','state_version':state['row_version'],'module':state['current_module'],
            'goal_id':state['active_goal_id'],'cycle_id':state['active_cycle_id'],
            'draft':dict(pending) if pending else None,
            'confirmed_plan':dict(confirmed) if confirmed else None,
            'unfinished_core_goals':await unfinished_core_goals(db,user_id=self.user_id,conversation_id=conversation.id),
            'last_reviewed_goal':await reviewed_goal(db,user_id=self.user_id,memory=state['memory'],conversation_id=conversation.id),
            'activity_candidates':await activity_candidates(db, self.user_id, conversation_id=conversation.id,
                source_text=messages[-1].content if messages else None),
            'recent_sources':[{'message_id':m.id,'role':m.role,'text':m.content} for m in messages[-12:]]})
        if self.ui_enabled:
            from .goal_card_workspace import latest_card
            from .goal_card_interaction import current_user_action, presentation_readiness
            result['goal_card'] = await latest_card(db, conversation.id, self.user_id)
            result['goal_card_action'] = await current_user_action(db, conversation, self.boundary)
            result['goal_card_readiness'] = await presentation_readiness(db, conversation, state, pending=pending)
        return result

    async def _confirmation_preflight(self, name):
        if (self.assistant_message_id is None and not self.parallel_reply) or name not in {'confirm_pa_card', 'confirm_secondary_goal_card'}:
            return None
        from .confirmation_intent import ConfirmationEvidence, semantic_confirmation
        from .dialogue_confirmation import affirmative
        # Close this read session before the model runs. A slow interpretation
        # must not hold Conversation FOR UPDATE and delay the next chat turn.
        async with self.maker() as db:
            conversation = (await db.execute(select(Conversation).where(
                Conversation.session_id == self.session_id,
                Conversation.subject_id == self.user_id))).scalar_one_or_none()
            user = await db.get(ConversationMessage, self.boundary)
            if not conversation or not user or user.conversation_id != conversation.id or user.role != 'user':
                raise ToolRejected('owned_conversation_unavailable')
            if self.ui_enabled:
                from .goal_card_interaction import structured_confirmation_evidence
                from .goal_card_workspace import read_card_row
                card = await read_card_row(db, conversation.id, self.user_id)
                if (card and card['phase'] == 'confirmed'
                        and card.get('confirmation_message_id') == user.id):
                    # No new consent: the locked executor may replay its own
                    # receipt. Without that exact receipt, mutation still fails.
                    return None
                evidence = await structured_confirmation_evidence(db, conversation, user)
                if evidence is not None:
                    return evidence
            if affirmative(user.content):
                return None
            previous = (await db.execute(select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation.id,
                ConversationMessage.position < user.position).order_by(
                    ConversationMessage.position.desc(), ConversationMessage.id.desc()).limit(1))).scalar_one_or_none()
            if not previous or previous.role != 'assistant':
                raise ToolRejected('confirmation_not_verified')
            user_id, previous_id = user.id, previous.id
            user_text, assistant_text = user.content, previous.content
        accepted = await semantic_confirmation(self.provider, user_text=user_text,
            assistant_text=assistant_text, module=self.module)
        return ConfirmationEvidence(user_id, previous_id, user_text, assistant_text, self.module, accepted)

    async def execute(self, call):
        name=call.get('function',{}).get('name'); raw=call.get('function',{}).get('arguments','')
        definition=next((d['function'] for d in self.definitions if d['function']['name']==name),None)
        args=None
        try:
            args=json.loads(raw)
            if not definition or not isinstance(args,dict):raise ToolRejected('unknown_tool_or_arguments')
            params=definition['parameters']
            if set(args)-set(params['properties']) or set(params['required'])-set(args):raise ToolRejected('invalid_arguments')
            if name not in {'get_pa_card','get_pa_activity_candidates','continue_pa_conversation'} and type(args.get('state_version')) is not int:raise ToolRejected('invalid_state_version')
            if 'data' in args:
                if not isinstance(args['data'],dict) or set(args['data'])-{s.name for s in specs_for(self.module)}:
                    raise ToolRejected('invalid_data_fields')
            if name=='close_pa_card' and (not isinstance(args['summary'],str) or not 0<len(args['summary'].strip())<=2000):
                raise ToolRejected('invalid_summary')
            key=hashlib.sha256(json.dumps([self.boundary,name,args],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            confirmation_evidence = await self._confirmation_preflight(name)
            async with self.maker() as db:
                conversation,state,user=await self._owned(db)
                logs=schema.tables['ai_decision_logs']
                receipts=(await db.execute(select(logs.c.decision_value).where(logs.c.conversation_id==conversation.id,
                    logs.c.turn_id==str(self.boundary),logs.c.decision_type=='pa_native_tool'))).scalars().all()
                prior=next((r['result'] for r in receipts if r.get('operation_key')==key),None)
                if prior is not None:
                    result={**prior,'replayed':True}
                elif name=='continue_pa_conversation':
                    result={'status':'continue_conversation','module':state['current_module'],'state_version':state['row_version']}
                    if self.ui_enabled and state['current_module'] == 'module_2':
                        from .goal_card_workspace import read_card_row
                        from .goal_card_interaction import presentation_readiness
                        row = await read_card_row(db, conversation.id, self.user_id)
                        if row and row.get('submission_message_id') and row['phase'] in {'formulating', 'discussing'}:
                            readiness = await presentation_readiness(db, conversation, state, row=row)
                            if not readiness['review_current']:
                                result = {'status': 'blocked', 'reason': 'current_card_review_required',
                                    'card_id': row['id'], 'card_revision': row['revision'],
                                    'state_version': state['row_version'], 'readiness': readiness,
                                    'guidance': '用户已提交当前草稿，请先用已有资料调用review_goal_card；如未达标，返回真实缺项，不虚构通过。'}
                elif name=='get_pa_activity_candidates':
                    from .activity_attribution import activity_candidates
                    if any(type(args.get(k, 0)) is not int or args.get(k, 0) < 0 for k in ('offset','history_offset')):
                        raise ToolRejected('invalid_candidate_page')
                    if any(args.get(k) is not None and not isinstance(args[k], str) for k in ('goal_id','activity_query')):
                        raise ToolRejected('invalid_candidate_query')
                    result = {'status': 'ok', 'activity_candidates': await activity_candidates(db, self.user_id,
                        conversation_id=conversation.id, **args)}
                elif name=='get_pa_card':
                    result=await self.snapshot(db,conversation,state)
                else:
                    if state['current_module']!=self.module:raise ToolRejected('module_changed_requery_state')
                    if args['state_version']!=state['row_version']:raise ToolRejected('state_changed_requery_state')
                    # Start the outer write transaction before confirmation's
                    # savepoint (also required by SQLite's deferred BEGIN).
                    receipt=await db.execute(insert(logs),{'conversation_id':conversation.id,'turn_id':str(self.boundary),
                        'goal_id':state['active_goal_id'],'cycle_id':state['active_cycle_id'],'module_name':self.module,
                        'decision_type':'pa_native_tool','decision_value':{'operation_key':key,'status':'pending'},
                        'evidence_message_ids':[self.boundary]})
                    receipt_id=receipt.inserted_primary_key[0]
                    result=await self._mutate(db,conversation,state,user,name,args,call['id'],
                        confirmation_evidence=confirmation_evidence)
                    if self.assistant_message_id is not None and result.get('display_text'):
                        # Expose a ready card and its exact transcript anchor in
                        # one commit. A new user turn must never see an
                        # unconfirmable ready version between these two writes.
                        assistant = await db.get(ConversationMessage, self.assistant_message_id)
                        if result['display_text'] not in assistant.content:
                            assistant.content += ('\n\n' if assistant.content else '') + result['display_text']
                        await db.flush()
                        await finalize_tool_display(db, session_id=self.session_id, user_id=self.user_id,
                            assistant_message_id=self.assistant_message_id)
                        if self.ui_enabled:
                            from .goal_card_interaction import finalize_ui_display
                            await finalize_ui_display(db, session_id=self.session_id, user_id=self.user_id,
                                assistant_message_id=self.assistant_message_id)
                    _,fresh=await runtime_for(db,self.session_id)
                    result=_json({**result,'state_version':fresh['row_version'],'module':fresh['current_module']})
                    if self.ui_enabled:
                        from .goal_card_workspace import latest_card
                        result['goal_card'] = await latest_card(db, conversation.id, self.user_id)
                    await db.execute(update(logs).where(logs.c.id==receipt_id).values(
                        goal_id=fresh['active_goal_id'],cycle_id=fresh['active_cycle_id'],
                        decision_value={'operation_key':key,'tool':name,'tool_call_id':call['id'],'result':result}))
                    conversation.revision+=1
                    await db.commit()
            if name=='save_pa_card' and result.get('status')=='draft_saved':
                self.displays.clear()
            if self.ui_enabled and 'goal_card' in result:
                self.ui_card = result['goal_card']
            if self.ui_enabled and 'goal_card_action' in result:
                self.ui_action = result['goal_card_action']
            if result.get('display_text') and result['display_text'] not in self.displays:
                self.displays.append(result['display_text'])
        except (ToolRejected,HTTPException,V2Conflict) as exc:
            result={'status':'blocked','reason':str(getattr(exc,'detail',exc)),
                    'guidance':'检查已有消息、当前版本和工具结果；不要把系统未保存解释为用户未回答。',
                    **getattr(exc, 'details', {})}
        except SQLAlchemyError:
            logger.exception('PA tool transaction failed')
            result={'status':'failed','reason':'storage_error','guidance':'本次操作未提交；不要声称保存成功。'}
        except (ValueError,TypeError,KeyError):
            result={'status':'blocked','reason':'invalid_arguments'}
        if result.get('status')=='blocked' and definition:
            wrong=argument_errors(args,definition['parameters'])
            if wrong:result['argument_errors']=wrong
        self.trace.append({'tool_call_id':call.get('id'),'name':name,'arguments':raw,'result':result})
        return result

    async def _mutate(self, db, conversation, state, user, name, args, call_id, *, confirmation_evidence=None):
        from .v2_workflow import persist_record,create_goal_from_agent_dialogue,record_steps
        from .program_confirmation import draft,record_hash,validate_confirmation,commit_confirmation
        from .goal_contract import evidence_messages,save_m2_activity_context,capture_activities
        from .clinical_store import coerce
        from .dialogue_confirmation import render_confirmation_summary,confirmation_fields_complete
        rt=schema.tables['conversation_runtime_states']
        if self.ui_enabled:
            from .goal_card_interaction import execute_ui_tool, before_core_operation, check_current_action
            await check_current_action(db, conversation, user, operation=name)
            if name in {'confirm_pa_card', 'confirm_secondary_goal_card'}:
                from .goal_card_interaction import structured_confirmation_evidence
                structured = await structured_confirmation_evidence(db, conversation, user)
                if structured is not None:
                    confirmation_evidence = structured
            result = await execute_ui_tool(db, conversation, state, user, name, args,
                provider=None if self.assistant_message_id is not None or self.parallel_reply else self.provider,
                following_assistant_message_id=self.assistant_message_id, confirmation_evidence=confirmation_evidence)
            if result is not None:
                if (name == 'review_goal_card' and result.get('ready')
                        and result['goal_card']['kind'] == 'primary'):
                    # The reviewed persisted version can be rendered immediately;
                    # no extra LLM round or inferred user consent is necessary.
                    return await self._mutate(db, conversation, state, user, 'present_pa_card',
                        {'state_version': state['row_version']}, call_id)
                return result
            await before_core_operation(db, conversation, state, name)
        if name in {'save_pa_card','save_pa_review','close_pa_card'}:
            raw=args['data']
            data=coerce(specs_for(self.module),raw)
            invalid=[key for key,value in raw.items() if value is not None and key not in data]
            if invalid:raise ToolRejected('invalid_field_types: '+','.join(invalid))
            if self.module == 'module_2':
                from .plan_contract import coping_items_as_list, normalize_coping_evidence
                messages = await self.evidence(db, conversation.id)
                existing = await draft(db, state, self.user_id) if state.get('active_cycle_id') else None
                try:
                    data = coping_items_as_list(data)
                    data = normalize_coping_evidence(data, messages, existing=existing)
                except ValueError as exc:
                    raise ToolRejected(str(exc)) from exc
            if self.module=='module_2' and any(k in data for k in ('difficulty_rating','difficulty_original')):
                from .goal_contract import difficulty_values
                messages=await self.evidence(db,conversation.id)
                verified=difficulty_values(data,messages)
                for key in ('difficulty_rating','difficulty_original'):
                    # A score read from the user's own words replaces the extractor's number.
                    if key in data and verified.get(key) is not None:
                        data[key]=verified[key]
                invalid=[k for k in ('difficulty_rating','difficulty_original') if k in data and verified.get(k)!=data[k]]
                if invalid:
                    raise ToolRejected('invalid_difficulty_source: 评分须有真实用户原文，score_text只含数字如4，不含分；请修正参数引用，不要重问用户')
            if self.module=='module_4' and isinstance(data.get('m4_contract'),dict):
                from .goal_contract import source_reference
                messages=await self.evidence(db,conversation.id)
                evidence=dict(data['m4_contract'])
                for key,value in evidence.items():
                    if key.endswith('_quote') and isinstance(value,dict):
                        role='assistant' if key in {'summary_quote','education_quote','review_summary_quote'} else 'user'
                        if source_reference(value,messages,role=role) is None:
                            raise ToolRejected('invalid_review_source: '+key)
                        # Query returns source-bound evidence objects, while
                        # the legacy normalizer accepts literal quote strings.
                        # Adapt only after validating the supplied ID and role.
                        evidence[key]=value['quote']
                data['m4_contract']=evidence
            data.update(_source_session_id=self.session_id,_source_user_message_id=self.boundary)
            if self.assistant_message_id is not None:
                data['_source_assistant_message_id'] = self.assistant_message_id
            if name=='save_pa_card':
                messages=await self.evidence(db,conversation.id)
                await save_m2_activity_context(db,conversation=conversation,state=state,raw=data.get('m2_activity_context'),messages=messages)
                await capture_activities(db,user_id=self.user_id,conversation=conversation,state=state,
                    raw=data.get('activity_observations'),messages=messages,corrections=data.get('activity_corrections'))
                if not state['active_cycle_id'] or data.get('core_goal_choice'):
                    if self.ui_enabled:
                        from .goal_card_workspace import read_card_row
                        from .goal_contract import form_goal_proposal
                        card=await read_card_row(db,conversation.id,self.user_id)
                        stated=form_goal_proposal(data.get('goal_proposal'),messages,data.get('target_activity_content'),
                            opened_message_id=card['opened_message_id'])
                        if stated:data['goal_proposal']=stated
                    diagnostics={}
                    created=await create_goal_from_agent_dialogue(db,session_id=self.session_id,user_id=self.user_id,data=data,
                        completed_steps=[],assistant_message_id=self.assistant_message_id or self.boundary,diagnostics=diagnostics,
                        **({"source_user_message_id": self.boundary} if self.assistant_message_id is not None else {}))
                    if not created:
                        refusal=diagnostics.get('goal_creation',{})
                        reason=refusal.get('reason_code')
                        if reason in {'secondary_only','selection_not_core'}:
                            return {'status':'saved_activity_context','core_unchanged':True}
                        raise ToolRejected(reason or 'goal_creation_not_applied',
                            **({'explanation':refusal['message']} if refusal.get('message') else {}))
                    _,state=await runtime_for(db,self.session_id)
                    data.pop('core_goal_choice',None)
                    if diagnostics.get('goal_creation',{}).get('status')=='created':
                        # The new plan holds the user's own words for the activity;
                        # this same save must not replace them with a tidied name.
                        plans=schema.tables['module_two_record']
                        data['target_activity_content']=await db.scalar(
                            select(plans.c.activity_content).where(plans.c.id==created['plan_id']))
            summary={'call_id':call_id,'text':args['summary'].strip()} if name=='close_pa_card' else None
            if not state['active_cycle_id']:raise ToolRejected('no_active_cycle')
            record_id=await persist_record(self.maker,module=self.module,user_id=self.user_id,data=data,
                cycle_id=state['active_cycle_id'],db_session=db,tool_closing_summary=summary)
            if not record_id:
                if self.module == 'module_4':
                    from .activity_attribution import attribution_context
                    return {'status': 'activity_facts_saved', 'review_saved': False,
                        'reason': 'review_execution_scope_unverified',
                        'activity_attribution': await attribution_context(db, user_id=self.user_id,
                            conversation_id=conversation.id),
                        'guidance': '活动事实单独保留，当前核心复盘未修改。先核对已有执行候选及来源；归属不明才自然澄清，不重复索要已经表达的内容。'}
                raise ToolRejected('record_write_not_applied')
            await record_steps(db,session_id=self.session_id,user_id=self.user_id,module=self.module,
                requested_target=self.module,steps=[],assistant_message_id=self.assistant_message_id or self.boundary,allow_transition=False)
            if name!='close_pa_card':
                if name=='save_pa_card':
                    _,fresh=await runtime_for(db,self.session_id)
                    memory=dict(fresh['memory'] or {});memory.pop('pa_tool_display',None)
                    await db.execute(update(rt).where(rt.c.conversation_id==conversation.id).values(memory=memory))
                _,fresh=await runtime_for(db,self.session_id)
                saved=await draft(db,fresh,self.user_id)
                if self.ui_enabled and saved:
                    from .goal_card_workspace import sync_core_card
                    await sync_core_card(db, conversation, fresh, 'discussing', saved)
                return {'status':'draft_saved','record_id':record_id,'confirmed':False,
                        'saved_draft':_json(dict(saved)) if saved else None}
            _,fresh=await runtime_for(db,self.session_id)
            if not fresh.get('active_cycle_id'):
                return {'status':'closed','cycle_id':state.get('active_cycle_id'),'goal_retained':True,
                        'already_closed':True,'next_goal_choice':'deferred_to_M2','display_text':summary['text']}
            pending=await draft(db,fresh,self.user_id)
            pending,action=await validate_confirmation(db,conversation=conversation,state=fresh,user_id=self.user_id,
                session_id=self.session_id,payload=SimpleNamespace(record_id=pending['id'],record_hash=record_hash(pending),row_version=fresh['row_version']),
                extraction_assistant_message_id=self.assistant_message_id or self.boundary)
            from .m4_contract import contract_for
            source_id=contract_for(pending)['evidence']['confirmation_quote']['message_id']
            source=await db.get(ConversationMessage,source_id)
            await commit_confirmation(db,conversation=conversation,state=fresh,user_id=self.user_id,pending=pending,
                message=source,review_action=None,snapshot_hash=record_hash(pending),source='native_pa_tool',boundary_message_id=self.boundary)
            return {'status':'closed','cycle_id':state['active_cycle_id'],'goal_retained':True,
                    'next_goal_choice':'deferred_to_M2','display_text':summary['text']}
        pending=await draft(db,state,self.user_id)
        if name=='present_pa_card':
            readiness = None
            if self.ui_enabled:
                from .goal_card_interaction import presentation_readiness, current_card
                row = await current_card(db, conversation)
                readiness = await presentation_readiness(db, conversation, state, row=row, pending=pending)
                if not readiness['ready_for_display']:
                    raise ToolRejected('plan_not_ready_to_present', readiness=readiness,
                        missing_fields=readiness['missing_fields'], blockers=readiness['blockers'])
            if not pending or not confirmation_fields_complete('module_2',pending):
                from .plan_contract import missing_plan_fields
                raise ToolRejected('plan_not_ready_to_present',
                    missing_fields=missing_plan_fields(pending or {}),
                    blockers=[] if pending else ['plan_not_saved'])
            text=render_confirmation_summary('module_2',pending)
            if (self.ui_enabled and row['phase'] == 'ready' and row.get('display_text') == text
                    and row.get('display_user_message_id') == self.boundary):
                return {'status':'ready_to_display','record_id':pending['id'],'display_text':text,
                    'confirmed':False, 'ready':True, 'readiness':readiness}
            from .dialogue_confirmation import fingerprint
            memory={**(state['memory'] or {}),'pa_tool_display':{'record_id':pending['id'],
                'fingerprint':fingerprint(pending),'user_message_id':self.boundary,'text':text}}
            await db.execute(update(rt).where(rt.c.conversation_id==conversation.id).values(memory=memory,row_version=rt.c.row_version+1))
            if self.ui_enabled:
                from .goal_card_interaction import mark_core_presented
                await mark_core_presented(db, conversation, state, pending, text, self.boundary)
            return {'status':'ready_to_display','record_id':pending['id'],'display_text':text,'confirmed':False,
                'ready':True, 'readiness':readiness}
        if name=='confirm_pa_card':
            from .dialogue_confirmation import precommit_user_confirmation
            if self.ui_enabled and structured is not None:
                # structured_confirmation_evidence has just rechecked the
                # shared card contract under _owned's transaction locks. A
                # button names that exact display, not the last chat reply.
                # commit_confirmation/confirm_plan retain ownership, current
                # cycle, source and database invariants; no plan is fabricated.
                from .dialogue_confirmation import commit_confirmation as commit_bound_confirmation
                receipt = await commit_bound_confirmation(db, conversation=conversation, state=state,
                    user_id=self.user_id, pending=pending, message=user, review_action=None,
                    snapshot_hash=record_hash(pending), source='goal_card_button', boundary_message_id=user.id)
            else:
                receipt=await precommit_user_confirmation(db,session_id=self.session_id,user_id=self.user_id,
                    user_message_id=self.boundary,
                    confirmation_provider=None if self.assistant_message_id is not None or self.parallel_reply else self.provider,
                    following_assistant_message_id=self.assistant_message_id, confirmation_evidence=confirmation_evidence)
            if not receipt:raise ToolRejected('confirmation_not_verified')
            if self.ui_enabled:
                from .goal_card_workspace import sync_core_card
                confirmed = (await db.execute(select(schema.tables['module_two_record']).where(
                    schema.tables['module_two_record'].c.id == pending['id']))).mappings().one()
                await sync_core_card(db, conversation, state, 'confirmed', confirmed)
            return {'status':'confirmed','cycle_id':state['active_cycle_id'],'next_module':receipt[0]}
        raise ToolRejected('unknown_tool')


async def finalize_tool_display(db, *, session_id, user_id, assistant_message_id):
    """Bind the actually stored card to its version; no extraction or consent."""
    from .program_confirmation import draft
    from .dialogue_confirmation import fingerprint
    from .v2_workflow import record_steps
    await db.execute(select(schema.tables['user_profile'].c.uuid).where(schema.tables['user_profile'].c.uuid==user_id).with_for_update())
    await db.execute(select(Conversation).where(Conversation.session_id==session_id).with_for_update())
    conversation,state=await runtime_for(db,session_id)
    if not conversation or conversation.subject_id!=user_id or state['current_module']!='module_2':return
    display=(state['memory'] or {}).get('pa_tool_display')
    if not display:return
    latest_id=await db.scalar(select(ConversationMessage.id).where(ConversationMessage.conversation_id==conversation.id)
        .order_by(ConversationMessage.position.desc(),ConversationMessage.id.desc()).limit(1))
    if latest_id!=assistant_message_id:return
    assistant=await db.get(ConversationMessage,assistant_message_id)
    pending=await draft(db,state,user_id)
    if (not assistant or assistant.conversation_id!=conversation.id or assistant.role!='assistant'
        or display['text'] not in assistant.content or not pending or fingerprint(pending)!=display['fingerprint']):return
    previous=(await db.execute(select(ConversationMessage).where(ConversationMessage.conversation_id==conversation.id,
        ConversationMessage.position<assistant.position).order_by(ConversationMessage.position.desc()).limit(1))).scalar_one_or_none()
    if not previous or previous.id!=display['user_message_id']:return
    memory=dict(state['memory']);memory.pop('pa_tool_display',None)
    freshness=dict(memory.get('module_extraction_freshness') or {})
    freshness['module_2']={'assistant_message_id':assistant.id,'cycle_id':state['active_cycle_id']}
    memory['module_extraction_freshness']=freshness
    rt=schema.tables['conversation_runtime_states']
    await db.execute(update(rt).where(rt.c.conversation_id==conversation.id).values(memory=memory))
    await record_steps(db,session_id=session_id,user_id=user_id,module='module_2',requested_target='module_2',steps=[],
                       assistant_message_id=assistant.id,allow_transition=False)
