"""Regression tests for precise compaction-cost counting.

Compaction's own LLM calls (L2 smart-summary + advanced-host summarizers)
must have their token usage counted toward the conversation's cost —
otherwise summary-based arms appear artificially cheaper than prune-only
arms, biasing the experiment. These tests pin the accumulator + the
advanced-host capture path.

Run:  pytest tests/test_compaction_usage_counting.py -v
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.mark.unit
def test_accumulator_sums_and_pops():
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, get_compaction_usage,
        pop_compaction_usage, reset_compaction_usage)
    reset_compaction_usage('cv')
    record_compaction_usage('cv', {'prompt_tokens': 1000, 'completion_tokens': 200,
                                   'total_tokens': 1200}, 'L2')
    record_compaction_usage('cv', {'prompt_tokens': 500, 'completion_tokens': 100,
                                   'total_tokens': 600}, 'advanced')
    g = get_compaction_usage('cv')
    assert g['prompt_tokens'] == 1500
    assert g['completion_tokens'] == 300
    assert g['total_tokens'] == 1800
    assert g['n_calls'] == 2
    # pop clears
    popped = pop_compaction_usage('cv')
    assert popped['prompt_tokens'] == 1500
    assert get_compaction_usage('cv') == {}


@pytest.mark.unit
def test_accumulator_ignores_empty_and_none():
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, get_compaction_usage)
    record_compaction_usage('', {'prompt_tokens': 9}, 'x')      # empty conv
    assert get_compaction_usage('') == {}
    record_compaction_usage('cv2', None, 'x')                   # None usage
    assert get_compaction_usage('cv2') == {}


@pytest.mark.unit
def test_advanced_summarizer_usage_is_captured(monkeypatch):
    """The advanced-host summarizer's dispatch_chat usage must land in the
    accumulator (the bug this fixes: usage was discarded)."""
    import lib.tasks_pkg.compaction._advanced as adv
    import lib.tasks_pkg.compaction._faithful_methods as fm
    import lib.tasks_pkg.compaction._compaction_usage as cu
    import lib.llm_dispatch as ld

    cu.reset_compaction_usage('cv3')
    monkeypatch.setattr(ld, 'dispatch_chat',
                        lambda msgs, **kw: ('SUMMARY', {'prompt_tokens': 4200,
                                                        'completion_tokens': 310,
                                                        'total_tokens': 4510}))
    monkeypatch.setattr(fm, '_raw_context_limit', lambda ctx: 200_000)
    monkeypatch.setattr(fm, '_tok', lambda m, t: 999_999)
    monkeypatch.setattr(fm, '_cooldown_ok', lambda c: True)
    monkeypatch.setattr(fm, '_select_middle_turns',
                        lambda ctx, keep_recent_tokens, protect_first_n=1, protect_last_n=0:
                        ([t for t in ctx.edit.turns()[1:-1]], 'MIDDLE ' * 200))

    msgs = [{'role': 'system', 'content': 's'},
            {'role': 'user', 'content': 'orig ' * 40}]
    for i in range(6):
        msgs += [{'role': 'assistant', 'content': f'w{i} ' * 40},
                 {'role': 'user', 'content': f'c{i}'}]
    msgs += [{'role': 'user', 'content': 'tail'}]

    adv.advanced_compact(msgs, conv_id='cv3',
                         task={'convId': 'cv3', 'config': {'model': 'deepseek-v4-flash'}},
                         advanced_steps=['summarize_openclaw'])
    g = cu.get_compaction_usage('cv3')
    assert g.get('prompt_tokens') == 4200, f'summarizer usage not captured: {g}'
    assert g.get('completion_tokens') == 310
    cu.reset_compaction_usage('cv3')


# ═════════════════════════════════════════════════════════════════════
#  FINDING-CP001D-08: per-call compaction provenance ledger
# ═════════════════════════════════════════════════════════════════════


def _seed_conv(db, conv_id, messages):
    """Seed a conversations row the way the parity tests do."""
    import json as _json
    import time as _time
    from lib.database._core_schema import CONVERSATIONS, upsert
    from lib.database import json_dumps_pg
    now_ms = int(_time.time() * 1000)
    upsert(db, CONVERSATIONS, {
        'id': conv_id, 'user_id': 1, 'title': 'cp001d-durable',
        'messages': json_dumps_pg(messages), 'msg_count': len(messages),
        'created_at': now_ms, 'updated_at': now_ms,
    }, insert_cols=['id', 'user_id', 'title', 'messages', 'msg_count',
                    'created_at', 'updated_at'], retry=True)
    db.commit()


def _read_tail(db, conv_id):
    import json as _json
    row = db.execute(
        'SELECT messages FROM conversations WHERE id=? AND user_id=1',
        (conv_id,)).fetchone()
    msgs = _json.loads(row[0]) if isinstance(row[0], str) else row[0]
    return msgs[-1]


@pytest.mark.unit
def test_accumulator_emits_sanitized_per_call_provenance_without_changing_aggregate():
    """FINDING-CP001D-08: two REAL record_compaction_usage calls produce
    exactly two sanitized per-call records (seq/kind/model/provider/
    numeric usage/provenance) while the aggregate keeps its EXACT legacy
    shape — no ``_calls`` leak, no dispatch internals."""
    import json as _json
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, get_compaction_usage,
        get_compaction_usage_calls, reset_compaction_usage)
    reset_compaction_usage('cv_calls')
    record_compaction_usage('cv_calls', {
        'prompt_tokens': 1000, 'completion_tokens': 200,
        'total_tokens': 1200,
        '_dispatch': {'model': 'gpt-4o', 'provider_id': 'openai',
                      'key': 'sk-secret', 'key_tail': '1234',
                      'latency_ms': 77, 'attempt': 2, '429_retries': 1},
    }, 'L2')
    record_compaction_usage('cv_calls', {
        'input_tokens': 500, 'output_tokens': 100,
    }, 'advanced')
    # Aggregate keeps the exact legacy shape: n_calls + numeric keys only.
    g = get_compaction_usage('cv_calls')
    assert g == {'n_calls': 2, 'prompt_tokens': 1000,
                 'completion_tokens': 200, 'total_tokens': 1200,
                 'input_tokens': 500, 'output_tokens': 100}
    assert '_calls' not in g
    # Per-call records, exact order and content.
    calls = get_compaction_usage_calls('cv_calls')
    assert len(calls) == 2
    assert calls[0]['seq'] == 1
    assert calls[0]['kind'] == 'L2'
    assert calls[0]['model'] == 'gpt-4o'
    assert calls[0]['provider_id'] == 'openai'
    assert calls[0]['usage'] == {'prompt_tokens': 1000,
                                 'completion_tokens': 200,
                                 'total_tokens': 1200}
    assert calls[0]['provenance'] == {'source': 'compaction_usage',
                                      'identity': 'compaction-1'}
    assert calls[1]['seq'] == 2
    assert calls[1]['kind'] == 'advanced'
    assert calls[1]['model'] is None
    assert calls[1]['provider_id'] is None
    assert calls[1]['usage'] == {'input_tokens': 500, 'output_tokens': 100}
    assert calls[1]['provenance'] == {'source': 'compaction_usage',
                                      'identity': 'compaction-2'}
    # No dispatch internals or secrets leak into the records.
    blob = _json.dumps(calls)
    for banned in ('key', 'key_tail', 'latency_ms', 'attempt',
                   '429_retries', '_dispatch', 'sk-secret', '1234'):
        assert banned not in blob, banned
    reset_compaction_usage('cv_calls')


@pytest.mark.unit
def test_compaction_usage_and_calls_are_drained_atomically():
    """FINDING-CP001D-08: aggregate and calls drain atomically under one
    lock — n_calls == len(calls), identities unique, both empty after the
    drain, and the legacy pop API shape is unchanged."""
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, pop_compaction_usage,
        pop_compaction_usage_with_calls, get_compaction_usage,
        reset_compaction_usage)
    reset_compaction_usage('cv_atomic')
    for i in range(5):
        record_compaction_usage('cv_atomic', {
            'prompt_tokens': 100 + i, 'completion_tokens': 10 + i,
            'total_tokens': 110 + 2 * i,
            '_dispatch': {'model': f'm{i}', 'provider_id': 'openai'}},
            'L2' if i % 2 == 0 else 'advanced')
    agg, calls = pop_compaction_usage_with_calls('cv_atomic')
    assert agg['n_calls'] == 5
    assert len(calls) == 5
    assert agg['n_calls'] == len(calls)
    identities = [c['provenance']['identity'] for c in calls]
    assert len(set(identities)) == 5
    assert identities == [f'compaction-{i}' for i in range(1, 6)]
    # Atomic: after the drain BOTH are empty.
    assert get_compaction_usage('cv_atomic') == {}
    assert pop_compaction_usage_with_calls('cv_atomic') == ({}, [])
    # Legacy pop API keeps its exact shape (no private fields).
    reset_compaction_usage('cv_legacy')
    record_compaction_usage('cv_legacy', {'prompt_tokens': 7}, 'L2')
    popped = pop_compaction_usage('cv_legacy')
    assert popped == {'n_calls': 1, 'prompt_tokens': 7}
    assert '_calls' not in popped
    reset_compaction_usage('cv_legacy')


@pytest.mark.unit
def test_compaction_provenance_survives_durable_paths():
    """FINDING-CP001D-08: aggregate + calls survive BOTH durable paths —
    task_results.metadata (real writer) and the conversation terminal
    tail (real _sync_result_to_conversation). After the in-memory task is
    dropped, each source independently restores the sanitized audit data,
    and _committedMsg matches the DB tail."""
    import json as _json
    from lib.database import DOMAIN_CHAT, get_thread_db, db_execute_with_retry
    from lib.tasks_pkg.manager import (create_task,
                                        _conv_latest_task, _conv_latest_task_lock)
    from lib.tasks_pkg.manager._persist import build_result_meta, persist_task_result
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, reset_compaction_usage)
    from lib.tasks_pkg.orchestrator._finalize import _fold_compaction_usage_into_task

    conv_id = 'cv-cp001d-durable'
    db = get_thread_db(DOMAIN_CHAT)
    db_execute_with_retry(
        db, 'DELETE FROM conversations WHERE id=? AND user_id=1', (conv_id,))
    db_execute_with_retry(
        db, 'DELETE FROM task_results WHERE conv_id=?', (conv_id,))
    db.commit()
    _seed_conv(db, conv_id, [
        {'role': 'user', 'content': 'U1', 'timestamp': 1},
        {'role': 'assistant', 'content': '', 'timestamp': 2},
    ])
    try:
        reset_compaction_usage(conv_id)
        record_compaction_usage(conv_id, {
            'prompt_tokens': 700, 'completion_tokens': 80,
            'total_tokens': 780,
            '_dispatch': {'model': 'gpt-4o-mini', 'provider_id': 'openai',
                          'key': 'sk-secret', 'key_tail': '9999',
                          'latency_ms': 12, 'attempt': 1, '429_retries': 0}},
            'L2')
        record_compaction_usage(conv_id, {
            'input_tokens': 300, 'output_tokens': 40}, 'advanced')

        task = create_task(conv_id, [{'role': 'user', 'content': 'U1'}], {})
        task['content'] = 'durable compaction audit'
        task['thinking'] = ''
        task['finishReason'] = 'stop'
        task['status'] = 'done'
        task['model'] = 'gpt-4o'
        task['provider_id'] = 'openai'
        task['usage'] = {'prompt_tokens': 5000, 'completion_tokens': 300,
                         'total_tokens': 5300}
        with _conv_latest_task_lock:
            _conv_latest_task[conv_id] = task['id']

        # REAL finalizer fold -> REAL meta -> REAL writers.
        _fold_compaction_usage_into_task(task)
        assert task['compactionUsage']['n_calls'] == 2
        assert len(task['compactionUsageCalls']) == 2
        assert task['compactionUsageCalls'][0]['model'] == 'gpt-4o-mini'
        assert task['compactionUsageCalls'][0]['provenance'][
            'identity'] == 'compaction-1'
        meta = build_result_meta(task)
        assert meta.get('compactionUsage') is not None
        assert meta.get('compactionUsageCalls') is not None
        # FINDING-CP001D-11: the REAL production wiring is
        # persist_task_result alone — it internally calls
        # _sync_result_to_conversation (the orchestrator hoists it before
        # the done event). No explicit sync call here: a wiring mutation
        # that drops the internal sync must fail the assertions below.
        persist_task_result(task)
        committed = task.get('_committedMsg')
        assert committed is not None, '_committedMsg not stamped'
        assert committed.get('compactionUsageCalls') == (
            meta['compactionUsageCalls'])

        # ── Source 1: task_results.metadata ──
        row = db.execute(
            'SELECT metadata FROM task_results WHERE conv_id=? '
            'ORDER BY completed_at DESC LIMIT 1', (conv_id,)).fetchone()
        assert row is not None, 'task_results row missing'
        meta_db = (_json.loads(row[0]) if isinstance(row[0], str) else row[0])
        assert meta_db['compactionUsage']['n_calls'] == 2
        assert meta_db['compactionUsage']['prompt_tokens'] == 700
        calls_db = meta_db['compactionUsageCalls']
        assert len(calls_db) == 2
        assert calls_db[0]['model'] == 'gpt-4o-mini'
        assert calls_db[1]['model'] is None
        assert calls_db[1]['provider_id'] is None
        blob = _json.dumps(meta_db)
        for banned in ('sk-secret', '9999', 'latency_ms', 'attempt',
                       '429_retries', '_dispatch'):
            assert banned not in blob, banned

        # ── Source 2: conversations.messages terminal tail ──
        db_tail = _read_tail(db, conv_id)
        assert db_tail.get('compactionUsage') == meta_db['compactionUsage']
        assert db_tail.get('compactionUsageCalls') == (
            meta_db['compactionUsageCalls'])
        assert committed['compactionUsageCalls'] == (
            db_tail['compactionUsageCalls'])

        # The in-memory task is gone: both sources independently restore.
        task['compactionUsageCalls'] = None
        task['compactionUsage'] = None
        assert db_tail['compactionUsageCalls'][0]['provenance'][
            'identity'] == 'compaction-1'
        assert meta_db['compactionUsageCalls'][0]['provenance'] == {
            'source': 'compaction_usage', 'identity': 'compaction-1'}
    finally:
        with _conv_latest_task_lock:
            _conv_latest_task.pop(conv_id, None)
        db_execute_with_retry(
            db, 'DELETE FROM conversations WHERE id=? AND user_id=1',
            (conv_id,))
        db_execute_with_retry(
            db, 'DELETE FROM task_results WHERE conv_id=?', (conv_id,))
        db.commit()
        reset_compaction_usage(conv_id)


# ═════════════════════════════════════════════════════════════════════
#  FINDING-CP001D-09/10: persist-sanitizer fail-closed + detached copies
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.unit
def test_persist_sanitizer_fails_closed_on_malformed_compaction_fields():
    """FINDING-CP001D-09: the persist-boundary sanitizer FAILS CLOSED on
    malformed compaction provenance — wrong container types, bad record
    fields and canary secrets never reach metadata; provenance is rebuilt
    from the trusted seq, never trusted from the task."""
    import json as _json
    from lib.tasks_pkg.manager._persist import (
        build_result_meta, _sanitize_compaction_usage_for_persist,
        _sanitize_compaction_calls_for_persist)

    # A/B: wrong container types are omitted, never returned verbatim.
    task = {'id': 't-mal', 'convId': 'cv-mal', 'status': 'done',
            'finishReason': 'stop',
            'compactionUsage': 'SK-STR-CANARY',
            'compactionUsageCalls': {'d': 'DICT-CANARY'}}
    meta = build_result_meta(task)
    assert 'compactionUsage' not in meta, meta
    assert 'compactionUsageCalls' not in meta, meta
    assert 'CANARY' not in _json.dumps(meta)
    assert _sanitize_compaction_usage_for_persist('X') == {}
    assert _sanitize_compaction_usage_for_persist(['X']) == {}
    assert _sanitize_compaction_calls_for_persist({'d': 'x'}) == []
    assert _sanitize_compaction_calls_for_persist('X') == []

    # Security HIGH (FINDING-CP001D-09): usage._dispatch is stripped
    # FIELD-WISE at the persist boundary — the ACTUAL served identity
    # (model/provider_id) survives for the durable cost authority
    # (CP001D-05), while key/key_tail/latency/attempt/429_retries are
    # dropped and never reach the DB.
    from lib.tasks_pkg.manager._persist import _sanitize_usage_for_persist
    clean = _sanitize_usage_for_persist({
        'prompt_tokens': 100, 'completion_tokens': 10,
        '_dispatch': {'model': 'm-9', 'provider_id': 'p-9',
                      'key': 'sk-leak', 'key_tail': '1234',
                      'latency_ms': 5, 'attempt': 1, '429_retries': 0}})
    assert clean['_dispatch'] == {'model': 'm-9', 'provider_id': 'p-9'}
    assert clean['prompt_tokens'] == 100
    blob = _json.dumps(clean)
    for banned in ('sk-leak', '1234', 'latency_ms', 'attempt',
                   '429_retries'):
        assert banned not in blob, banned

    # C: malformed records — normalize or drop, never leak.
    calls = [
        # model/provider wrong types -> None; provenance rebuilt from seq;
        # extra secrets dropped.
        {'seq': 1, 'kind': 'L2',
         'model': {'nested': 'M-CANARY'}, 'provider_id': ['P-CANARY'],
         'usage': {'prompt_tokens': 100, 'secret_key': 'SECRET-CANARY'},
         'provenance': {'source': 'evil_source', 'identity': 'compaction-99'},
         'key': 'SK-CANARY', '_dispatch': {'model': 'X'}},
        # seq=True is a bool — NOT a valid positive integer -> drop.
        {'seq': True, 'kind': 'L2', 'model': 'gpt-4o',
         'provenance': {'source': 'compaction_usage',
                        'identity': 'compaction-2'}},
        # kind not in L2/advanced -> drop.
        {'seq': 3, 'kind': 'evil-kind', 'model': 'gpt-4o'},
        # seq not an integer -> drop.
        {'seq': 'x', 'kind': 'L2', 'model': 'gpt-4o'},
        # seq <= 0 -> drop.
        {'seq': 0, 'kind': 'L2', 'model': 'gpt-4o'},
    ]
    out = _sanitize_compaction_calls_for_persist(calls)
    assert len(out) == 1, out
    rec = out[0]
    assert rec['seq'] == 1
    assert rec['kind'] == 'L2'
    assert rec['model'] is None
    assert rec['provider_id'] is None
    assert rec['usage'] == {'prompt_tokens': 100}
    # Provenance is REBUILT from the trusted seq — never the input.
    assert rec['provenance'] == {'source': 'compaction_usage',
                                 'identity': 'compaction-1'}
    blob = _json.dumps(out)
    for banned in ('CANARY', 'evil_source', 'compaction-99', 'secret_key',
                   'key', '_dispatch'):
        assert banned not in blob, banned


@pytest.mark.unit
def test_compaction_usage_calls_returns_detached_copies():
    """FINDING-CP001D-10: get/pop return fully DETACHED copies — mutating
    the returned nested usage/provenance must never touch the internal
    ledger, and two reads never share mutable objects."""
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, get_compaction_usage_calls,
        pop_compaction_usage_with_calls, reset_compaction_usage)
    reset_compaction_usage('cv_detached')
    record_compaction_usage('cv_detached', {
        'prompt_tokens': 100, 'completion_tokens': 10, 'total_tokens': 110,
        '_dispatch': {'model': 'm-1', 'provider_id': 'p-1'}}, 'L2')
    calls1 = get_compaction_usage_calls('cv_detached')
    # Mutate every mutable part of the returned copy.
    calls1[0]['usage']['prompt_tokens'] = 999999
    calls1[0]['usage']['evil'] = 'E-CANARY'
    calls1[0]['provenance']['identity'] = 'compaction-999'
    calls1[0]['provenance']['source'] = 'evil'
    calls1[0]['model'] = 'mutated'
    calls1[0]['extra'] = 'X-CANARY'
    # The internal ledger is untouched.
    calls2 = get_compaction_usage_calls('cv_detached')
    assert calls2[0]['usage']['prompt_tokens'] == 100, calls2
    assert 'evil' not in calls2[0]['usage']
    assert calls2[0]['provenance'] == {'source': 'compaction_usage',
                                       'identity': 'compaction-1'}
    assert calls2[0]['model'] == 'm-1'
    assert 'extra' not in calls2[0]
    # pop also returns a fully detached copy; reads never share objects.
    agg, calls3 = pop_compaction_usage_with_calls('cv_detached')
    calls3[0]['usage']['prompt_tokens'] = 777
    calls3[0]['provenance']['identity'] = 'compaction-777'
    assert calls2[0]['usage']['prompt_tokens'] == 100
    assert calls2[0]['provenance']['identity'] == 'compaction-1'
    assert calls3[0]['usage']['prompt_tokens'] == 777
    reset_compaction_usage('cv_detached')


@pytest.mark.unit
def test_source_ledger_rejects_bool_usage_values_and_keeps_detached_calls():
    """FINDING-CP001D-14: bool is not a numeric usage value at the
    accumulator source. It must not create a split truth where the aggregate
    drops it but the per-call ledger preserves it."""
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, get_compaction_usage,
        get_compaction_usage_calls, reset_compaction_usage)

    conv_id = 'cv-bool-source-ledger'
    reset_compaction_usage(conv_id)
    try:
        record_compaction_usage(conv_id, {
            'prompt_tokens': True,
            'completion_tokens': False,
            'input_tokens': 7,
            'output_tokens': 1.5,
        }, 'L2')

        aggregate = get_compaction_usage(conv_id)
        assert aggregate['n_calls'] == 1
        assert 'prompt_tokens' not in aggregate
        assert 'completion_tokens' not in aggregate
        assert aggregate['input_tokens'] == 7
        assert aggregate['output_tokens'] == 1.5

        calls = get_compaction_usage_calls(conv_id)
        assert len(calls) == 1
        assert calls[0]['usage'] == {'input_tokens': 7, 'output_tokens': 1.5}

        # The getter must still return a deep copy after filtering bools.
        calls[0]['usage']['input_tokens'] = 999
        assert get_compaction_usage_calls(conv_id)[0]['usage'] == {
            'input_tokens': 7, 'output_tokens': 1.5}
    finally:
        reset_compaction_usage(conv_id)
