"""Every user message gets a full reply: later if a turn was stopped before any
text, cut off by a failure, or its page closed. A reply the user stopped
partway counts as finished."""
import asyncio
import json
import time

from sqlalchemy import select

from app.conversation_store import start_turn
from app.generation_control import GenerationRegistry
from app.models import ConversationMessage
from app.schemas import Message


def _leave_unanswered(client, auth_headers, store, db_sessionmaker, text, *, partial=None, error_code=None):
    """The saved user row, optionally followed by a cut-off reply."""
    sid = client.post('/api/conversations', headers=auth_headers).json()['session_id']
    subject = client.get('/api/auth/me', headers=auth_headers).json()['profile_uuid']

    async def write():
        async with db_sessionmaker() as db:
            uid = await start_turn(db, subject_id=subject, session_id=sid, user_text=text)
            reply_id = None
            if partial:
                user = await db.get(ConversationMessage, uid)
                row = ConversationMessage(conversation_id=user.conversation_id, position=user.position + 1,
                                          role='assistant', content=partial, error_code=error_code)
                db.add(row)
                await db.commit()
                reply_id = row.id
        await store.append(sid, Message(role='user', content=text))
        if partial:
            await store.append(sid, Message(role='assistant', content=partial))
        return uid, reply_id

    return (sid, *asyncio.run(write()))


def _resume(client, auth_headers, sid, uid, text):
    return client.post('/api/chat/stream', headers=auth_headers, json={
        'session_id': sid, 'message': text, 'resume_of_message_id': uid})


def test_resume_answers_the_saved_message_once(client, auth_headers, provider, store, db_sessionmaker):
    text = '确认这张核心目标卡，就按这个安排。'
    sid, uid, _ = _leave_unanswered(client, auth_headers, store, db_sessionmaker, text)
    response = _resume(client, auth_headers, sid, uid, text)
    assert response.status_code == 200 and 'event: persisted' in response.text

    saved = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages']
    assert [m['id'] for m in saved if m['role'] == 'user'] == [uid]
    assert saved[-1]['role'] == 'assistant' and saved[-1]['reply_to_message_id'] == uid
    # The model saw the user's words once, not a stale copy plus the new turn.
    assert sum(text in m.content for m in provider.seen[-1]) == 1
    assert _resume(client, auth_headers, sid, uid, text).status_code == 409


def test_reply_cut_off_by_a_failure_is_rewritten_in_place(client, auth_headers, provider, store, db_sessionmaker):
    text = '我刚才跑了15分钟'
    sid, uid, reply_id = _leave_unanswered(client, auth_headers, store, db_sessionmaker, text,
                                           partial='跑了十五分钟，很', error_code='provider_timeout')
    before = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages'][-1]
    assert before['reply_status'] == 'interrupted' and before['reply_resumable'] is True

    assert _resume(client, auth_headers, sid, uid, text).status_code == 200
    saved = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages']
    assert [m['id'] for m in saved if m['role'] == 'user'] == [uid]
    assert [m['id'] for m in saved if m['role'] == 'assistant'][-1] == reply_id
    assert saved[-1]['reply_status'] is None and saved[-1]['content'] != '跑了十五分钟，很'
    # The cut-off text is not fed back to the model as if it had been said.
    assert not any('跑了十五分钟，很' in m.content for m in provider.seen[-1])


def test_reply_the_user_stopped_partway_counts_as_finished(client, auth_headers, store, db_sessionmaker):
    text = '今天不太想动'
    sid, uid, _ = _leave_unanswered(client, auth_headers, store, db_sessionmaker, text,
                                    partial='没关系，我们', error_code='generation_cancelled')
    last = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages'][-1]
    assert last['reply_status'] == 'interrupted' and last['reply_resumable'] is False
    assert _resume(client, auth_headers, sid, uid, text).status_code == 409


def test_resume_refuses_stale_or_foreign_targets(client, auth_headers, store, db_sessionmaker):
    sid, uid, _ = _leave_unanswered(client, auth_headers, store, db_sessionmaker, '我刚才跑了15分钟')
    assert _resume(client, auth_headers, sid, uid, '别的话').status_code == 409
    assert _resume(client, auth_headers, sid, uid + 999, '我刚才跑了15分钟').status_code == 409
    assert _resume(client, auth_headers, 'not-owned', uid, '我刚才跑了15分钟').status_code == 404
    assert client.post('/api/chat', headers=auth_headers, json={
        'session_id': sid, 'message': '我刚才跑了15分钟', 'resume_of_message_id': uid}).status_code == 400
    messages = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages']
    assert messages[-1]['id'] == uid


def test_reply_is_saved_after_the_page_disconnects(client, auth_headers, provider, monkeypatch):
    original = provider.stream

    async def slow(**kwargs):
        await asyncio.sleep(0.5)
        async for item in original(**kwargs):
            yield item

    monkeypatch.setattr(provider, 'stream', slow)
    sid = client.post('/api/conversations', headers=auth_headers).json()['session_id']
    body = json.dumps({'session_id': sid, 'message': '我先走了'}).encode()

    async def open_then_leave():
        # Raw ASGI so the server sees a real disconnect after the first frame;
        # TestClient would read the whole body before closing.
        incoming = [{'type': 'http.request', 'body': body, 'more_body': False}]
        first_frame = asyncio.Event()

        async def receive():
            if incoming:
                return incoming.pop()
            await first_frame.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            if message['type'] == 'http.response.body' and message.get('body'):
                first_frame.set()

        headers = [(b'content-type', b'application/json'),
                   *[(k.lower().encode(), v.encode()) for k, v in auth_headers.items()]]
        await client.app({'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
                          'http_version': '1.1', 'method': 'POST', 'scheme': 'http',
                          'path': '/api/chat/stream', 'raw_path': b'/api/chat/stream', 'query_string': b'',
                          'root_path': '', 'headers': headers, 'client': ('test', 1),
                          'server': ('testserver', 80)}, receive, send)

    client.portal.call(open_then_leave)
    messages = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages']
    assert messages[-1]['role'] == 'user'  # the page left before the reply existed
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        messages = client.get('/api/conversations/' + sid, headers=auth_headers).json()['messages']
        if messages[-1]['role'] == 'assistant' and messages[-2]['content'] == '我先走了':
            break
        time.sleep(0.1)
    assert messages[-1]['role'] == 'assistant' and not messages[-1].get('reply_status')


def test_registry_reports_a_running_reply():
    registry = GenerationRegistry()
    entry = registry.begin('a', '1', 's')
    assert registry.running('a', 's') and not registry.running('b', 's')
    registry.finish(entry)
    assert not registry.running('a', 's')
