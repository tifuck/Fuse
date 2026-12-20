"""The Desk can read a snapshot without consuming a result it won't show."""
import pytest

from app import assistant, assistant_actions, assistant_workspace, chat_runs, chat_threads, chats, db
from tests.core.auth._support import anonymous, sign_in
from tests.core.features._support import make_host, make_project
from tests.core.helpers import fake_provider, quick_user, run_async, text_frames
from tests.core.runs._support import settle
from tests.core.tools.conftest import _unprivileged_run_code  # noqa: F401

from ._brain import chat, no_runs, project_chat, quiet_board, set_settings, user_texts  # noqa: F401
from .test_decisions import _turn


def test_hidden_assistant_snapshot_does_not_consume_unread(web):
    uid = quick_user()
    sign_in(web, uid)
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (tid,))
    thread = web.get('/assistant/state?workspace=1').json()['thread']
    assert thread['unread'] and thread['updated_at']
    url = '/chat/threads/' + thread['id']
    assert web.get(url + '?peek=1').json()['unread']
    assert db.fetchone('SELECT unread FROM chat_threads WHERE id=?', (tid,))['unread']
    assert not web.get(url).json()['unread']
    assert not db.fetchone('SELECT unread FROM chat_threads WHERE id=?', (tid,))['unread']


def test_search_page_returns_matching_source_and_rechecks_reach(web):
    anonymous(web)
    args = {'query': 'snapshots', 'role': 'both', 'archived': False}
    assert web.post('/assistant/search', json=args).status_code == 401
    uid = quick_user()
    sign_in(web, uid)
    _, public = chat(uid, messages=[{'id': 'snap', 'role': 'user', 'content': 'Check snapshots'}])
    response = web.post('/assistant/search', json=args)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    [hit] = response.json()['matches']
    assert hit['chat'] == public and hit['role'] == 'user' and hit['message_id'] == 'snap'
    assert web.post('/assistant/search', json={**args, 'role': 'invalid'}).status_code == 422
    set_settings(uid, level='off')
    denied = web.post('/assistant/search', json=args)
    assert denied.status_code in (200, 422) and not denied.json().get('matches')
    web.headers['x-csrf-token'] = 'wrong'
    assert web.post('/assistant/search', json=args).status_code == 403


def test_project_approval_starts_one_worker_then_answers_in_the_original_assistant(web, monkeypatch):
    uid = quick_user()
    sign_in(web, uid)
    set_settings(uid, level='suggest')
    host = make_host(uid)
    projects = [make_project(uid, host, name) for name in ('Minecraft', 'Roblox')]
    target, other = [chat(uid, 'Nightly backups', kind='project', host_id=host, project_id=p) for p in projects]
    code = f"await workspace('send_to_chat', {{project:'{projects[0]}',chat:'{target[1]}',text:'Check the last seven backups.'}})"
    _, trace, _ = _turn(uid, 'Check Minecraft backups', code)
    [proposal] = trace['proposals']
    assert proposal['args']['destination']['project'] == 'Minecraft'
    with monkeypatch.context() as patch:
        start = no_runs(patch)
        payload = {'proposal': proposal, 'summarize': True}
        assert web.post('/assistant/actions', json=payload).json()['ok']
        assert not web.post('/assistant/actions', json=payload).json()['ok']
        start.assert_awaited_once()
        run = start.await_args.args[-1]
    assert user_texts(target[0])[-1].endswith('Check the last seven backups.')
    assert not user_texts(other[0])

    async def finish():
        await chat_runs.start(chat_runs.internal_request(uid), {'id': uid}, run)
        await settle()
        chat_runs.sweep_wakes()
        await settle()

    with fake_provider(text_frames('Worker evidence: 7/7 snapshots'), text_frames('All seven nights are covered.')) as provider:
        run_async(finish())
    _, summary = provider.bodies
    assert not summary.get('tools') and '7/7 snapshots' in summary['messages'][-1]['content']
    [card] = web.get('/assistant/receipts').json()['delegations']
    answer = chats.get_thread(uid, assistant.ensure_thread(uid))['messages'][-1]
    assert card['summary_status'] == 'completed' and card['summary_message_id'] == answer['id']
    assert answer['content'] == 'All seven nights are covered.'


def test_model_must_supply_the_intended_project_for_a_project_chat(adb):
    uid = quick_user()
    set_settings(uid, level='suggest')
    _, _, public = project_chat(uid)
    batch = assistant_workspace.Batch(uid, assistant.ensure_thread(uid), {})
    batch.pending = ('send_to_chat', {'chat': public, 'text': 'Check'})
    with pytest.raises(assistant_actions.ActionError, match='intended project'):
        run_async(batch.commit())


def test_assistant_cannot_unarchive_on_a_racing_project_start(adb, monkeypatch):
    uid = quick_user()
    settings = set_settings(uid, level='suggest')
    assistant.update_profile(uid, {'model': 'offline'})
    pid, _, _ = project_chat(uid)
    checked = assistant_actions.check(uid, settings, 'start_chat', {'project': str(pid), 'text': 'Verify'})
    proposal = assistant_actions.propose(uid, 'start_chat', checked, origin=assistant.ensure_thread(uid))
    create = chat_threads.create_thread

    def archive_before_create(*args, **kwargs):
        db.execute('UPDATE user_projects SET archived=1 WHERE id=?', (pid,))
        return create(*args, **kwargs)

    monkeypatch.setattr(chat_threads, 'create_thread', archive_before_create)
    _, result = run_async(assistant_actions.confirm(uid, proposal))
    assert not result['ok'] and 'archived' in result['error']
    assert db.fetchone('SELECT archived FROM user_projects WHERE id=?', (pid,))['archived']
