"""Bounded, process-local scrollback pages and undo points.

The canonical transcript stays in chat_threads. Nothing here grants access:
readers check ownership and revision in the database before every lookup.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import zlib
from uuid import uuid4

from . import chat_tx, db
from .chat_schema import ChatValidationError, UNREADABLE_TRANSCRIPT, stored_messages

PAGE_SIZE = 16


class _Cache:
    def __init__(self, budget, ttl):
        self.budget, self.ttl = budget, ttl
        self.entries = {}
        self.lock = threading.Lock()
        self.size = 0

    def put(self, key, value, size):
        if size > self.budget:
            return
        with self.lock:
            self._drop(key)
            while len(self.entries) >= 512 or self.size + size > self.budget:
                self._drop(next(iter(self.entries)))
            self.entries[key] = time.monotonic() + self.ttl, value, size
            self.size += size

    def _drop(self, key):
        old = self.entries.pop(key, None)
        if old:
            self.size -= old[2]

    def get(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if entry and entry[0] > time.monotonic():
                return entry[1]
            self._drop(key)

    def forget(self, user_id, ids):
        with self.lock:
            for key in list(self.entries):
                if key[1] == user_id and key[2] in ids:
                    self._drop(key)


_pages = _Cache(64 << 20, 120)
_points = _Cache(96 << 20, 12 * 3600)


def forget(user_id, ids):
    for cache in (_pages, _points):
        cache.forget(user_id, ids)


def _key(user_id, pk, token):
    return db.connect(), user_id, pk, token


def open_size(rows, size):
    """Keep the newest turn intact, but don't open megabytes of older tool logs."""
    remaining = 256_000
    for count, msg in enumerate(reversed(rows[-size:])):
        remaining -= len(msg.get('content') or '') + len(msg.get('reasoning') or '')
        for tool in msg.get('tools') or ():
            remaining -= sum(len(v) for v in tool.values() if isinstance(v, str))
        if remaining < 0 and count >= 2:
            return count
    return size


def window(conn, user_id, pk, view, size, raw):
    """Detach the prefix before settlement mutates the displayed rows."""
    from . import chat_views

    rows = view['messages']
    start = max(0, len(rows) - size)
    # A live turn can span several steers. Its updates need all those rows.
    if view.get('run'):
        start = next((i for i, m in enumerate(rows[:start]) if m.get('tools_live')), start)
    view['history_start'] = start
    if not start:
        return
    prefix, view['messages'] = rows[:start], rows[start:]
    # The media menus cover the thread, not just the loaded turns. Send
    # references, not tool output or artifact bodies.
    media = []
    for i, msg in enumerate(prefix):
        tools = [{k: t[k] for k in ('id', 'name', 'status', 'identifier', 'version', 'title', 'icon', 'visibility',
                                    'display', 'image', 'path', 'host') if k in t}
                 for t in msg.get('tools') or [] if t.get('name') in chat_views.ARTIFACT_TOOLS
                 or (t.get('name') == 'read_file' and t.get('image'))]
        if tools:
            media.append({'index': i, 'tools': tools})
    view['history_media'] = chat_views.settle_artifact_traces(conn, user_id, media)
    # A writer's view is not committed yet. A rollback could reuse the revision.
    if raw is None:
        return
    # Estimate the decoded prefix conservatively from the entire stored row.
    newer = _spawns(view['messages'])
    _pages.put(_key(user_id, pk, view['revision']), (prefix + [{'id': rows[start]['id']}], newer), 4 * len(raw))


def _spawns(rows):
    return {t['child_id'] for m in rows for t in m.get('tools') or []
            if t.get('name') == 'spawn_subagent' and t.get('child_id') and not t.get('steered')
            and t.get('summary') != 'Follow-up delivered' and t.get('kind') != 'steer_failed'}


def page(user_id, thread_id, revision, before, anchor):
    from . import chat_threads, chat_views, skill_proposals

    with db.tx() as conn:
        conn.execute('BEGIN')
        pk = chat_threads.resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            raise ChatValidationError('Chat not found', 404)
        row = conn.execute('SELECT public_id, revision FROM chat_threads WHERE id=? AND user_id=?', (pk, user_id)).fetchone()
        chat_tx.check_revision(row['revision'], revision)
        cached = _pages.get(_key(user_id, pk, revision))
        if cached is None or before >= len(cached[0]):
            # A cold page, or a client that appended since the initial read.
            # Rebuild the projection, never the provider replay or its meter.
            raw = conn.execute('SELECT messages FROM chat_threads WHERE id=? AND user_id=?', (pk, user_id)).fetchone()[0]
            rows = _stored(raw)
            run = chat_views.run_view(conn.execute(
                f'SELECT {chat_views.RUN_COLUMNS} FROM chat_runs WHERE active_parent_thread=? AND user_id=?',
                (pk, user_id)).fetchone())
            if run:
                request = run.get('request') or {}
                live = chat_views.display_messages(request, chat_views._live_message(run), run['message_id'], live=True)
                rows = chat_views._project_thread_messages(rows, live, request)
            cached = rows, set()
            if not run:
                _pages.put(_key(user_id, pk, revision), cached, 4 * len(raw))
        rows, newer = cached
        if not 0 < before < len(rows) or rows[before]['id'] != anchor:
            raise ChatValidationError('History cursor no longer matches this chat', 409)
        start = max(0, before - PAGE_SIZE)
        messages = copy.deepcopy(rows[start:before])
        chat_views.settle_spawn_traces(conn, user_id, messages, newer=newer | _spawns(rows[before:]))
        chat_views.settle_command_traces(conn, user_id, pk, messages)
        chat_views.settle_artifact_traces(conn, user_id, messages)
        skill_proposals.settle_cards(conn, user_id, pk, messages)
        return pk, dict(id=row['public_id'] or str(pk), revision=revision, history_start=start,
                        before=before, anchor=anchor, messages=messages)


