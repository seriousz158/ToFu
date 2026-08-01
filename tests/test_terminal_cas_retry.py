#!/usr/bin/env python3
"""Regression: the terminal ``_sync_result_to_conversation`` must RETRY on a
CAS miss instead of silently dropping the final turn, and must never clobber a
concurrent settings-only write with its own stale settings snapshot.

WHY
---
On a poor network the SSE `done` frame may never reach the browser, so the
frontend's ``finishStream`` sync never fires — the backend is the ONLY writer
of the final answer into ``conversations.messages``. The terminal write is
guarded by an optimistic lock. The old code did a SINGLE-SHOT CAS and, on a
miss, logged *"frontend likely synced first (safe)"* and returned — discarding
the final content. That assumption is exactly what a flaky network violates: a
concurrent partial-checkpoint / meta-cache write can advance the CAS token
while the frontend did NOT sync, so the answer is lost from the conversation
(survives only in ``task_results``).

The fix gives the terminal path the SAME bounded CAS-retry loop that
``_sync_partial_to_conversation`` already has: on a miss it re-reads the fresh
row, re-applies the SAME content-length guard (if the fresh row already holds
content >= ours → genuine frontend-won → skip), otherwise re-merges onto the
fresh tail and re-CASes (up to 3×).

FINDING-CP001D-22 / FINDING-CP001D-23 (terminal-settings ownership):
The terminal write used to assemble a FULL settings blob from its pre-write
snapshot and commit it inside the messages CAS. Settings-only writers
(``set_conversation_settings``) deliberately do NOT bump ``updated_at``/``rev``,
so a real settings-only race never tripped the CAS — the stale snapshot
silently overwrote the concurrent settings (uiTheme / frontendOnly / … lost),
and any non-empty ``activeTaskId`` was unconditionally nulled, even when a NEW
task owned it. The fix commits ONLY messages in the CAS, then re-merges the
terminal-owned settings keys field-by-field through the serialized settings
seam (per-conv lock re-reads the freshest blob), clearing ``activeTaskId`` only
when it still points at THIS task.

Tests (drive the REAL shipped ``_sync_result_to_conversation``):
  1. ``test_terminal_cas_retry_persists_after_miss`` — a concurrent writer
     changes conversation state between our read and our first UPDATE (forcing
     ONE CAS miss); the retry must re-read and STILL persist the full answer,
     and the fresh row's activeTaskId (owned by ANOTHER task) must survive the
     retry. ★ THE FIX. Revert the loop to a single-shot CAS and this FAILS
     (content lost). Revert the conditional activeTaskId clear and this FAILS
     (another task's id is nulled).
  2. ``test_terminal_cas_skips_when_frontend_won`` — the fresh row already
     holds content LONGER than ours (a real frontend win); the retry must NOT
     shrink it. ★ BEHAVIOR PRESERVATION (the historical "safe skip").
  3. ``test_terminal_settings_only_write_survives_terminal_sync`` — a REAL
     ``set_conversation_settings`` write (the shipped seam; no manual
     updated_at/rev bumps) lands before the first terminal UPDATE: the
     terminal sync must keep the concurrent settings, clear only its own
     activeTaskId, and leave updated_at/rev untouched by the settings seam.
     ★ FINDING-CP001D-22.
  4. ``test_new_task_active_task_id_survives_old_task_terminal_sync`` — after
     the freshness guard passed, a NEW task becomes latest and stamps
     activeTaskId via the real seam: the old task's terminal write must NOT
     null it. ★ FINDING-CP001D-23.
  5. ``test_settle_reconcile_preserves_concurrent_settings`` — the
     settle-time orphan sweep (same terminal-sync family) must also keep a
     concurrent settings-only write and only clear its own activeTaskId.
"""

import json as _json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Install Flask→Quart shim before importing routes (matches sibling tests).
import quart as _quart  # noqa: E402
sys.modules['flask'] = _quart


def _color(s, c): return f'\033[{c}m{s}\033[0m'
def _ok(msg): print(' ', _color('✓', '32'), msg)
def _fail(msg): print(' ', _color('✗', '31'), msg); sys.exit(1)


