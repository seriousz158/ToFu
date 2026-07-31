"""TASK-001 CP-001C: receipt rehydrate and terminal DEGRADED behavior.

The tests exercise only local fakes.  They deliberately read the raw
conversation seam because the prompt transform drops internal APPLIED marker
metadata for later tasks in the same conversation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest


FIXTURE_DIR = Path(__file__).parent / 'fixtures'
REHYDRATE_FIXTURE = FIXTURE_DIR / 'rehydrate-pages-v1.json'
DEGRADED_FIXTURE = FIXTURE_DIR / 'degraded-matrix-v1.json'


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _canonical_sha256(value) -> str:
    from lib.telemetry_export.canonical_json import canonical_json_bytes

    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _scope_sha256(task: dict, conv_id: str) -> str:
    project = ((task.get('config') or {}).get('projectPath') or '').strip()
    if project:
        project = os.path.normpath(project)
    return _canonical_sha256({
        'version': 1,
        'principal': task.get('_profileScope') or 'user_id:1',
        'project': project,
        'branch': 'main',
        'conv_id': conv_id,
    })


def _caller_tools() -> list[dict]:
    return [
        {
            'type': 'function',
            'function': {
                'name': 'read_files',
                'description': 'Read source files.',
                'parameters': {'type': 'object', 'properties': {},
                               'additionalProperties': False},
            },
        },
        {
            'type': 'function',
            'function': {
                'name': 'bash',
                'description': 'Run a local command.',
                'parameters': {'type': 'object', 'properties': {},
                               'additionalProperties': False},
            },
        },
    ]


def _active_task(fx: dict, *, task_id: str | None = None) -> dict:
    return {
        'id': task_id or fx['later_task_id'],
        'convId': fx['conv_id'],
        'status': 'running',
        'aborted': False,
        'config': {'agenticContextMode': 'on'},
        '_agenticContextState': 'ACTIVE',
    }


def _marker(fx: dict, task: dict, archive, **overrides) -> dict:
    from lib.tasks_pkg.agent_context.checkpoint import MARKER_FIELD

    meta = {
        'version': 1,
        'status': 'APPLIED',
        'checkpoint_id': fx['checkpoint_id'],
        'archive_id': fx['archive_id'],
        'source_task_id': fx['source_task_id'],
        'source_round': 4,
        'scope_sha256': _scope_sha256(task, fx['conv_id']),
        'content_sha256': _canonical_sha256(archive),
    }
    meta.update(overrides)
    return {
        'role': 'assistant',
        'content': 'checkpoint receipt',
        MARKER_FIELD: meta,
    }


def _raw_with_marker(fx: dict, task: dict, archive, **overrides) -> list:
    return [
        {'role': 'user', 'content': 'Earlier task request.'},
        _marker(fx, task, archive, **overrides),
        {'role': 'user', 'content': 'Later task request.'},
        {'role': 'assistant', 'content': 'Later task live response.'},
    ]


class _ReadStore:
    def __init__(self, raw, archives: dict[tuple[int, str], list] | None = None):
        self.raw = copy.deepcopy(raw)
        self.archives = {
            key: copy.deepcopy(value) for key, value in (archives or {}).items()
        }
        self.raw_calls: list[str] = []
        self.archive_calls: list[tuple[int, str]] = []

    def load_raw(self, conv_id):
        self.raw_calls.append(conv_id)
        return copy.deepcopy(self.raw), 7

    def load_archive(self, archive_id, conv_id):
        key = (archive_id, conv_id)
        self.archive_calls.append(key)
        value = self.archives.get(key)
        return copy.deepcopy(value) if value is not None else None


class _ApplyStore(_ReadStore):
    def __init__(self, raw, *, cas_results=None, error: bool = False):
        super().__init__(raw)
        self.rev = 7
        self.cas_results = list(cas_results or [1])
        self.error = error
        self.cas_calls: list[tuple[str, list, int]] = []

    def load_raw(self, conv_id):
        self.raw_calls.append(conv_id)
        if self.error:
            raise RuntimeError('injected raw-store failure')
        return copy.deepcopy(self.raw), self.rev

    def cas(self, conv_id, messages, expected_rev):
        self.cas_calls.append((conv_id, copy.deepcopy(messages), expected_rev))
        result = self.cas_results.pop(0) if self.cas_results else 1
        self.rev += 1
        if result:
            self.raw = copy.deepcopy(messages)
        return result


def _patch_read_seams(monkeypatch, store: _ReadStore) -> None:
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.load_raw_conversation', store.load_raw)
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.load_transcript_archive',
        store.load_archive, raising=False)


def _result(task: dict, call_id: str, args: dict, round_num: int = 0) -> dict:
    from lib.tasks_pkg.agent_context.checkpoint import rehydrate_tool_result

    return json.loads(rehydrate_tool_result(
        task=task, tool_call_id=call_id, fn_args=copy.deepcopy(args),
        round_num=round_num))


def _page_budget(messages: list, checkpoint_id: str) -> int:
    """Smallest budget that still accepts a page holding only messages[0].

    Derived from the production wire measure so the paging contract tracks
    the real ACCEPTED-payload price instead of a raw-item approximation.
    """
    from lib.tasks_pkg.agent_context.checkpoint import (
        _rehydrate_page_wire_tokens)

    return max(1, _rehydrate_page_wire_tokens([messages[0]], checkpoint_id))


def _wire_tokens(payload: dict) -> int:
    """Price the COMPLETE tool message carrying ``payload`` to the model.

    This is the same estimator the next round's request assembly applies:
    the serialized tool-result content string plus the fixed structural
    overhead of the full message. An ACCEPTED page whose complete tool
    message exceeds ``max_tokens`` provably breaks the bounded-restore
    contract, even when its JSON text alone would fit.
    """
    from lib.token_counter.heuristic import cheap_estimate

    return cheap_estimate([{
        'role': 'tool',
        'tool_call_id': 'call_wire_probe',
        'content': json.dumps(payload, ensure_ascii=False, sort_keys=True),
    }])


def _content_only_budget(messages: list, checkpoint_id: str) -> int:
    """The worst-shape payload price WITHOUT the tool-message overhead.

    A budget at exactly this value is the critical point for the wire
    pricing contract: a handler that prices only the JSON text ACCEPTs the
    page even though the complete tool message the model receives exceeds
    the budget.
    """
    from lib.token_counter.heuristic import cheap_estimate_text

    payload = {
        'status': 'ACCEPTED',
        'checkpoint_id': checkpoint_id,
        'messages': messages,
        'returned_tokens': 8000,
        'complete': False,
        'next_cursor': '0' * 32,
    }
    return cheap_estimate_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _large_prose_archive_item(lines: int) -> dict:
    """One raw assistant item whose nested toolContent is large prose.

    Numbered report lines price at the sparse (//3) heuristic rate, so the
    line count controls the wire-token size of a page carrying this item.
    """
    body = '\n'.join(
        f'line {i:03d}: module report segment alpha bravo charlie delta '
        f'status ok, files scanned steady' for i in range(1, lines + 1))
    return {
        'role': 'assistant',
        'content': '',
        'toolRounds': [{
            'toolName': 'run_command',
            'toolArgs': '{"command": "report"}',
            'toolContent': body,
        }],
    }


def _valid_args(fx: dict, budget: int, cursor: str | None = None,
                checkpoint_id: str | None = None) -> dict:
    args = {
        'checkpoint_id': checkpoint_id or fx['checkpoint_id'],
        'max_tokens': budget,
        'reason': fx['reason'],
    }
    if cursor is not None:
        args['cursor'] = cursor
    return args


def _assert_context_tools_removed(task: dict, supplied_tools: list,
                                  caller_tools: list) -> None:
    from lib.tasks_pkg.agent_context.activation import maybe_activate_context_tools

    before = copy.deepcopy(caller_tools)
    returned, has_real, cap = maybe_activate_context_tools(
        task=task, cfg=task['config'], tool_list=supplied_tools,
        has_real_tools=True, max_tool_rounds=50, model='gpt-4o-mini',
        messages=[])
    assert returned is task['_tool_schema']
    assert returned == caller_tools == before
    assert [tool['function']['name'] for tool in returned] == ['read_files', 'bash']
    assert returned[0] is caller_tools[0]
    assert returned[1] is caller_tools[1]
    assert has_real is True and cap == 50


def _network_guard():
    calls = {'httpx_client_send': 0, 'httpx_async_client_send': 0,
             'requests_session_send': 0}

    def _blocked(name):
        def _send(*args, **kwargs):
            calls[name] += 1
            raise AssertionError(f'external network transport reached: {name}')
        return _send

    return calls, (
        patch('httpx.Client.send', _blocked('httpx_client_send')),
        patch('httpx.AsyncClient.send', _blocked('httpx_async_client_send')),
        patch('requests.Session.send', _blocked('requests_session_send')),
    )


@pytest.mark.unit
def test_rehydrate_same_scope_across_tasks_is_bounded(monkeypatch):
    """TEST-001-05: verified same-scope receipt pages are complete, ordered,
    cursor-bounded, and fail closed before any unverified archive is returned.
    """
    fx = _load(REHYDRATE_FIXTURE)
    archive = copy.deepcopy(fx['archive_messages'])
    budget = _page_budget(archive, fx['checkpoint_id'])
    calls, guards = _network_guard()
    with guards[0], guards[1], guards[2]:
        # A later task in the same conversation rehydrates a page at a time.
        task = _active_task(fx)
        store = _ReadStore(
            _raw_with_marker(fx, task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, store)

        first_args = _valid_args(fx, budget)
        first = _result(task, 'call_page_1', first_args, round_num=0)
        assert set(first) == {
            'status', 'checkpoint_id', 'messages', 'returned_tokens',
            'complete', 'next_cursor',
        }
        assert first['status'] == 'ACCEPTED'
        assert first['checkpoint_id'] == fx['checkpoint_id']
        assert first['messages'] == [archive[0]]
        assert first['returned_tokens'] <= budget
        assert first['complete'] is False

        second_args = _valid_args(fx, budget, first['next_cursor'])
        second_wire = json.dumps(second_args, sort_keys=True)
        second = _result(task, 'call_page_2', second_args, round_num=1)
        assert second['messages'] == [archive[1]]
        assert second['complete'] is False
        assert json.dumps(second_args, sort_keys=True) == second_wire
        archive_reads_before_replay = len(store.archive_calls)
        assert _result(task, 'call_page_2', second_args, round_num=1) == second
        assert len(store.archive_calls) == archive_reads_before_replay

        third = _result(task, 'call_page_3',
                        _valid_args(fx, budget, second['next_cursor']),
                        round_num=2)
        assert set(third) == {
            'status', 'checkpoint_id', 'messages', 'returned_tokens', 'complete',
        }
        assert third['messages'] == [archive[2]]
        assert third['complete'] is True
        assert third['returned_tokens'] <= budget
        assert store.archive_calls == [(fx['archive_id'], fx['conv_id'])] * 3

        # A parameter problem is a normal reject and never touches history.
        for value in fx['invalid_max_tokens']:
            invalid_task = _active_task(fx, task_id=f'task_invalid_{value!r}')
            invalid_store = _ReadStore(
                _raw_with_marker(fx, invalid_task, archive),
                {(fx['archive_id'], fx['conv_id']): archive})
            _patch_read_seams(monkeypatch, invalid_store)
            invalid = _result(invalid_task, f'call_invalid_{value!r}', {
                'checkpoint_id': fx['checkpoint_id'], 'max_tokens': value,
                'reason': fx['reason'],
            })
            assert invalid['status'] == 'REJECTED'
            assert invalid['code'] == 'SCHEMA_VIOLATION'
            assert invalid_task['_agenticContextState'] == 'ACTIVE'
            assert invalid_store.raw_calls == [] and invalid_store.archive_calls == []

        # No marker or an orphan archive is rejected before the archive seam.
        for case in fx['negative_cases']:
            case_task = _active_task(fx, task_id=f"task_negative_{case['name']}")
            raw = _raw_with_marker(fx, case_task, archive)
            archives = {(fx['archive_id'], fx['conv_id']): archive}
            if case['kind'] in ('no_marker', 'orphan'):
                raw = [message for message in raw
                       if message.get('content') != 'checkpoint receipt']
            elif case['kind'] == 'marker_version':
                raw = _raw_with_marker(fx, case_task, archive, version=2)
            elif case['kind'] == 'marker_role':
                raw[1]['role'] = 'user'
            elif case['kind'] == 'scope':
                raw = _raw_with_marker(fx, case_task, archive,
                                       scope_sha256='0' * 64)
            elif case['kind'] == 'hash':
                archives[(fx['archive_id'], fx['conv_id'])] = archive[:-1]
            elif case['kind'] == 'retention':
                archives = {}
            elif case['kind'] == 'other_conversation':
                archives = {(fx['archive_id'], 'conv_other'): archive}
            case_store = _ReadStore(raw, archives)
            _patch_read_seams(monkeypatch, case_store)
            rejected = _result(case_task, f"call_{case['name']}",
                               _valid_args(fx, budget))
            assert rejected['status'] == 'REJECTED', case['name']
            assert rejected['code'] == case['code'], case['name']
            if case['degraded']:
                assert case_task['_agenticContextState'] == 'DEGRADED', case['name']
                assert (case_task['_agenticContextDegradedReason']
                        == 'REHYDRATE_INVARIANT'), case['name']
            else:
                assert case_task['_agenticContextState'] == 'ACTIVE', case['name']
            if case['kind'] in ('no_marker', 'orphan', 'marker_version',
                                'marker_role', 'scope'):
                assert case_store.archive_calls == [], case['name']
            else:
                assert case_store.archive_calls == [
                    (fx['archive_id'], fx['conv_id'])], case['name']

        # Receipt validation precedes cursor validation. An arbitrary cursor
        # cannot turn a missing APPLIED receipt into a terminal mismatch.
        marker_priority_task = _active_task(fx, task_id='task_marker_priority')
        marker_priority_store = _ReadStore(
            [], {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, marker_priority_store)
        marker_priority = _result(
            marker_priority_task, 'call_marker_priority',
            _valid_args(fx, budget, 'cursor-tampered'))
        assert marker_priority['status'] == 'REJECTED'
        assert marker_priority['code'] == 'CHECKPOINT_NOT_APPLIED'
        assert marker_priority_task['_agenticContextState'] == 'ACTIVE'
        assert marker_priority_store.archive_calls == []

        # A failure before or while acquiring the task-local lock is still an
        # internal rehydrate failure and must fail closed rather than escape.
        lock_failure_task = _active_task(fx, task_id='task_lock_failure')
        lock_failure_task['_agenticContextCheckpointLock'] = object()
        lock_failure = _result(lock_failure_task, 'call_lock_failure',
                               _valid_args(fx, budget))
        assert lock_failure['status'] == 'REJECTED'
        assert lock_failure['code'] == 'STATE_DEGRADED'
        assert lock_failure_task['_agenticContextState'] == 'DEGRADED'
        assert lock_failure_task['_agenticContextDegradedReason'] == 'APPLY_ERROR'

        ledger_failure_task = _active_task(fx, task_id='task_ledger_failure')
        ledger_failure_task['_agenticContextRehydrateCalls'] = object()
        ledger_failure = _result(ledger_failure_task, 'call_ledger_failure',
                                 _valid_args(fx, budget))
        assert ledger_failure['status'] == 'REJECTED'
        assert ledger_failure['code'] == 'STATE_DEGRADED'
        assert ledger_failure_task['_agenticContextState'] == 'DEGRADED'
        assert isinstance(ledger_failure_task['_agenticContextRehydrateCalls'], dict)

        # A first complete element over budget is rejected intact and cannot
        # consume or generate a continuation cursor.
        budget_task = _active_task(fx, task_id='task_budget')
        budget_store = _ReadStore(
            _raw_with_marker(fx, budget_task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, budget_store)
        too_small = _result(budget_task, 'call_too_small',
                            _valid_args(fx, budget - 1))
        assert too_small['status'] == 'REJECTED'
        assert too_small['code'] == 'FIRST_ITEM_EXCEEDS_BUDGET'
        assert budget_task['_agenticContextState'] == 'ACTIVE'
        assert not budget_task.get('_agenticContextRehydrateCursors')

        # Independent checkpoints own independent cursor streams. Starting
        # checkpoint B from page one cannot expire checkpoint A's continuation.
        parallel_fx = copy.deepcopy(fx)
        parallel_fx.update({
            'checkpoint_id': 'cp1_rehydrate_parallel',
            'archive_id': fx['archive_id'] + 1,
        })
        parallel_task = _active_task(fx, task_id='task_parallel_checkpoints')
        parallel_raw = _raw_with_marker(fx, parallel_task, archive)
        parallel_raw.insert(2, _marker(parallel_fx, parallel_task, archive))
        parallel_store = _ReadStore(
            parallel_raw,
            {
                (fx['archive_id'], fx['conv_id']): archive,
                (parallel_fx['archive_id'], fx['conv_id']): archive,
            })
        _patch_read_seams(monkeypatch, parallel_store)
        first_a = _result(parallel_task, 'call_parallel_a_first',
                          _valid_args(fx, budget), round_num=0)
        first_b = _result(
            parallel_task, 'call_parallel_b_first',
            _valid_args(fx, budget,
                        checkpoint_id=parallel_fx['checkpoint_id']),
            round_num=1)
        assert first_a['status'] == 'ACCEPTED' and first_b['status'] == 'ACCEPTED'
        assert first_a['complete'] is False and first_b['complete'] is False
        second_a = _result(parallel_task, 'call_parallel_a_second',
                           _valid_args(fx, budget, first_a['next_cursor']),
                           round_num=2)
        assert second_a['status'] == 'ACCEPTED'
        assert second_a['messages'] == [archive[1]]

        # Restarting from page one expires an old continuation normally; it
        # does not turn a healthy task DEGRADED.
        expiry_task = _active_task(fx, task_id='task_expiry')
        expiry_store = _ReadStore(
            _raw_with_marker(fx, expiry_task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, expiry_store)
        old_cursor = _result(expiry_task, 'call_expiry_first',
                             _valid_args(fx, budget))['next_cursor']
        restart = _result(expiry_task, 'call_expiry_restart',
                          _valid_args(fx, budget), round_num=1)
        assert restart['status'] == 'ACCEPTED' and restart['messages'] == [archive[0]]
        expired = _result(expiry_task, 'call_expiry_old_cursor',
                          _valid_args(fx, budget, old_cursor), round_num=2)
        assert expired['status'] == 'REJECTED'
        assert expired['code'] == 'CURSOR_EXPIRED'
        assert expiry_task['_agenticContextState'] == 'ACTIVE'

        def fresh_cursor(task_id: str):
            fresh_task = _active_task(fx, task_id=task_id)
            fresh_store = _ReadStore(
                _raw_with_marker(fx, fresh_task, archive),
                {(fx['archive_id'], fx['conv_id']): archive})
            _patch_read_seams(monkeypatch, fresh_store)
            page = _result(fresh_task, f'{task_id}_first', _valid_args(fx, budget))
            return fresh_task, fresh_store, page['next_cursor']

        # A consumed cursor can be replayed only by its original tool_call_id.
        duplicate_task, _duplicate_store, duplicate_cursor = fresh_cursor('task_duplicate')
        consumed_args = _valid_args(fx, budget, duplicate_cursor)
        consumed = _result(duplicate_task, 'call_duplicate_consume',
                           consumed_args, round_num=1)
        assert consumed['status'] == 'ACCEPTED'
        assert _result(duplicate_task, 'call_duplicate_consume',
                       consumed_args, round_num=1) == consumed
        duplicate = _result(duplicate_task, 'call_duplicate_new', consumed_args)
        assert duplicate['code'] == 'CURSOR_MISMATCH'
        assert duplicate_task['_agenticContextState'] == 'DEGRADED'

        tampered_task, _tampered_store, _unused = fresh_cursor('task_tampered')
        tampered = _result(tampered_task, 'call_tampered',
                           _valid_args(fx, budget, 'cursor-tampered'))
        assert tampered['code'] == 'CURSOR_MISMATCH'
        assert tampered_task['_agenticContextState'] == 'DEGRADED'

        source_task, _source_store, cross_cursor = fresh_cursor('task_cursor_source')
        cross_task = _active_task(fx, task_id='task_cursor_other_task')
        cross_store = _ReadStore(
            _raw_with_marker(fx, cross_task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, cross_store)
        crossed = _result(cross_task, 'call_cross_task',
                          _valid_args(fx, budget, cross_cursor))
        assert crossed['code'] == 'CURSOR_MISMATCH'
        assert cross_task['_agenticContextState'] == 'DEGRADED'
        assert source_task['_agenticContextState'] == 'ACTIVE'

        checkpoint_task, _checkpoint_store, checkpoint_cursor = fresh_cursor(
            'task_checkpoint_mismatch')
        checkpoint_mismatch = _result(
            checkpoint_task, 'call_checkpoint_mismatch',
            _valid_args(fx, budget, checkpoint_cursor, checkpoint_id='cp1_other'))
        assert checkpoint_mismatch['code'] == 'CURSOR_MISMATCH'
        assert checkpoint_task['_agenticContextState'] == 'DEGRADED'

        offset_task, _offset_store, offset_cursor = fresh_cursor('task_offset_mismatch')
        offset_task['_agenticContextRehydrateCursors'][offset_cursor]['offset'] = len(archive) + 1
        offset_mismatch = _result(offset_task, 'call_offset_mismatch',
                                  _valid_args(fx, budget, offset_cursor))
        assert offset_mismatch['code'] == 'CURSOR_MISMATCH'
        assert offset_task['_agenticContextState'] == 'DEGRADED'

    assert all(value == 0 for value in calls.values()), calls


@pytest.mark.unit
def test_rehydrate_budget_is_priced_on_the_returned_wire(monkeypatch):
    """TEST-001-05: nested raw content can never bypass ``max_tokens``.

    Raw archive items carry tool calls/results in nested fields
    (``assistant.toolRounds`` and any provider-specific payloads) that the
    top-level message-text estimator never sees. The page budget must be
    priced on the serialized ACCEPTED payload itself, so every ACCEPTED
    page re-enters the next request within ``max_tokens`` — however the
    raw item is shaped.
    """
    fx = _load(REHYDRATE_FIXTURE)
    calls, guards = _network_guard()
    with guards[0], guards[1], guards[2]:
        for case in fx['wire_budget_cases']:
            archive = copy.deepcopy(case['archive_messages'])
            max_tokens = case['max_tokens']

            if case['kind'] == 'mixed_pages':
                # A small first page fits; the oversized second item must be
                # rejected on its own page rather than smuggled past the
                # budget inside an ACCEPTED page.
                task = _active_task(fx, task_id=f"task_wire_{case['name']}")
                store = _ReadStore(
                    _raw_with_marker(fx, task, archive),
                    {(fx['archive_id'], fx['conv_id']): archive})
                _patch_read_seams(monkeypatch, store)
                first = _result(task, f"call_wire_{case['name']}_first",
                                _valid_args(fx, max_tokens))
                assert first['status'] == 'ACCEPTED', case['name']
                assert first['messages'] == [archive[0]], case['name']
                assert first['complete'] is False
                assert first['returned_tokens'] <= max_tokens
                assert _wire_tokens(first) <= max_tokens
                second = _result(
                    task, f"call_wire_{case['name']}_second",
                    _valid_args(fx, max_tokens, first['next_cursor']))
                assert second['status'] == 'REJECTED', case['name']
                assert second['code'] == 'FIRST_ITEM_EXCEEDS_BUDGET', case['name']
                assert task['_agenticContextState'] == 'ACTIVE', case['name']
                continue

            # A single item whose RETURNED WIRE exceeds the budget is a
            # normal FIRST_ITEM_EXCEEDS_BUDGET rejection: the task stays
            # ACTIVE and no continuation cursor is created or consumed.
            task = _active_task(fx, task_id=f"task_wire_{case['name']}")
            store = _ReadStore(
                _raw_with_marker(fx, task, archive),
                {(fx['archive_id'], fx['conv_id']): archive})
            _patch_read_seams(monkeypatch, store)
            rejected = _result(task, f"call_wire_{case['name']}",
                               _valid_args(fx, max_tokens))
            assert rejected['status'] == 'REJECTED', case['name']
            assert rejected['code'] == 'FIRST_ITEM_EXCEEDS_BUDGET', case['name']
            assert task['_agenticContextState'] == 'ACTIVE', case['name']
            assert not task.get('_agenticContextRehydrateCursors'), case['name']

            # The same item with a budget covering its real wire is ACCEPTED
            # and the accepted page actually fits the budget it declares.
            probe_budget = _wire_tokens({
                'status': 'ACCEPTED',
                'checkpoint_id': fx['checkpoint_id'],
                'messages': [archive[0]],
                'returned_tokens': 8000,
                'complete': False,
                'next_cursor': '0' * 32,
            })
            ok_task = _active_task(fx, task_id=f"task_wire_{case['name']}_ok")
            ok_store = _ReadStore(
                _raw_with_marker(fx, ok_task, archive),
                {(fx['archive_id'], fx['conv_id']): archive})
            _patch_read_seams(monkeypatch, ok_store)
            accepted = _result(ok_task, f"call_wire_{case['name']}_ok",
                               _valid_args(fx, probe_budget))
            assert accepted['status'] == 'ACCEPTED', case['name']
            assert accepted['messages'] == [archive[0]], case['name']
            assert accepted['complete'] is True
            assert accepted['returned_tokens'] <= probe_budget
            assert _wire_tokens(accepted) <= probe_budget

    assert all(value == 0 for value in calls.values()), calls


@pytest.mark.unit
def test_rehydrate_page_is_never_replaced_by_l0_aggregate_budget(monkeypatch):
    """FINDING-CP001C-01: the L0 round-aggregate budget must not swap a
    rehydrate page for a disk preview.

    A rehydrate page IS the receipt/cursor contract — replacing its JSON
    with a '[Persisted to: ...' preview silently destroys the messages and
    next_cursor the model must receive. The page is already wire-bounded
    by the handler and capped at one ACCEPTED page per round, so
    ``context_rehydrate`` is exempt from the L0 aggregate budget while
    ordinary tools in the same round remain fully subject to it.
    """
    from lib.tasks_pkg.agent_context.checkpoint import (
        _rehydrate_page_wire_tokens, rehydrate_tool_result)
    from lib.tasks_pkg.compaction._budget import (
        enforce_round_aggregate_budget)
    from lib.tasks_pkg.compaction._constants import (
        MAX_ROUND_TOOL_RESULTS_CHARS)

    fx = _load(REHYDRATE_FIXTURE)
    archive = [_large_prose_archive_item(240),
               _large_prose_archive_item(20)]
    # The probe setup itself: the first item alone fits the 8,000-token
    # cap, the two together do not — so page one ACCEPTS with a live
    # next_cursor.
    big_only = _rehydrate_page_wire_tokens([archive[0]], fx['checkpoint_id'])
    both = _rehydrate_page_wire_tokens(archive, fx['checkpoint_id'])
    assert big_only <= 8000 < both

    calls, guards = _network_guard()
    persisted: list[tuple[str, str, int]] = []

    def _fake_persist(content, tool_name, tool_use_id, conv_id):
        persisted.append((tool_name, tool_use_id, len(content)))
        return (f'[Persisted to: /fake/{tool_use_id}] preview of '
                f'{tool_name} ({len(content)} chars)')

    monkeypatch.setattr(
        'lib.tasks_pkg.compaction._budget._persist_to_disk', _fake_persist)

    with guards[0], guards[1], guards[2]:
        # A real production page: receipt verification, wire-priced paging
        # and cursor issuance all run through the real handler.
        task = _active_task(fx, task_id='task_l0_aggregate')
        store = _ReadStore(
            _raw_with_marker(fx, task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, store)
        page_wire = rehydrate_tool_result(
            task=task, tool_call_id='call_l0_page',
            fn_args=_valid_args(fx, 8000), round_num=3)
        page = json.loads(page_wire)
        assert page['status'] == 'ACCEPTED'
        assert page['complete'] is False
        assert page['returned_tokens'] <= 8000

        # A same-round aggregate overflow where the page is the LARGEST
        # single result: persisting only the page would bring the round
        # back under budget, so an unprotected page is replaced first.
        page_chars = len(page_wire)
        n_others = 13
        other_chars = page_chars - 500
        assert other_chars > 0
        assert n_others * other_chars <= MAX_ROUND_TOOL_RESULTS_CHARS
        assert (page_chars + n_others * other_chars
                > MAX_ROUND_TOOL_RESULTS_CHARS)
        tool_results = {
            'call_l0_page': (page_wire, 'context_rehydrate', 'call_l0_page'),
        }
        for i in range(n_others):
            tool_results[f'call_grep_{i}'] = (
                f'g{i:02d} ' + 'x' * (other_chars - 4),
                'grep_search', f'call_grep_{i}')

        updated = enforce_round_aggregate_budget(
            tool_results, conv_id=fx['conv_id'])

        # The rehydrate page survives byte-identical and still parses into
        # the paging contract — JSON, messages and next_cursor intact.
        page_content, page_tool, _ = updated['call_l0_page']
        assert page_tool == 'context_rehydrate'
        assert page_content == page_wire
        parsed = json.loads(page_content)
        assert parsed['messages'] == [archive[0]]
        assert parsed['next_cursor'] == page['next_cursor']

        # Ordinary tools are still bounded by the aggregate budget: the
        # overflow is absorbed by persisting one of them instead.
        assert persisted == [('grep_search', 'call_grep_0', other_chars)]
        assert updated['call_grep_0'][0].startswith('[Persisted to:')

    assert all(value == 0 for value in calls.values()), calls


@pytest.mark.unit
def test_rehydrate_accepts_at_most_one_page_per_round(monkeypatch):
    """FINDING-CP001C-01: at most one ACCEPTED rehydrate page per round.

    The L0 aggregate exemption stays bounded only because a round produces
    at most one ACCEPTED page. A second page in the same round — by
    continuation cursor or by restart — is REJECTED(ROUND_PAGE_LIMIT): a
    normal, non-terminal outcome that consumes, expires and issues no
    cursor, so the continuation still succeeds in the next round. A budget
    rejection never spends the round's slot, and same-call replay stays
    idempotent.
    """
    fx = _load(REHYDRATE_FIXTURE)
    archive = copy.deepcopy(fx['archive_messages'])
    budget = _page_budget(archive, fx['checkpoint_id'])
    calls, guards = _network_guard()
    with guards[0], guards[1], guards[2]:
        task = _active_task(fx, task_id='task_round_page_limit')
        store = _ReadStore(
            _raw_with_marker(fx, task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, store)

        first_args = _valid_args(fx, budget)
        first = _result(task, 'call_round_first', first_args, round_num=4)
        assert first['status'] == 'ACCEPTED' and first['complete'] is False

        # Same-call replay is served from the ledger and stays idempotent.
        assert _result(task, 'call_round_first', first_args,
                       round_num=4) == first

        # A continuation in the SAME round cannot produce a second page.
        second_args = _valid_args(fx, budget, first['next_cursor'])
        second = _result(task, 'call_round_second', second_args, round_num=4)
        assert second['status'] == 'REJECTED'
        assert second['code'] == 'ROUND_PAGE_LIMIT'
        assert task['_agenticContextState'] == 'ACTIVE'
        assert _result(task, 'call_round_second', second_args,
                       round_num=4) == second

        # A restart in the same round is likewise capped and must not
        # expire the live continuation either.
        restart = _result(task, 'call_round_restart',
                          _valid_args(fx, budget), round_num=4)
        assert restart['status'] == 'REJECTED'
        assert restart['code'] == 'ROUND_PAGE_LIMIT'
        assert task['_agenticContextState'] == 'ACTIVE'

        # The cursor was neither consumed nor expired: the next round
        # continues the same page stream normally.
        nxt = _result(task, 'call_round_next', second_args, round_num=5)
        assert nxt['status'] == 'ACCEPTED'
        assert nxt['messages'] == [archive[1]]
        assert nxt['complete'] is False

        # A same-round budget rejection does not spend the round's slot.
        too_small = _result(task, 'call_round_too_small',
                            _valid_args(fx, budget - 1), round_num=6)
        assert too_small['status'] == 'REJECTED'
        assert too_small['code'] == 'FIRST_ITEM_EXCEEDS_BUDGET'
        third = _result(task, 'call_round_third',
                        _valid_args(fx, budget, nxt['next_cursor']),
                        round_num=6)
        assert third['status'] == 'ACCEPTED'
        assert third['messages'] == [archive[2]]
        assert third['complete'] is True

    assert all(value == 0 for value in calls.values()), calls


@pytest.mark.unit
def test_rehydrate_real_dispatch_uses_outer_llm_round_page_limit(monkeypatch):
    """FINDING-CP001C-02: dispatch caps pages by outer LLM round.

    The parser assigns each tool call its own display ``roundNum`` while all
    calls in one assistant turn share ``llmRound``. The registered handler
    must pass that shared outer round to rehydrate's one-page ledger.
    """
    import threading

    from lib.tasks_pkg.agent_context.tool_defs import context_tool_schemas
    from lib.tasks_pkg.tool_dispatch import (
        execute_tool_pipeline,
        parse_tool_calls,
    )

    fx = _load(REHYDRATE_FIXTURE)
    archive = copy.deepcopy(fx['archive_messages'])
    budget = _page_budget(archive, fx['checkpoint_id'])
    task = _active_task(fx, task_id='task_real_dispatch_round_limit')
    task.update({
        'model': 'test-model',
        'events': [],
        'events_lock': threading.Lock(),
        'toolRounds': [],
        '_tool_schema': context_tool_schemas(),
    })
    store = _ReadStore(
        _raw_with_marker(fx, task, archive),
        {(fx['archive_id'], fx['conv_id']): archive})
    _patch_read_seams(monkeypatch, store)

    # Keep the real event path in memory without durable DB or push effects.
    monkeypatch.setattr(
        'lib.tasks_pkg.event_log.append_persistent_event',
        lambda *args, **kwargs: None)
    monkeypatch.setattr(
        'lib.push.push_event', lambda *args, **kwargs: None)

    args = _valid_args(fx, budget)
    assistant_msg = {
        'role': 'assistant',
        'content': '',
        'tool_calls': [
            {
                'id': 'call_dispatch_first',
                'type': 'function',
                'function': {
                    'name': 'context_rehydrate',
                    'arguments': json.dumps(args),
                },
            },
            {
                'id': 'call_dispatch_second',
                'type': 'function',
                'function': {
                    'name': 'context_rehydrate',
                    'arguments': json.dumps(args),
                },
            },
        ],
    }

    calls, guards = _network_guard()
    with guards[0], guards[1], guards[2]:
        parsed, tool_round_num = parse_tool_calls(
            assistant_msg, task, round_num=7, tool_round_num=0,
            project_enabled=False)
        assert tool_round_num == 2
        assert [item[4] for item in parsed] == [1, 2]
        assert [item[5]['llmRound'] for item in parsed] == [7, 7]

        messages = []
        timed_out = execute_tool_pipeline(
            task=task, parsed_tcs=parsed, cfg=task['config'],
            project_path=None, project_enabled=False,
            tool_list=task['_tool_schema'], messages=messages,
            all_search_results_text=[], round_num=7, model='test-model')

    assert timed_out is False
    results = [json.loads(message['content']) for message in messages]
    assert [message['tool_call_id'] for message in messages] == [
        'call_dispatch_first', 'call_dispatch_second']
    assert [result['status'] for result in results].count('ACCEPTED') == 1
    rejected = [result for result in results if result['status'] == 'REJECTED']
    assert len(rejected) == 1
    assert rejected[0]['code'] == 'ROUND_PAGE_LIMIT'
    assert task['_agenticContextState'] == 'ACTIVE'
    assert task['_agenticContextRehydrateRoundPages'] == {
        7: next(result_id for result_id, result in zip(
            ['call_dispatch_first', 'call_dispatch_second'], results)
                if result['status'] == 'ACCEPTED')
    }
    assert len(task['_agenticContextRehydrateCursors']) == 1
    assert not task.get('_agenticContextExpiredRehydrateCursors')
    assert all(value == 0 for value in calls.values()), calls


class _ArchiveQueryDb:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, sql, params):
        self.calls.append((sql, params))
        return self

    def fetchone(self):
        return None


@pytest.mark.unit
def test_degraded_task_still_runs_real_l2_and_l3(monkeypatch):
    """TEST-001-06: after terminal DEGRADED the REAL L2/L3 paths still run.

    L2 is exercised through the production ``run_compaction_pipeline``
    entry (real L1, real force-compact gate and tool-pair injection; only
    the summary-LLM boundary ``execute_compact_tool`` is faked). L3 is
    exercised through the production ``_llm_call_with_fallback`` chain: a
    real ``PromptTooLongError`` drives the real ``reactive_compact`` and
    the compacted retry. Only the summary-LLM / persistence / learned-limit
    boundaries are faked; external network stays at 0. Throughout, the
    Context tools stay removed, the DEGRADED state is never rewritten and
    caller tools keep object identity, order and content.
    """
    from lib.llm import PromptTooLongError
    from lib.tasks_pkg.agent_context.activation import (
        maybe_activate_context_tools)
    from lib.tasks_pkg.agent_context.tool_defs import context_tool_schemas
    from lib.tasks_pkg.manager import _state as mstate

    fx = _load(DEGRADED_FIXTURE)
    assert fx['l2_l3_real_paths'] == [
        'run_compaction_pipeline', 'prompt_too_long_reactive_compact_chain']
    rehydrate_fx = _load(REHYDRATE_FIXTURE)
    caller_tools = _caller_tools()
    caller_snapshot = copy.deepcopy(caller_tools)
    active_tools = caller_tools + context_tool_schemas()
    calls, guards = _network_guard()

    def _assert_still_degraded_with_caller_tools(task: dict) -> None:
        assert task['_agenticContextState'] == 'DEGRADED'
        assert task['_agenticContextDegradedReason'] == 'SINGLE_WRITER_LOST'
        schema = task['_tool_schema']
        assert schema == caller_tools == caller_snapshot
        assert [tool['function']['name'] for tool in schema] == [
            'read_files', 'bash']
        assert schema[0] is caller_tools[0]
        assert schema[1] is caller_tools[1]

    with guards[0], guards[1], guards[2]:
        # Enter terminal DEGRADED through a real single-writer loss; the
        # Context tools are stripped by the production short-circuit. The
        # events/events_lock pair mirrors the live-task shape the manager's
        # legacy event fallback expects.
        import threading
        task, _msgs = _candidate_task(
            rehydrate_fx, 'task_l2l3_degraded', active_tools)
        task['config'] = {'agenticContextMode': 'on', 'model': 'gpt-4o-mini'}
        task['events'] = []
        task['events_lock'] = threading.Lock()
        sibling_id = f"{task['id']}_sibling"
        _register_task(task)
        try:
            with mstate.tasks_lock:
                mstate.tasks[sibling_id] = {
                    'id': sibling_id, 'convId': task['convId'],
                    'status': 'running', 'aborted': False,
                }
            maybe_activate_context_tools(
                task=task, cfg=task['config'], tool_list=active_tools,
                has_real_tools=True, max_tool_rounds=50, model='gpt-4o-mini',
                messages=task['messages'])
            with mstate.tasks_lock:
                mstate.tasks.pop(sibling_id, None)
            _assert_still_degraded_with_caller_tools(task)

            # Only the summary-LLM boundary is faked; the fake applies a
            # real structural compaction so the production tool-pair
            # injection and post-compact flow execute for real.
            compact_calls: list[dict] = []

            def _fake_execute_compact(messages, task=None, **kwargs):
                compact_calls.append(kwargs)
                if len(messages) > 2:
                    del messages[:-2]
                meta = kwargs.get('_result_meta')
                if isinstance(meta, dict):
                    meta['compacted'] = True
                return 'Compacted earlier context (fake summary LLM).'

            monkeypatch.setattr(
                'lib.tasks_pkg.compaction._layer2._compact.execute_compact_tool',
                _fake_execute_compact)
            # A tiny learned context window makes the real force-compact
            # gate fire on small fake messages.
            monkeypatch.setattr(
                'lib.context_limits.lookup_learned_context_limit',
                lambda provider_id, model: 1000)
            # tiktoken would fetch its BPE encoding over the network on
            # first use in a fresh environment; disable the encoder lookup
            # so every counter path falls through to the real local
            # heuristic instead of reaching an external transport.
            monkeypatch.setattr(
                'lib.token_counter.tiktoken_counter._get_encoder',
                lambda name: None)
            notified: list[str] = []
            monkeypatch.setattr(
                'lib.tasks_pkg.cache_tracking.notify_compaction',
                lambda conv_id: notified.append(conv_id))

            # ── L2: the real proactive pipeline runs on the DEGRADED task.
            from lib.tasks_pkg.compaction._pipeline import (
                run_compaction_pipeline)

            l2_messages = [
                {'role': 'user', 'content': 'Historical request ' + 'h' * 4000},
                {'role': 'assistant',
                 'content': 'Historical answer ' + 'a' * 4000},
                {'role': 'user', 'content': 'Recent request.'},
                {'role': 'assistant', 'content': 'Recent answer.'},
            ]
            run_compaction_pipeline(l2_messages, 1, task=task)
            assert len(compact_calls) == 1
            assert compact_calls[0].get('_compaction_trigger') == 'force'
            # The real force-compact injected its context_compact tool pair.
            assert l2_messages[-2]['role'] == 'assistant'
            assert l2_messages[-1]['role'] == 'tool'
            assert l2_messages[-1]['name'] == 'context_compact'
            assert notified == [task['convId']]
            _assert_still_degraded_with_caller_tools(task)

            # ── L3: the real PromptTooLongError → reactive_compact chain.
            from lib.tasks_pkg.llm_fallback import (
                cleanup_reactive_compact_state)
            from lib.tasks_pkg.llm_fallback._call import (
                _llm_call_with_fallback)
            from lib.tasks_pkg.llm_fallback._state import (
                _reactive_compact_attempts)

            archived: list[dict] = []
            monkeypatch.setattr(
                'lib.tasks_pkg.compaction._reactive._archive_transcript',
                lambda *args, **kwargs: archived.append(kwargs) or 1)
            learned: list[dict] = []
            monkeypatch.setattr(
                'lib.context_limits.learn_shrink_from_error',
                lambda *args, **kwargs: learned.append(kwargs) or None)
            stream_calls: list[str] = []

            def _fake_stream(*args, **kwargs):
                stream_calls.append(kwargs.get('tag') or '')
                if len(stream_calls) == 1:
                    raise PromptTooLongError(
                        'prompt is too long: 200000 tokens > 128000 maximum')
                return ({'role': 'assistant', 'content': 'recovered'},
                        'stop', None)

            monkeypatch.setattr(
                'lib.tasks_pkg.llm_fallback.stream_llm_response', _fake_stream)

            l3_messages = [
                {'role': 'user', 'content': 'A question.'},
                {'role': 'assistant', 'content': 'An answer.'},
            ]
            try:
                outcome = _llm_call_with_fallback(
                    task, {'temperature': 1.0}, 'gpt-4o-mini', 0, 128000,
                    False, None, 50, l3_messages, 'medium', False, {}, [])
            finally:
                attempts = dict(_reactive_compact_attempts)
                cleanup_reactive_compact_state(task['id'])
            assert stream_calls == ['R1', 'R1-REACTIVE']
            assert outcome['finish_reason'] == 'stop'
            assert outcome['assistant_msg']['content'] == 'recovered'
            # The chain ran the REAL reactive_compact: it archived the raw
            # context, then forced a compaction before the retry.
            assert attempts.get(task['id']) == 1
            assert [call.get('trigger') for call in archived] == ['reactive']
            assert len(compact_calls) == 2
            assert compact_calls[1].get('_compaction_trigger') == 'reactive'
            assert l3_messages[-1]['name'] == 'context_compact'
            _assert_still_degraded_with_caller_tools(task)
        finally:
            _cleanup_task(task, sibling_id)

    assert all(value == fx['expected_external_network_calls']
               for value in calls.values()), calls


@pytest.mark.unit
def test_load_transcript_archive_requires_conversation_key(monkeypatch):
    """The read seam must never retrieve a transcript by archive id alone."""
    from lib.tasks_pkg.agent_context import store

    fx = _load(REHYDRATE_FIXTURE)
    db = _ArchiveQueryDb()
    monkeypatch.setattr('lib.database.get_thread_db', lambda domain: db)

    assert store.load_transcript_archive(fx['archive_id'], 'conv_other') is None
    assert db.calls == [
        ('SELECT messages_json FROM transcript_archive WHERE id=? AND conv_id=?',
         (fx['archive_id'], 'conv_other')),
    ]


def _register_task(task: dict) -> None:
    from lib.tasks_pkg.manager import _state as mstate

    with mstate.tasks_lock:
        mstate.tasks[task['id']] = task
    mstate._record_latest_task(task['convId'], task['id'])


def _cleanup_task(task: dict, *other_ids: str) -> None:
    from lib.tasks_pkg.manager import _state as mstate

    with mstate.tasks_lock:
        mstate.tasks.pop(task['id'], None)
        for task_id in other_ids:
            mstate.tasks.pop(task_id, None)
    with mstate._conv_latest_task_lock:
        mstate._conv_latest_task.pop(task['convId'], None)


def _candidate_task(fx: dict, task_id: str, tools: list) -> tuple[dict, list]:
    messages = [
        {'role': 'user', 'content': 'Completed historical request.'},
        {'role': 'assistant', 'content': 'X' * 1200},
        {'role': 'user', 'content': 'Current live request.'},
        {'role': 'assistant', 'content': 'Current live response.'},
    ]
    task = _active_task(fx, task_id=task_id)
    task.update({
        'messages': messages,
        '_compact_messages': messages,
        '_tool_schema': tools,
        '_agenticContextL2Sentinel': 'L2_SENTINEL',
        '_agenticContextL3Sentinel': 'L3_SENTINEL',
    })
    return task, messages


def _candidate_raw() -> list:
    return [
        {'role': 'user', 'content': 'Completed historical request.'},
        {'role': 'assistant', 'content': 'X' * 1200},
        {'role': 'user', 'content': 'Current live request.'},
        {'role': 'assistant', 'content': 'Current live response.'},
    ]


def _checkpoint_args() -> dict:
    return {
        'reason': 'phase_complete',
        'checkpoint': {
            'goal': 'Keep the completed historical work recoverable.',
            'stable_facts': ['fact'],
            'decisions': ['decision'],
            'completed': ['completed'],
            'open_items': ['next'],
            'next_action': 'Continue the current work.',
        },
    }


def _prepare_candidate(monkeypatch, fx: dict, name: str, tools: list,
                       *, cas_results=None, store_error: bool = False):
    from lib.tasks_pkg.agent_context import checkpoint as cp

    task, messages = _candidate_task(fx, f'task_{name}', tools)
    store = _ApplyStore(_candidate_raw(), cas_results=cas_results,
                        error=store_error)
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.load_raw_conversation', store.load_raw)
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.cas_rewrite_conversation', store.cas)
    _register_task(task)
    if not store_error:
        accepted = json.loads(cp.checkpoint_tool_result(
            task=task, tool_call_id=f'call_{name}', fn_args=_checkpoint_args(),
            round_num=0))
        assert accepted['status'] == 'ACCEPTED'
    return task, messages, store


def _assert_terminal_isolation(task: dict, active_tools: list,
                               caller_tools: list, reason: str) -> None:
    assert task['_agenticContextState'] == 'DEGRADED'
    assert task['_agenticContextDegradedReason'] == reason
    assert task['_agenticContextL2Sentinel'] == 'L2_SENTINEL'
    assert task['_agenticContextL3Sentinel'] == 'L3_SENTINEL'
    _assert_context_tools_removed(task, active_tools, caller_tools)


@pytest.mark.unit
def test_degraded_trigger_matrix_preserves_l2_l3(monkeypatch):
    """TEST-001-06: all PRD section 11 trigger classes are terminal, while
    normal rejections stay non-terminal and L2/L3-owned state is untouched.
    """
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.agent_context.activation import maybe_activate_context_tools
    from lib.tasks_pkg.agent_context.tool_defs import context_tool_schemas
    from lib.tasks_pkg.manager import _state as mstate

    fx = _load(DEGRADED_FIXTURE)
    rehydrate_fx = _load(REHYDRATE_FIXTURE)
    caller_tools = _caller_tools()
    active_tools = caller_tools + context_tool_schemas()
    calls, guards = _network_guard()
    seen: list[str] = []
    with guards[0], guards[1], guards[2]:
        # 1. ACTIVE must re-prove the single-writer conditions at each safe
        # assembly boundary, then strip only Context tools on terminal loss.
        task, _messages = _candidate_task(rehydrate_fx, 'task_single_writer', active_tools)
        sibling_id = f"{task['id']}_sibling"
        _register_task(task)
        try:
            with mstate.tasks_lock:
                mstate.tasks[sibling_id] = {
                    'id': sibling_id, 'convId': task['convId'],
                    'status': 'running', 'aborted': False,
                }
            returned, _real, _cap = maybe_activate_context_tools(
                task=task, cfg=task['config'], tool_list=active_tools,
                has_real_tools=True, max_tool_rounds=50, model='gpt-4o-mini',
                messages=task['messages'])
            assert returned is task['_tool_schema']
            _assert_terminal_isolation(task, active_tools, caller_tools,
                                       'SINGLE_WRITER_LOST')
            seen.append('single_writer_lost')
        finally:
            _cleanup_task(task, sibling_id)

        # 2-5. Existing apply path failures remain terminal and now remove the
        # Context schemas without disturbing caller objects or L2/L3 state.
        cases = [
            ('archive_failure', 'ARCHIVE_FAILED'),
            ('snapshot_or_cache_boundary_invalid', 'SCOPE_MISMATCH'),
            ('cas_exhausted', 'CAS_EXHAUSTED'),
            ('candidate_crosses_tool_pair', 'SINGLE_WRITER_LOST'),
        ]
        for name, expected_reason in cases:
            with monkeypatch.context() as case_patch:
                cas_results = [0, 0] if name == 'cas_exhausted' else None
                task, messages, store = _prepare_candidate(
                    case_patch, rehydrate_fx, name, active_tools,
                    cas_results=cas_results)
                try:
                    if name == 'archive_failure':
                        case_patch.setattr(
                            'lib.tasks_pkg.compaction._archive._archive_transcript',
                            lambda *args, **kwargs: None)
                    else:
                        case_patch.setattr(
                            'lib.tasks_pkg.compaction._archive._archive_transcript',
                            lambda *args, **kwargs: 999)
                    if name == 'snapshot_or_cache_boundary_invalid':
                        messages[0]['content'] = 'tampered boundary'
                    elif name == 'candidate_crosses_tool_pair':
                        messages.append({
                            'role': 'assistant', 'content': None,
                            'tool_calls': [{
                                'id': 'unclosed_cp1c', 'type': 'function',
                                'function': {'name': 'read_files', 'arguments': '{}'},
                            }],
                        })
                    assert cp.maybe_apply_context_checkpoint(
                        task=task, cfg=task['config'], messages=messages,
                        round_num=1) is False
                    _assert_terminal_isolation(task, active_tools, caller_tools,
                                               expected_reason)
                    seen.append(name)
                finally:
                    _cleanup_task(task)

        # 6. A verified marker whose archive hash does not match is terminal.
        with monkeypatch.context() as case_patch:
            task = _active_task(rehydrate_fx, task_id='task_rehydrate_invariant')
            task.update({
                '_tool_schema': active_tools,
                '_agenticContextL2Sentinel': 'L2_SENTINEL',
                '_agenticContextL3Sentinel': 'L3_SENTINEL',
            })
            archive = copy.deepcopy(rehydrate_fx['archive_messages'])
            store = _ReadStore(
                _raw_with_marker(rehydrate_fx, task, archive),
                {(rehydrate_fx['archive_id'], rehydrate_fx['conv_id']): archive[:-1]})
            _patch_read_seams(case_patch, store)
            bad = _result(task, 'call_rehydrate_invariant',
                          _valid_args(rehydrate_fx, _page_budget(
                              archive, rehydrate_fx['checkpoint_id'])))
            assert bad['code'] == 'REHYDRATE_INVARIANT'
            _assert_terminal_isolation(task, active_tools, caller_tools,
                                       'REHYDRATE_INVARIANT')
            seen.append('rehydrate_invariant')

        # 7. An ACTIVE reassembly exception is not allowed to retreat to
        # INACTIVE; it must enter terminal DEGRADED(APPLY_ERROR).
        with monkeypatch.context() as case_patch:
            task = _active_task(rehydrate_fx, task_id='task_assembly_error')
            task.update({
                '_tool_schema': caller_tools,
                '_agenticContextL2Sentinel': 'L2_SENTINEL',
                '_agenticContextL3Sentinel': 'L3_SENTINEL',
            })
            _register_task(task)
            try:
                def _raise_reassembly_error(*args, **kwargs):
                    raise RuntimeError('injected reassembly failure')

                case_patch.setattr(
                    'lib.token_counter.usage_cache.invalidate',
                    _raise_reassembly_error)
                rebuilt, _real, _cap = maybe_activate_context_tools(
                    task=task, cfg=task['config'], tool_list=caller_tools,
                    has_real_tools=True, max_tool_rounds=50,
                    model='gpt-4o-mini', messages=[])
                assert rebuilt is task['_tool_schema']
                _assert_terminal_isolation(task, caller_tools, caller_tools,
                                           'APPLY_ERROR')
                seen.append('context_assembly_exception')
            finally:
                _cleanup_task(task)

        assert seen == [case['name'] for case in fx['degraded_triggers']]

        # These normal conditions are explicitly not terminal.  The Langfuse
        # sentinel is intentionally inert in CP-001C; its future adapter must
        # not influence Agent Context state.
        below = _active_task(rehydrate_fx, task_id='task_below_threshold')
        below['config'] = {'agenticContextMode': 'auto'}
        below['_agenticContextState'] = 'INACTIVE'
        below['_agenticContextL2Sentinel'] = 'L2_SENTINEL'
        below['_agenticContextL3Sentinel'] = 'L3_SENTINEL'
        _register_task(below)
        try:
            maybe_activate_context_tools(
                task=below, cfg=below['config'], tool_list=caller_tools,
                has_real_tools=True, max_tool_rounds=50, model='gpt-4o-mini',
                messages=[])
            assert below['_agenticContextState'] == 'INACTIVE'
            assert below['_agenticContextL2Sentinel'] == 'L2_SENTINEL'
            assert below['_agenticContextL3Sentinel'] == 'L3_SENTINEL'
        finally:
            _cleanup_task(below)

        pre_active = _active_task(rehydrate_fx, task_id='task_pre_activation_concurrency')
        pre_sibling = f"{pre_active['id']}_sibling"
        _register_task(pre_active)
        try:
            with mstate.tasks_lock:
                mstate.tasks[pre_sibling] = {
                    'id': pre_sibling, 'convId': pre_active['convId'],
                    'status': 'running', 'aborted': False,
                }
            pre_active['_agenticContextState'] = 'INACTIVE'
            maybe_activate_context_tools(
                task=pre_active, cfg=pre_active['config'], tool_list=caller_tools,
                has_real_tools=True, max_tool_rounds=50, model='gpt-4o-mini',
                messages=[])
            assert pre_active['_agenticContextState'] == 'INACTIVE'
        finally:
            _cleanup_task(pre_active, pre_sibling)

        schema_task = _active_task(rehydrate_fx, task_id='task_schema_reject')
        schema_store = _ReadStore([], {})
        _patch_read_seams(monkeypatch, schema_store)
        schema = _result(schema_task, 'call_schema_reject', {
            'checkpoint_id': rehydrate_fx['checkpoint_id'], 'max_tokens': False,
            'reason': rehydrate_fx['reason'],
        })
        assert schema['code'] == 'SCHEMA_VIOLATION'
        assert schema_task['_agenticContextState'] == 'ACTIVE'

        defer_task = _active_task(rehydrate_fx, task_id='task_normal_defer')
        defer_task.update({'messages': [], '_compact_messages': []})
        defer_store = _ApplyStore([])
        monkeypatch.setattr(
            'lib.tasks_pkg.agent_context.store.load_raw_conversation', defer_store.load_raw)
        deferred = json.loads(cp.checkpoint_tool_result(
            task=defer_task, tool_call_id='call_normal_defer',
            fn_args=_checkpoint_args(), round_num=0))
        assert deferred['status'] == 'DEFERRED'
        assert defer_task['_agenticContextState'] == 'ACTIVE'

        langfuse_task = _active_task(rehydrate_fx, task_id='task_langfuse_fault')
        langfuse_task['_langfuse_fault'] = RuntimeError('future adapter unavailable')
        _register_task(langfuse_task)
        try:
            returned, _real, _cap = maybe_activate_context_tools(
                task=langfuse_task, cfg=langfuse_task['config'],
                tool_list=active_tools, has_real_tools=True, max_tool_rounds=50,
                model='gpt-4o-mini', messages=[])
            assert returned is active_tools
            assert langfuse_task['_agenticContextState'] == 'ACTIVE'
        finally:
            _cleanup_task(langfuse_task)

    assert all(value == fx['expected_external_network_calls']
               for value in calls.values()), calls


@pytest.mark.unit
def test_rehydrate_budget_prices_the_complete_tool_message(monkeypatch):
    """TEST-001-05: max_tokens prices the tool message the model receives.

    The budget decision and ``returned_tokens`` must be priced on the
    COMPLETE tool message — the serialized ACCEPTED payload inside the
    tool message the next round assembles, including the fixed structural
    overhead — never on the JSON text alone. At the critical budget (the
    content-only price) a small page, a nested ``toolRounds`` item and an
    item with arbitrary nested raw fields must all be rejected; a budget
    covering the complete tool message ACCEPTs the page and the accepted
    page provably fits the budget as the model receives it.
    """
    fx = _load(REHYDRATE_FIXTURE)
    archive = copy.deepcopy(fx['archive_messages'])
    cases = {case['name']: case for case in fx['wire_budget_cases']}
    probes = [
        ('small_page', [archive[0]]),
        ('nested_tool_rounds',
         copy.deepcopy(cases['raw_tool_rounds_priced_on_wire']
                       ['archive_messages'])),
        ('nested_raw_fields',
         copy.deepcopy(cases['arbitrary_nested_raw_fields_priced_on_wire']
                       ['archive_messages'])),
    ]
    calls, guards = _network_guard()
    with guards[0], guards[1], guards[2]:
        for name, messages in probes:
            critical = _content_only_budget(messages, fx['checkpoint_id'])
            full_budget = _wire_tokens({
                'status': 'ACCEPTED',
                'checkpoint_id': fx['checkpoint_id'],
                'messages': messages,
                'returned_tokens': 8000,
                'complete': False,
                'next_cursor': '0' * 32,
            })
            # The probe setup itself: the complete tool message exceeds the
            # content-only critical budget.
            assert full_budget > critical, name

            task = _active_task(fx, task_id=f'task_overhead_{name}')
            store = _ReadStore(
                _raw_with_marker(fx, task, archive if name == 'small_page'
                                 else messages),
                {(fx['archive_id'], fx['conv_id']):
                 archive if name == 'small_page' else messages})
            _patch_read_seams(monkeypatch, store)
            rejected = _result(task, f'call_overhead_{name}',
                               _valid_args(fx, critical))
            assert rejected['status'] == 'REJECTED', name
            assert rejected['code'] == 'FIRST_ITEM_EXCEEDS_BUDGET', name
            # The budget rejection stays a normal, non-terminal outcome.
            assert task['_agenticContextState'] == 'ACTIVE', name
            assert not task.get('_agenticContextRehydrateCursors'), name

            ok_task = _active_task(fx, task_id=f'task_overhead_{name}_ok')
            ok_store = _ReadStore(
                _raw_with_marker(fx, ok_task, archive if name == 'small_page'
                                 else messages),
                {(fx['archive_id'], fx['conv_id']):
                 archive if name == 'small_page' else messages})
            _patch_read_seams(monkeypatch, ok_store)
            accepted = _result(ok_task, f'call_overhead_{name}_ok',
                               _valid_args(fx, full_budget))
            assert accepted['status'] == 'ACCEPTED', name
            assert accepted['messages'] == messages[:1], name
            assert accepted['returned_tokens'] <= full_budget, name
            assert _wire_tokens(accepted) <= full_budget, name

    assert all(value == 0 for value in calls.values()), calls


@pytest.mark.unit
def test_rehydrate_issued_cursor_lost_receipt_is_terminal(monkeypatch):
    """TEST-001-06: a live task-local cursor makes a lost receipt terminal.

    An issued, unconsumed task-local continuation cursor proves this task
    already verified the APPLIED receipt. If the receipt (or the raw
    conversation carrying it) then disappears, the receipt/cursor
    invariant is broken: the call is REJECTED(REHYDRATE_INVARIANT), the
    task enters terminal DEGRADED(REHYDRATE_INVARIANT) and both Context
    schemas are stripped — whether the call resubmits the cursor, omits
    the optional cursor, or presents a forged one. An unknown forged
    cursor with no receipt and no live continuation stays the normal
    CHECKPOINT_NOT_APPLIED miss and never degrades the task; fully
    consumed cursors are no proof either.
    """
    from lib.tasks_pkg.agent_context.checkpoint import MARKER_FIELD
    from lib.tasks_pkg.agent_context.tool_defs import context_tool_schemas

    fx = _load(REHYDRATE_FIXTURE)
    archive = copy.deepcopy(fx['archive_messages'])
    budget = _page_budget(archive, fx['checkpoint_id'])
    caller_tools = _caller_tools()
    calls, guards = _network_guard()

    def _task_with_issued_cursor(task_id: str):
        active_tools = caller_tools + context_tool_schemas()
        task = _active_task(fx, task_id=task_id)
        task['_tool_schema'] = active_tools
        store = _ReadStore(
            _raw_with_marker(fx, task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, store)
        first = _result(task, f'{task_id}_first', _valid_args(fx, budget))
        assert first['status'] == 'ACCEPTED' and first['complete'] is False
        return task, store, active_tools, first['next_cursor']

    with guards[0], guards[1], guards[2]:
        # The APPLIED marker disappears after the cursor was issued.
        task, store, active_tools, cursor = _task_with_issued_cursor(
            'task_lost_marker')
        store.raw = [m for m in store.raw
                     if not (isinstance(m, dict) and MARKER_FIELD in m)]
        lost = _result(task, 'call_lost_marker_continue',
                       _valid_args(fx, budget, cursor))
        assert lost['status'] == 'REJECTED'
        assert lost['code'] == 'REHYDRATE_INVARIANT'
        assert task['_agenticContextState'] == 'DEGRADED'
        assert task['_agenticContextDegradedReason'] == 'REHYDRATE_INVARIANT'
        _assert_context_tools_removed(task, active_tools, caller_tools)

        # The raw conversation itself can no longer be loaded.
        raw_task, _raw_store, raw_active_tools, raw_cursor = (
            _task_with_issued_cursor('task_lost_raw'))
        monkeypatch.setattr(
            'lib.tasks_pkg.agent_context.store.load_raw_conversation',
            lambda conv_id: None)
        lost_raw = _result(raw_task, 'call_lost_raw_continue',
                           _valid_args(fx, budget, raw_cursor))
        assert lost_raw['status'] == 'REJECTED'
        assert lost_raw['code'] == 'REHYDRATE_INVARIANT'
        assert raw_task['_agenticContextState'] == 'DEGRADED'
        assert raw_task['_agenticContextDegradedReason'] == 'REHYDRATE_INVARIANT'
        _assert_context_tools_removed(raw_task, raw_active_tools, caller_tools)

        # Omitting the optional cursor cannot launder the lost receipt: the
        # live continuation still proves this task verified it.
        omit_task, omit_store, omit_active_tools, _omit_cursor = (
            _task_with_issued_cursor('task_lost_marker_omit'))
        omit_store.raw = [
            m for m in omit_store.raw
            if not (isinstance(m, dict) and MARKER_FIELD in m)]
        omitted = _result(omit_task, 'call_lost_marker_omit',
                          _valid_args(fx, budget))
        assert omitted['status'] == 'REJECTED'
        assert omitted['code'] == 'REHYDRATE_INVARIANT'
        assert omit_task['_agenticContextState'] == 'DEGRADED'
        assert (omit_task['_agenticContextDegradedReason']
                == 'REHYDRATE_INVARIANT')
        _assert_context_tools_removed(omit_task, omit_active_tools,
                                      caller_tools)

        # A forged cursor cannot launder it either while a live task-local
        # continuation exists.
        forge_task, forge_store, forge_active_tools, _forge_cursor = (
            _task_with_issued_cursor('task_lost_marker_forge'))
        forge_store.raw = [
            m for m in forge_store.raw
            if not (isinstance(m, dict) and MARKER_FIELD in m)]
        forged_lost = _result(forge_task, 'call_lost_marker_forge',
                              _valid_args(fx, budget, 'forged-cursor'))
        assert forged_lost['status'] == 'REJECTED'
        assert forged_lost['code'] == 'REHYDRATE_INVARIANT'
        assert forge_task['_agenticContextState'] == 'DEGRADED'
        assert (forge_task['_agenticContextDegradedReason']
                == 'REHYDRATE_INVARIANT')
        _assert_context_tools_removed(forge_task, forge_active_tools,
                                      caller_tools)

        # Fully consumed cursors are no proof: once the continuation ran to
        # completion, a missing receipt stays a normal miss and the task
        # stays ACTIVE.
        done_task = _active_task(fx, task_id='task_consumed_cursors')
        done_store = _ReadStore(
            _raw_with_marker(fx, done_task, archive),
            {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, done_store)
        done_page = _result(done_task, 'call_done_1', _valid_args(fx, budget))
        done_page = _result(done_task, 'call_done_2',
                            _valid_args(fx, budget, done_page['next_cursor']),
                            round_num=1)
        done_page = _result(done_task, 'call_done_3',
                            _valid_args(fx, budget, done_page['next_cursor']),
                            round_num=2)
        assert done_page['complete'] is True
        assert all(record['consumed'] for record
                   in done_task['_agenticContextRehydrateCursors'].values())
        done_store.raw = [
            m for m in done_store.raw
            if not (isinstance(m, dict) and MARKER_FIELD in m)]
        missed = _result(done_task, 'call_done_after_loss',
                         _valid_args(fx, budget))
        assert missed['status'] == 'REJECTED'
        assert missed['code'] == 'CHECKPOINT_NOT_APPLIED'
        assert done_task['_agenticContextState'] == 'ACTIVE'

        # An unknown forged cursor with no receipt is still a normal miss.
        forged_task = _active_task(fx, task_id='task_forged_no_receipt')
        forged_store = _ReadStore(
            [], {(fx['archive_id'], fx['conv_id']): archive})
        _patch_read_seams(monkeypatch, forged_store)
        forged = _result(forged_task, 'call_forged_no_receipt',
                         _valid_args(fx, budget, 'forged-cursor'))
        assert forged['status'] == 'REJECTED'
        assert forged['code'] == 'CHECKPOINT_NOT_APPLIED'
        assert forged_task['_agenticContextState'] == 'ACTIVE'
        assert forged_store.archive_calls == []

    assert all(value == 0 for value in calls.values()), calls