def _stored(raw):
    rows = stored_messages(raw)
    if rows is None:
        raise ChatValidationError(UNREADABLE_TRANSCRIPT, 409)
    return rows


def _encode(rows):
    return json.dumps(rows, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()


def _save(user_id, pk, token, at, removed, guard):
    data = zlib.compress(json.dumps(removed, ensure_ascii=False, separators=(",", ":")).encode(), 1)
    if len(data) > _points.budget:
        raise ChatValidationError('This edit is too large to undo safely', 413)
    _points.put(_key(user_id, pk, token), (at, data, guard), len(data))
    return token


def replacement(user_id, pk, revision, at, command):
    """Capture Retry's old suffix before start_turn checks the same revision.
    A lost ACK retrieves the same point via the accepted command id."""
    if type(at) is not int or at < 0:
        raise ChatValidationError('Invalid replacement index')
    token = 'retry:' + command
    row = db.fetchone('SELECT messages FROM chat_threads WHERE user_id=? AND id=? AND revision=? '
                      'AND NOT EXISTS (SELECT 1 FROM chat_commands WHERE user_id=? AND command_id=?)', (user_id, pk, revision, user_id, command))
    if row is not None:
        rows = _stored(row['messages'])
        if at < len(rows):
            _save(user_id, pk, token, at, rows[at:], None)
    return token


def change(conn, row, action):
    """Apply one splice to canonical rows. The inverse is bound to its output."""
    user_id, pk = row['user_id'], row['id']
    rows = _stored(row['messages'])
    end = rows[-1]['id'] if rows else None
    if action.get('end') != end:
        raise ChatValidationError('History changed elsewhere', 409)
    if set(action) == {'restore', 'end'} and isinstance(action['restore'], str):
        point = _points.get(_key(user_id, pk, action['restore']))
        if not point:
            raise ChatValidationError('This history point has expired', 410)
        at, saved, guard = point
        if guard is None:
            # The replacement reply fills in after admission. Its id, not
            # its unfinished text, proves this is still the accepted branch.
            command = action['restore'].removeprefix('retry:')
            accepted = conn.execute('SELECT result FROM chat_commands WHERE command_id=? AND user_id=?', (command, user_id)).fetchone()
            run_id = json.loads(accepted[0]).get('run_id') if accepted else None
            valid = len(rows) == at + 2 and conn.execute(
                'SELECT 1 FROM chat_runs WHERE id=? AND user_id=? AND thread_id=? AND message_id=?',
                (run_id, user_id, pk, end)).fetchone()
        else:
            valid = hashlib.sha256(_encode(rows)).digest() == guard
        if not valid:
            raise ChatValidationError('History changed elsewhere', 409)
        updated = rows[:at] + json.loads(zlib.decompress(saved))
        if len({msg['id'] for msg in updated}) != len(updated):
            raise ChatValidationError('History changed elsewhere', 409)
    elif set(action) == {'cut', 'end'} and isinstance(action['cut'], str):
        at = next((i for i, m in enumerate(rows) if m['id'] == action['cut']), None)
        if at is None:
            raise ChatValidationError('History changed elsewhere', 409)
        updated = rows[:at]
    elif set(action) == {'detach', 'index', 'end'} and type(action['index']) is int:
        at = next((i for i, m in enumerate(rows) if m['id'] == action['detach'] and m['role'] == 'user'), None)
        files = list(rows[at].get('attachments') or []) if at is not None else []
        if not 0 <= action['index'] < len(files):
            raise ChatValidationError('Attachment not found', 409)
        files.pop(action['index'])
        msg = dict(rows[at])
        if files:
            msg['attachments'] = files
        else:
            msg.pop('attachments', None)
        updated = rows[:at] + ([msg] if files or msg['content'].strip() else []) + rows[at + 1:]
    else:
        raise ChatValidationError('Invalid history command')
    token = _save(user_id, pk, uuid4().hex, at, rows[at:], hashlib.sha256(_encode(updated)).digest())
    return rows, updated, {'restore': token, 'end': updated[-1]['id'] if updated else None}