def _seed_conv(db, conv_id, messages):
    from lib.database._core_schema import CONVERSATIONS, upsert
    from lib.database import json_dumps_pg
    now_ms = int(time.time() * 1000)
    upsert(db, CONVERSATIONS, {
        'id': conv_id, 'user_id': 1, 'title': 'cas-test',
        'messages': json_dumps_pg(messages), 'msg_count': len(messages),
        'created_at': now_ms, 'updated_at': now_ms,
    }, insert_cols=['id', 'user_id', 'title', 'messages', 'msg_count',
                    'created_at', 'updated_at'], retry=True)
    db.commit()


def _seed_settings(db, conv_id, settings):
    from lib.database import db_execute_with_retry
    db_execute_with_retry(
        db, 'UPDATE conversations SET settings=? WHERE id=? AND user_id=1',
        (_json.dumps(settings), conv_id))
    db.commit()


def _read_tail(db, conv_id):
    row = db.execute('SELECT messages FROM conversations WHERE id=? AND user_id=1',
                     (conv_id,)).fetchone()
    msgs = _json.loads(row[0]) if isinstance(row[0], str) else row[0]
    return msgs


def _read_settings(db, conv_id):
    row = db.execute('SELECT settings FROM conversations WHERE id=? AND user_id=1',
                     (conv_id,)).fetchone()
    return _json.loads(row[0] or '{}')


def _read_tokens(db, conv_id):
    row = db.execute('SELECT updated_at, rev FROM conversations WHERE id=? AND user_id=1',
                     (conv_id,)).fetchone()
    return row[0], row[1]


def test_terminal_cas_retry_persists_after_miss():
    """A single CAS miss where the frontend did NOT sync fuller content must
    be recovered by the retry — final answer persisted — and the fresh row's
    activeTaskId (owned by another task) must survive the retry."""
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry
    from lib.tasks_pkg.manager import (create_task, _sync_result_to_conversation,
                                        _conv_latest_task, _conv_latest_task_lock)

    conv_id = 'cv-cas-retry'
    db = get_thread_db(DOMAIN_CHAT)
    # In-flight state: trailing empty assistant placeholder (short content).
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])

    # Wrap db.execute so the FIRST terminal UPDATE misses the optimistic lock:
    # right before it runs, a "concurrent writer" changes settings but leaves
    # the assistant body short (the flaky-network case). One-shot: subsequent
    # UPDATEs proceed unmolested so the retry can win.
    real_execute = db.execute
    state = {'bumped': False}
    OTHER_TASK_ID = 'task-other-owner'
    concurrent_settings = {
        'uiTheme': 'new',
        'frontendOnly': 'preserve',
        'activeTaskId': OTHER_TASK_ID,
    }

    def _intercept(sql, params=()):
        if (not state['bumped']
                and isinstance(sql, str)
                and 'UPDATE conversations' in sql
                and 'SET messages' in sql):
            state['bumped'] = True
            # The settings write advances the companion CAS token. Content
            # stays short, so the frontend did NOT win the answer body.
            real_execute(
                'UPDATE conversations SET settings=?, updated_at=? '
                'WHERE id=? AND user_id=1',
                (_json.dumps(concurrent_settings),
                 int(time.time() * 1000) + 777, conv_id))
            db.commit()
        return real_execute(sql, params)

    try:
        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        task['content'] = 'THE FULL FINAL ANSWER that must survive a CAS miss'
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']

        db.execute = _intercept
        try:
            _sync_result_to_conversation(task, {'finishReason': 'stop'})
        finally:
            db.execute = real_execute

        assert state['bumped'], 'interceptor never fired — test did not force a CAS miss'
        msgs = _read_tail(db, conv_id)
        assert len(msgs) == 2, f'expected 2 msgs, got {len(msgs)}'
        assert msgs[1]['role'] == 'assistant'
        assert msgs[1]['content'] == 'THE FULL FINAL ANSWER that must survive a CAS miss', (
            f'terminal write LOST after CAS miss — got {msgs[1]["content"]!r}. '
            'The retry loop must re-read and re-apply.')
        assert msgs[1].get('finishReason') == 'stop'
        settings = _read_settings(db, conv_id)
        assert settings.get('uiTheme') == 'new'
        assert settings.get('frontendOnly') == 'preserve'
        assert settings.get('activeTaskId') == OTHER_TASK_ID, (
            'terminal CAS retry must NOT clear an activeTaskId owned by '
            f'another task — got {settings.get("activeTaskId")!r}')
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db.execute = real_execute
        db_execute_with_retry(db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
        db.commit()
    _ok('terminal CAS miss is retried → final answer persisted (not silently dropped)')


def test_terminal_cas_skips_when_frontend_won():
    """Behaviour preservation: when a concurrent write installed content
    LONGER than the backend's, the retry must NOT shrink it (genuine
    frontend-won race → the historical safe skip)."""
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry, json_dumps_pg
    from lib.tasks_pkg.manager import (build_result_meta, create_task,
                                        _sync_result_to_conversation,
                                        _conv_latest_task, _conv_latest_task_lock)

    conv_id = 'cv-cas-frontend-won'
    db = get_thread_db(DOMAIN_CHAT)
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])

    real_execute = db.execute
    state = {'bumped': False}
    FRONTEND_FULL = 'FRONTEND ALREADY SYNCED A MUCH LONGER AND COMPLETE ANSWER ' * 3

    def _intercept(sql, params=()):
        if (not state['bumped']
                and isinstance(sql, str)
                and 'UPDATE conversations' in sql
                and 'SET messages' in sql):
            state['bumped'] = True
            # Concurrent FRONTEND write: installs LONGER content + bumps updated_at.
            winner = [
                {'role': 'user', 'content': 'U1', 'timestamp': 1},
                {'role': 'assistant', 'content': FRONTEND_FULL, 'timestamp': 2},
            ]
            real_execute(
                'UPDATE conversations SET messages=?, settings=?, updated_at=? '
                'WHERE id=? AND user_id=1',
                (json_dumps_pg(winner),
                 _json.dumps({'uiTheme': 'new', 'frontendOnly': 'preserve',
                              'activeTaskId': None}),
                 int(time.time() * 1000) + 777, conv_id))
            db.commit()
        return real_execute(sql, params)

    try:
        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        task['content'] = 'shorter backend answer'   # SHORTER than the frontend's
        task['status'] = 'done'
        task['finishReason'] = 'stop'
        task['compactionUsage'] = {
            'n_calls': 1,
            'prompt_tokens': 12,
            'completion_tokens': 3,
            'total_tokens': 15,
        }
        task['compactionUsageCalls'] = [{
            'seq': 1,
            'kind': 'L2',
            'model': 'audit-model',
            'provider_id': 'audit-provider',
            'usage': {
                'prompt_tokens': 12,
                'completion_tokens': 3,
                'total_tokens': 15,
            },
            'provenance': {
                'source': 'compaction_usage',
                'identity': 'compaction-1',
            },
        }]
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']
        # The terminal sync clears activeTaskId and updates its own sidebar
        # metadata.  Seed an unrelated frontend setting so the CAS retry can
        # prove it never writes this stale snapshot over a concurrent choice.
        _seed_settings(db, conv_id, {'uiTheme': 'old', 'activeTaskId': task['id']})

        db.execute = _intercept
        try:
            _sync_result_to_conversation(task, build_result_meta(task))
        finally:
            db.execute = real_execute

        assert state['bumped'], 'interceptor never fired'
        msgs = _read_tail(db, conv_id)
        assert msgs[1]['content'] == FRONTEND_FULL, (
            'behaviour regression: the retry SHRANK a longer frontend-won write. '
            f'got {msgs[1]["content"][:40]!r}')
        assert msgs[1].get('compactionUsage') == task['compactionUsage'], (
            'frontend-won CAS must still persist the backend-owned aggregate '
            'audit copy onto the longer conversation tail')
        assert msgs[1].get('compactionUsageCalls') == task['compactionUsageCalls'], (
            'frontend-won CAS must still persist the backend-owned per-call '
            'audit copy onto the longer conversation tail')
        settings = _read_settings(db, conv_id)
        assert settings.get('uiTheme') == 'new', (
            'frontend-won CAS retry must not overwrite a concurrent setting '
            'with its original settings snapshot')
        assert settings.get('frontendOnly') == 'preserve'
        # lastMsg* must reflect the FRONTEND-won committed tail (not the
        # backend's shorter assembled message).
        assert settings.get('lastMsgRole') == 'assistant'
        assert settings.get('lastMsgTimestamp') == 2
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db.execute = real_execute
        db_execute_with_retry(db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
        db.commit()
    _ok('terminal CAS skips when frontend genuinely won (longer content preserved)')


def test_terminal_settings_only_write_survives_terminal_sync():
    """FINDING-CP001D-22: a REAL settings-only write (via the shipped
    ``set_conversation_settings`` seam — no manual updated_at/rev bumps) that
    lands before the first terminal messages UPDATE must survive the terminal
    sync. The terminal write may clear only its OWN activeTaskId; all other
    concurrent settings keys stay; the settings seam must not move
    updated_at/rev (proving the test binds real seam behaviour)."""
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry
    from lib.conversations.settings_store import set_conversation_settings
    from lib.tasks_pkg.manager import (create_task, _sync_result_to_conversation,
                                        _conv_latest_task, _conv_latest_task_lock)

    conv_id = 'cv-settings-only-race'
    db = get_thread_db(DOMAIN_CHAT)
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])

    real_execute = db.execute
    state = {'bumped': False, 'tokens': None}

    def _intercept(sql, params=()):
        if (not state['bumped']
                and isinstance(sql, str)
                and 'UPDATE conversations' in sql
                and 'SET messages' in sql):
            state['bumped'] = True
            # Real settings-only writer, racing the terminal sync: it must not
            # bump updated_at/rev (sidebar-neutral). Prove that below.
            _u1, _r1 = _read_tokens(db, conv_id)
            set_conversation_settings(conv_id, {
                'uiTheme': 'new',
                'frontendOnly': 'preserve',
                'activeTaskId': task['id'],
            }, db=db)
            _u2, _r2 = _read_tokens(db, conv_id)
            state['tokens'] = (_u1, _r1, _u2, _r2)
        return real_execute(sql, params)

    try:
        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        task['content'] = 'FULL ANSWER that must coexist with concurrent settings'
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']
        # Seed a STALE settings snapshot (what the old composite CAS would
        # read before its UPDATE) so the old code demonstrably clobbers.
        _seed_settings(db, conv_id, {'uiTheme': 'old', 'activeTaskId': task['id']})

        db.execute = _intercept
        try:
            _sync_result_to_conversation(task, {'finishReason': 'stop'})
        finally:
            db.execute = real_execute

        assert state['bumped'], 'interceptor never fired — no terminal UPDATE seen'
        # The real settings seam must be sidebar-neutral (no token movement).
        _u1, _r1, _u2, _r2 = state['tokens']
        assert _u1 == _u2 and _r1 == _r2, (
            'the settings seam moved updated_at/rev — the test would not bind '
            f'the real settings-only behaviour (u {_u1}->{_u2}, r {_r1}->{_r2})')

        msgs = _read_tail(db, conv_id)
        assert msgs[1]['content'] == 'FULL ANSWER that must coexist with concurrent settings', (
            'terminal messages write LOST — got {msgs[1]["content"]!r}')
        settings = _read_settings(db, conv_id)
        assert settings.get('uiTheme') == 'new', (
            'stale settings snapshot clobbered the concurrent settings-only '
            f'write — uiTheme={settings.get("uiTheme")!r} (expected "new")')
        assert settings.get('frontendOnly') == 'preserve', (
            'concurrent non-terminal settings key was lost: '
            f'frontendOnly={settings.get("frontendOnly")!r}')
        assert settings.get('activeTaskId') is None, (
            'only the CURRENT task id may be cleared — '
            f'activeTaskId={settings.get("activeTaskId")!r}')
        # lastMsg* must derive from the COMMITTED tail, not a stale snapshot.
        assert settings.get('lastMsgRole') == 'assistant'
        assert settings.get('lastMsgTimestamp') == 2
        assert settings.get('lastFinishReason') == 'stop'
        assert settings.get('lastMsgHasOutput') is True
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db.execute = real_execute
        db_execute_with_retry(db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
        db.commit()
    _ok('real settings-only write survives terminal sync; own activeTaskId cleared only')


def test_new_task_active_task_id_survives_old_task_terminal_sync():
    """FINDING-CP001D-23: the old task passes the freshness guard, then a NEW
    task becomes latest and stamps activeTaskId through the real settings seam.
    The old task's terminal write must commit its body AND leave the new task's
    activeTaskId untouched."""
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry
    from lib.conversations.settings_store import set_conversation_settings
    from lib.tasks_pkg.manager import (create_task, _sync_result_to_conversation,
                                        _conv_latest_task, _conv_latest_task_lock)

    conv_id = 'cv-new-task-active-id'
    db = get_thread_db(DOMAIN_CHAT)
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])

    real_execute = db.execute
    state = {'bumped': False}
    NEW_TASK_ID = 'task-new-latest'

    def _intercept(sql, params=()):
        if (not state['bumped']
                and isinstance(sql, str)
                and 'UPDATE conversations' in sql
                and 'SET messages' in sql):
            state['bumped'] = True
            # A newer task supersedes the old one AFTER its freshness guard
            # passed, and stamps its own activeTaskId via the real seam.
            with _conv_latest_task_lock:
                _conv_latest_task[conv_id] = NEW_TASK_ID
            set_conversation_settings(conv_id, {
                'activeTaskId': NEW_TASK_ID,
                'uiTheme': 'new',
            }, db=db)
        return real_execute(sql, params)

    try:
        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        task['content'] = 'OLD TASK FINAL BODY'
        task['status'] = 'done'
        task['finishReason'] = 'stop'
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']
        # Old stale snapshot: this task used to own activeTaskId.
        _seed_settings(db, conv_id, {'uiTheme': 'old', 'activeTaskId': task['id']})

        db.execute = _intercept
        try:
            _sync_result_to_conversation(task, {'finishReason': 'stop'})
        finally:
            db.execute = real_execute

        assert state['bumped'], 'interceptor never fired'
        msgs = _read_tail(db, conv_id)
        assert msgs[1]['content'] == 'OLD TASK FINAL BODY', (
            'old task body must still commit (freshness guard had passed) — '
            f'got {msgs[1]["content"]!r}')
        assert msgs[1].get('finishReason') == 'stop'
        settings = _read_settings(db, conv_id)
        assert settings.get('activeTaskId') == NEW_TASK_ID, (
            'old task terminal sync cleared the NEW task\'s activeTaskId — '
            f'got {settings.get("activeTaskId")!r} (expected {NEW_TASK_ID!r})')
        assert settings.get('uiTheme') == 'new'
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db.execute = real_execute
        db_execute_with_retry(db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
        db.commit()
    _ok('old task terminal sync keeps the NEW task activeTaskId')


def test_settle_reconcile_preserves_concurrent_settings():
    """FINDING-CP001D-22/23 on the settle-time orphan sweep: a real settings-only
    write racing the reconcile UPDATE must survive; the sweep may clear only its
    own activeTaskId."""
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry
    from lib.conversations.settings_store import set_conversation_settings
    from lib.tasks_pkg.manager import (create_task, _sync_result_to_conversation,
                                        _conv_latest_task, _conv_latest_task_lock)

    conv_id = 'cv-settle-reconcile-race'
    db = get_thread_db(DOMAIN_CHAT)
    # Bare empty ghost tail → reconcile classifies 'delete' at settle time.
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])

    real_execute = db.execute
    state = {'bumped': False}

    def _intercept(sql, params=()):
        if (not state['bumped']
                and isinstance(sql, str)
                and 'UPDATE conversations' in sql
                and 'SET messages' in sql):
            state['bumped'] = True
            set_conversation_settings(conv_id, {
                'uiTheme': 'new',
                'frontendOnly': 'preserve',
                'activeTaskId': task['id'],
            }, db=db)
        return real_execute(sql, params)

    try:
        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        # No content/thinking/error/toolRounds → settle-time reconcile path.
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']
        _seed_settings(db, conv_id, {'uiTheme': 'old', 'activeTaskId': task['id']})

        db.execute = _intercept
        try:
            _sync_result_to_conversation(task, {})
        finally:
            db.execute = real_execute

        assert state['bumped'], 'interceptor never fired — reconcile UPDATE not seen'
        msgs = _read_tail(db, conv_id)
        assert len(msgs) == 1, f'orphan ghost was not swept — {len(msgs)} msgs remain'
        settings = _read_settings(db, conv_id)
        assert settings.get('uiTheme') == 'new', (
            'settle reconcile clobbered concurrent settings — '
            f'uiTheme={settings.get("uiTheme")!r}')
        assert settings.get('frontendOnly') == 'preserve'
        assert settings.get('activeTaskId') is None, (
            'settle reconcile must clear only its own activeTaskId — '
            f'got {settings.get("activeTaskId")!r}')
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db.execute = real_execute
        db_execute_with_retry(db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
        db.commit()
    _ok('settle-time reconcile keeps concurrent settings, clears only own activeTaskId')


def test_terminal_cas_exhaustion_never_merges_settings():
    """Requirement 11: when the bounded CAS retry is exhausted WITHOUT a
    confirmed commit or a confirmed frontend win, the terminal sync must NOT
    derive lastMsg* from its uncommitted assembly and must NOT clear
    activeTaskId — the concurrent settings stay exactly as-is."""
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry
    from lib.tasks_pkg.manager import (create_task, _sync_result_to_conversation,
                                        _conv_latest_task, _conv_latest_task_lock)

    conv_id = 'cv-cas-exhausted'
    db = get_thread_db(DOMAIN_CHAT)
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])

    real_execute = db.execute
    state = {'misses': 0}

    def _intercept(sql, params=()):
        if (isinstance(sql, str)
                and 'UPDATE conversations' in sql
                and 'SET messages' in sql):
            state['misses'] += 1
            # Every terminal UPDATE misses: bump the CAS token, keep the body
            # short (never a frontend win), never touch settings.
            real_execute(
                'UPDATE conversations SET updated_at=? WHERE id=? AND user_id=1',
                (int(time.time() * 1000) + state['misses'], conv_id))
            db.commit()
        return real_execute(sql, params)

    try:
        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        task['content'] = 'NEVER PERSISTED FINAL ANSWER'
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']
        _seed_settings(db, conv_id, {'uiTheme': 'old', 'activeTaskId': task['id']})

        db.execute = _intercept
        try:
            _sync_result_to_conversation(task, {'finishReason': 'stop'})
        finally:
            db.execute = real_execute

        assert state['misses'] >= 3, (
            f'expected all 3 CAS attempts to miss, got {state["misses"]}')
        msgs = _read_tail(db, conv_id)
        assert msgs[1]['content'] == '', (
            'uncommitted assembly leaked into the conversation after CAS '
            f'exhaustion — got {msgs[1]["content"]!r}')
        settings = _read_settings(db, conv_id)
        assert settings.get('uiTheme') == 'old'
        assert settings.get('activeTaskId') == task['id'], (
            'CAS-exhausted terminal sync cleared activeTaskId without a '
            f'committed or confirmed tail — got {settings.get("activeTaskId")!r}')
        assert 'lastMsgRole' not in settings and 'lastFinishReason' not in settings, (
            'CAS-exhausted terminal sync wrote lastMsg* from an uncommitted '
            'assembly — requirement 11 violated')
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db.execute = real_execute
        db_execute_with_retry(db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
        db.commit()
    _ok('CAS-exhausted terminal sync leaves settings untouched (no uncommitted refresh)')


def main():
    print()
    print(_color('═══ terminal _sync_result_to_conversation CAS-retry tests ═══', '36'))
    print()
    from tests._standalone_guard import guard_standalone_db
    guard_standalone_db('test_terminal_cas_retry.__main__')
    tests = [
        test_terminal_cas_retry_persists_after_miss,
        test_terminal_cas_skips_when_frontend_won,
        test_terminal_settings_only_write_survives_terminal_sync,
        test_new_task_active_task_id_survives_old_task_terminal_sync,
        test_settle_reconcile_preserves_concurrent_settings,
        test_terminal_cas_exhaustion_never_merges_settings,
    ]
    for fn in tests:
        try:
            fn()
        except AssertionError as e:
            _fail(f'{fn.__name__}: {e}')
        except Exception as e:
            import traceback
            traceback.print_exc()
            _fail(f'{fn.__name__}: unexpected {type(e).__name__}: {e}')
    print()
    print(_color(f'═══ ALL {len(tests)} CAS-RETRY TESTS PASSED ═══', '32'))
    print()


if __name__ == '__main__':
    main()
