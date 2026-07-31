"""TASK-001 CP-001B: checkpoint candidate contract + archive/rev-CAS apply.

Drives the production seams against two frozen fixtures WITHOUT touching a
real database, the network, or any Provider:

- ``fixtures/checkpoint-contract-v1.json`` — candidate creation: argument
  scope (privilege-escalation keys rejected), the 65536-byte serialized
  boundary, checkpoint_id formula + tool_call_id idempotency/conflict, the
  single-pending rule, state gates (INACTIVE/DEGRADED), pinned content
  (system/user/meta/current turn/APPLIED markers/branched raw assistant),
  deterministic max-canonical-size selection with earliest-turn ties, the
  prompt/live ↔ conversation/raw two-form mapping, fail-closed malformed
  segments (half pair / orphan result / duplicate ids / unfinished turn),
  the fail-closed context_rehydrate stub and off-mode inertness.

- ``fixtures/cas-rewrite-v1.json`` — the apply path: archive-before-CAS
  ordering, the atomic single-UPDATE raw rewrite + APPLIED marker, rev-CAS
  with exactly one reload/revalidate/rebuild retry reusing the same archive,
  prompt-side splice + server-store refresh + usage-cache invalidation only
  after CAS success, and every DEGRADED trigger (archive failure, scope
  mismatch either side, single-writer loss, two CAS misses, unclassified
  error) with no re-activation afterwards.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).parent / 'fixtures'
CONTRACT_FIXTURE = FIXTURE_DIR / 'checkpoint-contract-v1.json'
CAS_FIXTURE = FIXTURE_DIR / 'cas-rewrite-v1.json'
REPO_ROOT = Path(__file__).resolve().parents[2]


# ══════════════════════════════════════════════════════════
#  Shared helpers
# ══════════════════════════════════════════════════════════
def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _canonical_bytes(value) -> bytes:
    from lib.telemetry_export.canonical_json import canonical_json_bytes
    return canonical_json_bytes(value)


def _canonical_sha256(value) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _normalize_user_text(msg: dict) -> str:
    """Independent reimplementation of the frozen user-anchor normalization.

    A raw-side user message carries a plain string ``content``; a prompt-side
    multimodal user message carries block lists — only the text blocks anchor.
    """
    content = msg.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(
            block.get('text') or ''
            for block in content
            if isinstance(block, dict) and block.get('type') == 'text'
        )
    return ''


def _expected_checkpoint_id(fx: dict, conv_id: str, task_id: str,
                            tool_call_id: str, args) -> str:
    """Recompute the frozen id formula independently of the production code."""
    payload = {
        'version': 1,
        'conv_id': conv_id,
        'task_id': task_id,
        'tool_call_id': tool_call_id,
        'arguments': args,
    }
    assert sorted(payload) == fx['checkpoint_id_payload_keys']
    return fx['checkpoint_id_prefix'] + hashlib.sha256(
        _canonical_bytes(payload)).hexdigest()


def _expected_scope_sha256(fx: dict, conv_id: str) -> str:
    """Recompute the PRD §9.2 identity scope independently: principal,
    normalized project identity, branch identity and conversation ID —
    stable across tasks, never derived from the per-task snapshot."""
    identity = fx['scope_identity']
    payload = {
        'version': identity['version'],
        'principal': identity['principal'],
        'project': identity['project'],
        'branch': identity['branch'],
        'conv_id': conv_id,
    }
    assert sorted(payload) == identity['payload_keys']
    return _canonical_sha256(payload)


def _resolve_sentinels(value):
    if isinstance(value, dict) and value.get('__sentinel__') == 'NaN':
        return float('nan')
    if isinstance(value, dict):
        return {k: _resolve_sentinels(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_sentinels(v) for v in value]
    return value


def _apply_arg_mutation(valid_args: dict, mutation) -> object:
    """Apply one fixture mutation spec to a deepcopy of the valid args."""
    if isinstance(mutation, str):
        mutation = _load(CONTRACT_FIXTURE)['schema_mutations'][mutation]
    if mutation['op'] == 'replace_args':
        return _resolve_sentinels(copy.deepcopy(mutation['value']))
    args = copy.deepcopy(valid_args)
    target = args
    for key in mutation['path'][:-1]:
        target = target[key]
    if mutation['op'] == 'set':
        target[mutation['path'][-1]] = _resolve_sentinels(
            copy.deepcopy(mutation['value']))
    elif mutation['op'] == 'delete':
        del target[mutation['path'][-1]]
    else:  # pragma: no cover - fixture authoring error
        raise AssertionError(f"unknown mutation op: {mutation['op']}")
    return args


def _resolve_args(fx: dict, spec):
    """Resolve a call's ``args`` spec into concrete parsed arguments."""
    valid = fx['defaults']['valid_args'] if 'defaults' in fx else fx['args']
    if spec == 'valid':
        return copy.deepcopy(valid)
    if spec == 'padded_to_limit':
        return _padded_args(valid, fx['max_params_bytes'])
    if spec == 'padded_over_limit':
        return _padded_args(valid, fx['max_params_bytes'] + 1)
    if isinstance(spec, dict) and 'mutate' in spec:
        return _apply_arg_mutation(valid, spec['mutate'])
    if isinstance(spec, dict):
        return _resolve_sentinels(copy.deepcopy(spec))
    raise AssertionError(f'unknown args spec: {spec!r}')


def _padded_args(valid: dict, target_size: int) -> dict:
    """Pad ``checkpoint.goal`` so the canonical serialization hits a size."""
    args = copy.deepcopy(valid)
    delta = target_size - len(_canonical_bytes(args))
    assert delta > 0, 'fixture valid args already exceed the size boundary'
    args['checkpoint']['goal'] += 'P' * delta
    assert len(_canonical_bytes(args)) == target_size
    return args


def _compose_messages(fx: dict, turns: list) -> tuple[list, list]:
    """Compose a prompt/live message list from fixture turn specs.

    Handles both the contract fixture (``user`` library keys + named
    ``segment_library`` entries) and the CAS fixture (literal user text +
    inline segment lists). Returns ``(messages, turn_map)`` where each
    turn_map entry is ``{user_idx, start, end, segment}``.
    """
    user_lib = fx.get('user_library', {})
    seg_lib = fx.get('segment_library', {})
    messages: list = []
    turn_map: list = []
    for turn in turns:
        user_ref = turn.get('user')
        user_text = user_lib.get(user_ref, user_ref)
        user_idx = len(messages)
        messages.append({'role': 'user', 'content': user_text})
        segment = turn.get('segment')
        if isinstance(segment, str):
            segment = seg_lib[segment]
        segment = copy.deepcopy(segment) if segment else []
        start = len(messages)
        messages.extend(segment)
        turn_map.append({'user_idx': user_idx, 'start': start,
                         'end': len(messages), 'segment': segment})
    return messages, turn_map


def _mutate_raw(raw: list, mutations: list) -> list:
    """Apply raw-conversation mutations (branches / markers / anchors)."""
    raw = copy.deepcopy(raw)
    for mutation in mutations:
        user_indices = [i for i, m in enumerate(raw)
                        if isinstance(m, dict) and m.get('role') == 'user']
        k = mutation['turn_ordinal']
        unit_first = user_indices[k] + 1
        if mutation['op'] == 'add_branches':
            raw[unit_first]['branches'] = [{'title': 'alt', 'messages': []}]
        elif mutation['op'] == 'add_marker':
            raw[unit_first]['_agenticContextCheckpoint'] = {
                'status': 'APPLIED', 'checkpoint_id': 'cp1_old'}
        elif mutation['op'] == 'set_user_content':
            raw[user_indices[k]]['content'] = mutation['value']
        elif mutation['op'] == 'insert_role_in_unit':
            raw.insert(unit_first + 1,
                       {'role': mutation['role'], 'content': 'bogus inserted row'})
        else:  # pragma: no cover - fixture authoring error
            raise AssertionError(f"unknown raw mutation: {mutation['op']}")
    return raw


class _FakeRawStore:
    """In-memory stand-in for the rev-CAS store seam.

    ``cas_results`` is a queue of rowcounts; a 0 simulates a lost race — the
    fake then applies the configured concurrent-writer mutation and bumps
    ``rev`` so the next load observes the winning state.
    """

    def __init__(self, raw, rev: int, *, cas_results=None, error: bool = False,
                 miss_append=None):
        self._raw = copy.deepcopy(raw) if raw is not None else None
        self._rev = rev
        self.cas_results = list(cas_results or [])
        self.error = error
        self.miss_append = copy.deepcopy(miss_append)
        self.load_calls = 0
        self.cas_calls: list = []
        self.writes: list = []

    def load(self, conv_id):
        self.load_calls += 1
        if self.error:
            raise RuntimeError('injected store failure')
        if self._raw is None:
            return None
        return copy.deepcopy(self._raw), self._rev

    def cas(self, conv_id, messages, expected_rev):
        self.cas_calls.append((conv_id, copy.deepcopy(messages), expected_rev))
        result = self.cas_results.pop(0) if self.cas_results else 1
        if result:
            self._raw = copy.deepcopy(messages)
            self._rev += 1
            self.writes.append(copy.deepcopy(messages))
            return 1
        # A concurrent writer won: rev advanced and the configured tail landed.
        self._rev += 1
        if self.miss_append is not None and self._raw is not None:
            self._raw.append(copy.deepcopy(self.miss_append))
        return 0


class _ArchiveSpy:
    def __init__(self, returns):
        self.returns = list(returns or [])
        self.calls: list = []

    def __call__(self, conv_id, messages, summary='', **kwargs):
        self.calls.append({'conv_id': conv_id,
                           'messages': copy.deepcopy(messages),
                           'summary': summary, 'kwargs': kwargs})
        return self.returns.pop(0) if self.returns else 9001


def _patch_seams(monkeypatch, store: _FakeRawStore, archive: _ArchiveSpy):
    """Replace every CP-001B side-effect leaf with deterministic fakes."""
    saves: list = []
    invalidations: list = []
    notifies: list = []
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.load_raw_conversation', store.load)
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.cas_rewrite_conversation', store.cas)
    monkeypatch.setattr(
        'lib.tasks_pkg.compaction._archive._archive_transcript', archive)
    monkeypatch.setattr(
        'lib.tasks_pkg.server_message_store.save_messages',
        lambda *a, **k: saves.append(a))
    monkeypatch.setattr(
        'lib.token_counter.usage_cache.invalidate',
        lambda *a, **k: invalidations.append(a))
    monkeypatch.setattr(
        'lib.tasks_pkg.persistence_store.DefaultConversationStore'
        '.notify_conversation_changed',
        lambda _self, conv_id: notifies.append(conv_id))
    return saves, invalidations, notifies


def _block_network():
    """Transport guard: any external call fails the test immediately."""
    calls = {'httpx_client_send': 0, 'httpx_async_client_send': 0,
             'requests_session_send': 0}

    def _blocked(key):
        def _send(*args, **kwargs):
            calls[key] += 1
            raise AssertionError(f'external network transport reached: {key}')
        return _send

    from unittest.mock import patch
    return calls, (patch('httpx.Client.send', _blocked('httpx_client_send')),
                   patch('httpx.AsyncClient.send', _blocked('httpx_async_client_send')),
                   patch('requests.Session.send', _blocked('requests_session_send')))


def _base_tool_schema() -> list:
    return [{
        'type': 'function',
        'function': {
            'name': 'read_files',
            'description': 'Read files.',
            'parameters': {'type': 'object', 'properties': {},
                           'additionalProperties': False},
        },
    }]


# ══════════════════════════════════════════════════════════
#  Contract-fixture case runner
# ══════════════════════════════════════════════════════════
def _run_contract_case(fx: dict, case: dict, monkeypatch) -> None:
    from lib.tasks_pkg.agent_context import checkpoint as cp

    defaults = fx['defaults']
    messages, turn_map = _compose_messages(fx, case.get('turns', []))
    raw = None
    if case.get('raw'):
        raw = copy.deepcopy(fx['raw_library'][case['raw']])
        if case.get('raw_mutations'):
            raw = _mutate_raw(raw, case['raw_mutations'])
    store = _FakeRawStore(raw, 41)
    archive = _ArchiveSpy([9001])
    saves, invalidations, notifies = _patch_seams(monkeypatch, store, archive)

    task = {
        'id': defaults['task_id'],
        'convId': defaults['conv_id'],
        'status': 'running',
        'aborted': False,
        'config': {'agenticContextMode': 'on'},
        'messages': messages,
        '_compact_messages': messages,
    }
    state = case.get('state', 'ACTIVE')
    base_tools = None
    if state == 'ACTIVE':
        task['_agenticContextState'] = 'ACTIVE'
    elif state == 'DEGRADED':
        task['_agenticContextState'] = 'DEGRADED'
        task['_agenticContextDegradedReason'] = case.get('degraded_reason',
                                                         'APPLY_ERROR')
    elif state == 'OFF':
        # Drive the REAL CP-001A activation hook in off mode first: it must
        # stay INACTIVE and leave the caller's tool list byte-identical.
        from lib.tasks_pkg.agent_context.activation import (
            maybe_activate_context_tools)
        base_tools = _base_tool_schema()
        task['_tool_schema'] = base_tools
        task['config'] = {'agenticContextMode': 'off'}
        new_tools, has_real, cap = maybe_activate_context_tools(
            task=task, cfg=task['config'], tool_list=base_tools,
            has_real_tools=True, max_tool_rounds=50,
            model='gpt-4o-mini', messages=messages)
        assert new_tools is base_tools and has_real is True and cap == 50, case['name']
        assert task['_agenticContextState'] == 'INACTIVE', case['name']
    else:
        task['_agenticContextState'] = 'INACTIVE'

    # Fixture self-check: the tie segments really are byte-size-equal.
    if case.get('self_check_tie_equal_size'):
        seg_a, seg_b = (fx['segment_library'][n]
                        for n in case['self_check_tie_equal_size'])
        assert len(_canonical_bytes(seg_a)) == len(_canonical_bytes(seg_b)), case['name']

    messages_before = copy.deepcopy(messages)
    raw_before = copy.deepcopy(store._raw)
    results: list[str] = []
    for call in case['calls']:
        args = _resolve_args(fx, call['args'])
        result_str = cp.checkpoint_tool_result(
            task=task, tool_call_id=call['id'], fn_args=args,
            round_num=defaults['round_num'])
        results.append(result_str)
        parsed = json.loads(result_str)
        expect = call['expect']
        prefix = f"case={case['name']} call={call['id']}"
        assert parsed['status'] == expect['status'], prefix
        if 'code' in expect:
            assert parsed['code'] == expect['code'], prefix
        if expect['status'] == 'ACCEPTED':
            assert parsed['checkpoint_id'] == _expected_checkpoint_id(
                fx, defaults['conv_id'], defaults['task_id'], call['id'], args), prefix
            if 'checkpoint_id' in expect:
                assert parsed['checkpoint_id'] == expect['checkpoint_id'], prefix
            if 'turn_ordinal' in expect:
                assert parsed['turn_ordinal'] == expect['turn_ordinal'], prefix
        if 'same_result_as_call' in expect:
            assert result_str == results[expect['same_result_as_call']], prefix

    # ── Case-level invariants ──
    cexpect = case.get('expect', {})
    if 'store_loads_max' in cexpect:
        assert store.load_calls <= cexpect['store_loads_max'], case['name']
    if 'archive_calls' in cexpect:
        assert len(archive.calls) == cexpect['archive_calls'], case['name']
    if 'usage_cache_invalidations' in cexpect:
        assert len(invalidations) == cexpect['usage_cache_invalidations'], case['name']
    if 'ledger_entries' in cexpect:
        ledger = task.get('_agenticContextCheckpointCalls') or {}
        assert len(ledger) == cexpect['ledger_entries'], case['name']
    if 'candidate_count' in cexpect:
        count = 1 if task.get('_agenticContextCandidate') else 0
        assert count == cexpect['candidate_count'], case['name']
    if cexpect.get('messages_unchanged'):
        assert messages == messages_before, case['name']
    if cexpect.get('raw_unchanged'):
        assert store._raw == raw_before and not store.cas_calls, case['name']
    if cexpect.get('tool_schema_unchanged'):
        assert task.get('_tool_schema') is base_tools, case['name']
    assert saves == [], case['name']  # candidate creation never refreshes the store

    # ── Deep candidate assertions when one was accepted ──
    accepted = [c for c in case['calls'] if c['expect']['status'] == 'ACCEPTED']
    if accepted:
        candidate = task.get('_agenticContextCandidate')
        assert candidate is not None, case['name']
        assert candidate['status'] == fx['candidate_status'], case['name']
        last = accepted[-1]
        k = last['expect'].get('turn_ordinal')
        if k is not None:
            span = candidate['prompt_span']
            tm = turn_map[k]
            assert span == [tm['start'], tm['end']], case['name']
            snapshot = candidate['snapshot']
            assert sorted(snapshot) == fx['snapshot_keys'], case['name']
            assert snapshot['version'] == 1, case['name']
            assert snapshot['source_task_id'] == defaults['task_id'], case['name']
            assert snapshot['source_round'] == defaults['round_num'], case['name']
            assert snapshot['turn_ordinal'] == k, case['name']
            assert snapshot['prefix_sha256'] == _canonical_sha256(
                messages[:tm['start']]), case['name']
            assert snapshot['candidate_sha256'] == _canonical_sha256(
                messages[tm['start']:tm['end']]), case['name']
            raw_users = [m for m in (raw or [])
                         if isinstance(m, dict) and m.get('role') == 'user']
            assert snapshot['following_user_anchor_sha256'] == _canonical_sha256(
                _normalize_user_text(raw_users[k + 1])), case['name']
            assert candidate['scope_sha256'] == _expected_scope_sha256(
                fx, defaults['conv_id']), case['name']
            # The PRD scope is task-independent: it must NOT collapse into
            # the per-task CacheBoundarySnapshot hash.
            assert candidate['scope_sha256'] != _canonical_sha256(snapshot), \
                case['name']
            # The candidate pins content; it must never mutate history itself.
            assert messages == messages_before, case['name']


@pytest.mark.unit
def test_checkpoint_contract_scope_and_idempotency(monkeypatch):
    """TEST-001-03: candidate scope, idempotency, selection and inertness."""
    fx = _load(CONTRACT_FIXTURE)
    network_calls, patches = _block_network()
    with patches[0], patches[1], patches[2]:
        for case in fx['cases']:
            _run_contract_case(fx, case, monkeypatch)
        _run_rehydrate_stub(fx, monkeypatch)
        _assert_handlers_registered()
    assert all(count == 0 for count in network_calls.values()), network_calls


def _run_rehydrate_stub(fx: dict, monkeypatch) -> None:
    """context_rehydrate is a fail-closed CP-001C stub: no archive reads."""
    from lib.tasks_pkg.agent_context import checkpoint as cp

    stub = fx['rehydrate_stub']
    store = _FakeRawStore([], 1)
    archive = _ArchiveSpy([])
    saves, invalidations, notifies = _patch_seams(monkeypatch, store, archive)
    task = {
        'id': 'task_cp1b_rehydrate', 'convId': 'conv_cp1b_rehydrate',
        'status': 'running', 'aborted': False,
        'config': {'agenticContextMode': 'on'}, 'messages': [],
        '_agenticContextState': 'ACTIVE',
    }
    result = json.loads(cp.rehydrate_tool_result(
        task=task, tool_call_id=stub['tool_call_id'],
        fn_args=copy.deepcopy(stub['args']), round_num=0))
    assert result['status'] == stub['expect']['status']
    assert result['code'] == stub['expect']['code']
    assert store.load_calls <= stub['expect']['store_loads_max']
    assert len(archive.calls) == stub['expect']['archive_calls']
    assert saves == [] and invalidations == []


def _assert_handlers_registered() -> None:
    """Both Context tools resolve through the executor registry, and the
    handlers package imports the agent_context module (production wiring)."""
    import lib.tasks_pkg.handlers.agent_context  # noqa: F401  (registers)
    from lib.tasks_pkg.executor import tool_registry

    assert tool_registry.lookup('context_checkpoint') is not None
    assert tool_registry.lookup('context_rehydrate') is not None
    src = (REPO_ROOT / 'lib' / 'tasks_pkg' / 'handlers' / '__init__.py'
           ).read_text(encoding='utf-8')
    assert 'agent_context' in src


# ══════════════════════════════════════════════════════════
#  CAS-fixture case runner
# ══════════════════════════════════════════════════════════
def _run_cas_case(fx: dict, case: dict, monkeypatch) -> None:
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.manager import _state as mstate

    conv_id = fx['conv_id']
    messages, turn_map = _compose_messages(fx, fx['turns'])
    store = _FakeRawStore(
        fx['raw_messages'], fx['initial_rev'],
        cas_results=case.get('cas_results'),
        error=False,
        miss_append=(fx['queued_user_append']
                     if case.get('reload_mutation') == 'append_queued_user'
                     else None))
    archive = _ArchiveSpy(case.get('archive_returns', fx['archive_id_sequence']))
    saves, invalidations, notifies = _patch_seams(monkeypatch, store, archive)

    task = {
        'id': fx['task_id'],
        'convId': conv_id,
        'status': 'running',
        'aborted': False,
        'config': {'agenticContextMode': 'on'},
        'messages': messages,
        '_compact_messages': messages,
        '_agenticContextState': 'ACTIVE',
    }
    sibling_id = fx['task_id'] + '_sib'
    try:
        with mstate.tasks_lock:
            mstate.tasks[task['id']] = task
            if case.get('sibling'):
                mstate.tasks[sibling_id] = {
                    'id': sibling_id, 'convId': conv_id,
                    'status': 'running', 'aborted': False,
                }
        mstate._record_latest_task(conv_id, task['id'])

        first_result = None
        candidate_id = None
        candidate_snapshot = None
        if not case.get('skip_candidate'):
            first_result = cp.checkpoint_tool_result(
                task=task, tool_call_id=fx['tool_call_id'],
                fn_args=copy.deepcopy(fx['args']), round_num=fx['round_num'])
            parsed = json.loads(first_result)
            assert parsed['status'] == 'ACCEPTED', case['name']
            candidate_id = parsed['checkpoint_id']
            candidate_snapshot = copy.deepcopy(task['_agenticContextCandidate'])
            assert (candidate_snapshot['prompt_span']
                    == fx['expected_prompt_span']), case['name']
            assert (candidate_snapshot['snapshot']['turn_ordinal']
                    == fx['expected_unit_turn_ordinal']), case['name']
            # The pipeline closes the in-flight pair before the next round
            # top: append the checkpoint call's tool result (legal tail
            # growth; the snapshot only pins prefix + candidate segment).
            messages.append({'role': 'tool', 'tool_call_id': fx['tool_call_id'],
                             'name': 'context_checkpoint',
                             'content': first_result})

        # ── Fault injection between candidate creation and apply ──
        if case.get('store_error'):
            store.error = True
        if case.get('identity_mutation') == 'project_path':
            # The task's project identity moved mid-flight: the apply-time
            # scope revalidation must fail closed (PRD §9.1 step 4).
            task['config']['projectPath'] = '/tmp/cp1b-other-project'
        if case.get('prompt_mutation') == 'prefix':
            messages[0]['content'] += ' TAMPERED'
        elif case.get('prompt_mutation') == 'segment':
            messages[4]['content'] += ' TAMPERED'
        if case.get('raw_mutation') == 'unit_content':
            store._raw[fx['expected_unit_raw_span'][0]]['content'] = 'tampered unit'
            store._rev += 1
        elif case.get('raw_mutation') == 'following_user':
            store._raw[4]['content'] = 'tampered following user'
            store._rev += 1

        prompt_before = copy.deepcopy(messages)
        raw_before = copy.deepcopy(store._raw)
        loads_before_apply = store.load_calls

        applied = cp.maybe_apply_context_checkpoint(
            task=task, cfg=task['config'], messages=messages,
            round_num=fx['round_num'] + 1)

        expect = case['expect']
        assert applied == expect['apply_return'], case['name']

        if expect.get('applied'):
            _assert_happy_apply(fx, case, task, store, archive, saves,
                                invalidations, notifies, messages,
                                prompt_before, raw_before, candidate_id,
                                candidate_snapshot, first_result, cp)
            return

        if expect.get('degraded'):
            assert task['_agenticContextState'] == 'DEGRADED', case['name']
            assert (task['_agenticContextDegradedReason']
                    == expect['degraded']), case['name']
            assert task['_agenticContextCandidate'] is None, case['name']
        if expect.get('state_after'):
            assert task['_agenticContextState'] == expect['state_after'], case['name']
        if 'store_loads' in expect:
            assert (store.load_calls - loads_before_apply
                    == expect['store_loads']), case['name']
        if 'archive_calls' in expect:
            assert len(archive.calls) == expect['archive_calls'], case['name']
        if 'cas_calls' in expect:
            assert len(store.cas_calls) == expect['cas_calls'], case['name']
        if 'server_store_saves' in expect:
            assert len(saves) == expect['server_store_saves'], case['name']
        if 'usage_cache_invalidations' in expect:
            assert (len(invalidations)
                    == expect['usage_cache_invalidations']), case['name']
        if 'client_notifies' in expect:
            assert len(notifies) == expect['client_notifies'], case['name']
        if expect.get('prompt_unchanged') or expect.get('prompt_unchanged_by_apply'):
            assert messages == prompt_before, case['name']
        if expect.get('raw_unchanged'):
            assert store._raw == raw_before, case['name']
        if expect.get('no_marker_in_raw'):
            assert not any(fx['marker_field'] in m
                           for m in (store._raw or [])
                           if isinstance(m, dict)), case['name']
        if expect.get('orphan_archive'):
            # The archive row exists but no APPLIED marker links to it, and
            # the fail-closed rehydrate stub can never resurrect it.
            assert len(archive.calls) == 1, case['name']
            assert not store.writes, case['name']

        post = case.get('post_checks')
        if post:
            _assert_degraded_terminal(fx, task, cp, post)
    finally:
        with mstate.tasks_lock:
            mstate.tasks.pop(task['id'], None)
            mstate.tasks.pop(sibling_id, None)
        with mstate._conv_latest_task_lock:
            mstate._conv_latest_task.pop(conv_id, None)


def _assert_happy_apply(fx, case, task, store, archive, saves, invalidations,
                        notifies, messages, prompt_before, raw_before,
                        candidate_id, candidate_snapshot, first_result, cp) -> None:
    expect = case['expect']
    name = case['name']
    marker_field = fx['marker_field']
    unit_start, unit_end = fx['expected_unit_raw_span']
    span_start, span_end = fx['expected_prompt_span']

    assert task['_agenticContextState'] == 'ACTIVE', name
    assert task['_agenticContextCandidate'] is None, name

    # Archive exactly once, BEFORE any CAS attempt, with the frozen trigger.
    assert len(archive.calls) == expect['archive_calls'], name
    archive_call = archive.calls[0]
    assert archive_call['conv_id'] == fx['conv_id'], name
    assert archive_call['kwargs'].get('trigger') == fx['archive_trigger'], name
    assert archive_call['kwargs'].get('emit_event') is False, name
    assert archive_call['messages'] == raw_before[unit_start:unit_end], name
    expected_content_sha = _canonical_sha256(archive_call['messages'])

    assert len(store.cas_calls) == expect['cas_calls'], name
    assert store.cas_calls[0][2] == fx['initial_rev'], name
    if expect['cas_calls'] == 2:
        # The single bounded retry must revalidate against the bumped rev and
        # REUSE the same archive (no second archive row).
        assert store.cas_calls[1][2] == fx['initial_rev'] + 1, name

    written = store.writes[-1]
    # The raw prefix and tail survive; exactly the unit is replaced.
    assert written[:unit_start] == raw_before[:unit_start], name
    marker = written[unit_start]
    tail = written[unit_start + 1:]
    if expect.get('tail_preserved'):
        # A concurrent writer's new tail survived the reload/rebuild retry.
        assert tail[:-1] == raw_before[unit_end:], name
        assert tail[-1] == fx['queued_user_append'], name
    else:
        assert tail == raw_before[unit_end:], name

    marker_meta = marker[marker_field]
    assert sorted(marker_meta) == fx['marker_required_keys'], name
    assert marker_meta['version'] == fx['marker_version'], name
    assert marker_meta['status'] == fx['marker_status'], name
    assert marker_meta['checkpoint_id'] == candidate_id, name
    assert marker_meta['archive_id'] == fx['archive_id_sequence'][0], name
    assert marker_meta['source_task_id'] == fx['task_id'], name
    assert marker_meta['source_round'] == fx['round_num'], name
    assert marker_meta['scope_sha256'] == _expected_scope_sha256(
        fx, fx['conv_id']), name
    assert (candidate_snapshot['scope_sha256']
            == marker_meta['scope_sha256']), name
    assert marker_meta['content_sha256'] == expected_content_sha, name
    # The receipt keeps the agent's structured checkpoint visible in context.
    assert fx['args']['checkpoint']['goal'] in marker['content'], name
    assert candidate_id in marker['content'], name

    # Prompt-side splice happened only after CAS success: the segment
    # collapsed into ONE assistant marker message; prefix and tail untouched.
    reduction = (span_end - span_start) - 1
    assert len(messages) == len(prompt_before) - reduction, name
    assert messages[:span_start] == prompt_before[:span_start], name
    prompt_marker = messages[span_start]
    assert prompt_marker['role'] == 'assistant', name
    assert prompt_marker['content'] == marker['content'], name
    assert (prompt_marker[marker_field]['checkpoint_id']
            == candidate_id), name
    assert messages[span_start + 1:] == prompt_before[span_end:], name

    # Server message store refreshed with the rewritten live list; the
    # usage cache for the conv was invalidated exactly once; connected
    # clients were notified so they refetch the rewritten history.
    assert len(saves) == 1, name
    assert saves[0][0] == fx['conv_id'] and saves[0][1] is messages, name
    assert invalidations == [(fx['conv_id'],)], name
    assert notifies == [fx['conv_id']], name

    if expect.get('replay_after_apply_same_result'):
        # Idempotency survives the apply: the ledger still answers the
        # original tool_call_id with the original ACCEPTED result.
        replay = cp.checkpoint_tool_result(
            task=task, tool_call_id=fx['tool_call_id'],
            fn_args=copy.deepcopy(fx['args']), round_num=fx['round_num'])
        assert replay == first_result, name


def _assert_degraded_terminal(fx, task, cp, post) -> None:
    """DEGRADED is terminal: no re-activation, handler rejects, stub stays."""
    from lib.tasks_pkg.agent_context.activation import (
        maybe_activate_context_tools)

    if post.get('activation_keeps_degraded'):
        base_tools = _base_tool_schema()
        new_tools, has_real, cap = maybe_activate_context_tools(
            task=task, cfg={'agenticContextMode': 'on'}, tool_list=base_tools,
            has_real_tools=True, max_tool_rounds=50,
            model='gpt-4o-mini', messages=task['messages'])
        assert new_tools is base_tools and has_real is True and cap == 50
        assert task['_agenticContextState'] == 'DEGRADED'
    if post.get('handler_rejects'):
        parsed = json.loads(cp.checkpoint_tool_result(
            task=task, tool_call_id='call_after_degraded',
            fn_args=copy.deepcopy(fx['args']), round_num=9))
        assert parsed['status'] == post['handler_rejects']['status']
        assert parsed['code'] == post['handler_rejects']['code']
    if post.get('rehydrate_still_stubbed'):
        parsed = json.loads(cp.rehydrate_tool_result(
            task=task, tool_call_id='call_rh_after_degraded',
            fn_args={'checkpoint_id': 'cp1_any', 'max_tokens': 10,
                     'reason': 'r'}, round_num=9))
        assert parsed['status'] == post['rehydrate_still_stubbed']['status']
        assert parsed['code'] == post['rehydrate_still_stubbed']['code']


def _assert_apply_hook_wiring() -> None:
    """The apply hook runs at the round TOP, before ROUND_START/compaction."""
    src = (REPO_ROOT / 'lib' / 'tasks_pkg' / 'orchestrator' / '_run.py'
           ).read_text(encoding='utf-8')
    i_apply = src.index('maybe_apply_context_checkpoint')
    i_round_start = src.index('EventType.ROUND_START')
    i_compaction = src.index('run_compaction_pipeline(messages, round_num')
    assert i_apply < i_round_start < i_compaction


@pytest.mark.unit
def test_archive_then_cas_applies_marker_atomically(monkeypatch):
    """TEST-001-04: archive→CAS atomicity, bounded retry, DEGRADED matrix."""
    fx = _load(CAS_FIXTURE)
    network_calls, patches = _block_network()
    with patches[0], patches[1], patches[2]:
        for case in fx['cases']:
            _run_cas_case(fx, case, monkeypatch)
        _assert_apply_hook_wiring()
    assert all(count == 0 for count in network_calls.values()), network_calls


@pytest.mark.unit
def test_store_cas_dual_write_mirror(monkeypatch):
    """R2-P2a: a landed rev-CAS mirrors the new array into
    ``conversation_messages`` rows via ``dual_write_conv`` (the
    flag-gated Phase-5 seam) AND commits it — the pool rolls back
    uncommitted work on release (``_pool_put`` → ``rollback()``), so a
    mirror without a second commit never lands. A missed CAS mirrors
    nothing — the row-backed read cutover must never serve the replaced
    unit."""
    import lib.tasks_pkg.agent_context.store as store_mod

    class _FakeCursor:
        def __init__(self, rowcount):
            self.rowcount = rowcount

    class _FakeDb:
        def __init__(self, rowcount, events):
            self.cursor = _FakeCursor(rowcount)
            self.events = events

        def execute(self, sql, params=()):
            self.events.append(('execute', sql, params))
            return self.cursor

        def commit(self):
            self.events.append(('commit',))

        def rollback(self):
            self.events.append(('rollback',))

    events: list = []
    fake_db = _FakeDb(1, events)
    monkeypatch.setattr('lib.database.get_thread_db', lambda _domain: fake_db)
    monkeypatch.setattr('lib.database.json_dumps_pg',
                        lambda m: json.dumps(m, ensure_ascii=False))
    monkeypatch.setattr('lib.conversations.build_search_text', lambda _m: 'st')
    monkeypatch.setattr('lib.conversations.update_conversation_fts',
                        lambda _db, conv_id, _st: events.append(
                            ('fts', conv_id)))
    monkeypatch.setattr(
        'lib.database.messages_rows.dual_write_conv',
        lambda _db, conv_id, messages, now_ms=0: events.append(
            ('dual', conv_id, messages)))

    written = [{'role': 'assistant', 'content': 'marker'}]
    affected = store_mod.cas_rewrite_conversation('conv_dw', written, 41)
    assert affected == 1
    kinds = [event[0] for event in events]
    # CAS write commits FIRST (authoritative); the FTS + row-store mirror
    # follow and are committed TOGETHER before return — nothing is left
    # for the pool's rollback-on-release.
    assert kinds == ['execute', 'commit', 'fts', 'dual', 'commit'], events
    _kind, sql, params = events[0]
    # rev is the CAS token and never appears in SET.
    assert 'rev=?' in sql and params[-1] == 41
    assert 'SET rev' not in sql
    assert ('dual', 'conv_dw', written) in events
    assert ('fts', 'conv_dw') in events
    assert ('rollback',) not in events

    events.clear()
    fake_db = _FakeDb(0, events)
    affected = store_mod.cas_rewrite_conversation('conv_dw', written, 41)
    assert affected == 0
    assert [event[0] for event in events] == ['execute', 'commit'], events


def _make_active_task(fx: dict, messages: list) -> dict:
    return {
        'id': fx['task_id'],
        'convId': fx['conv_id'],
        'status': 'running',
        'aborted': False,
        'config': {'agenticContextMode': 'on'},
        'messages': messages,
        '_compact_messages': messages,
        '_agenticContextState': 'ACTIVE',
    }


def _register_task(fx: dict, task: dict, *extra_ids: str):
    """Register the task (and remember extra ids for cleanup)."""
    from lib.tasks_pkg.manager import _state as mstate
    with mstate.tasks_lock:
        mstate.tasks[task['id']] = task
    mstate._record_latest_task(fx['conv_id'], task['id'])
    return extra_ids


def _cleanup_tasks(fx: dict, *task_ids: str) -> None:
    from lib.tasks_pkg.manager import _state as mstate
    with mstate.tasks_lock:
        for task_id in task_ids:
            mstate.tasks.pop(task_id, None)
    with mstate._conv_latest_task_lock:
        mstate._conv_latest_task.pop(fx['conv_id'], None)


@pytest.mark.unit
def test_single_writer_reproven_after_archive_before_first_cas(monkeypatch):
    """FINDING-001-15 Red: a sibling that goes live DURING the archive call
    voids the single-writer proof captured at apply entry. The proof must be
    re-executed after archive, immediately BEFORE the first CAS — no CAS may
    run, and the task must enter DEGRADED(SINGLE_WRITER_LOST)."""
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.agent_context.activation import (
        DEGRADED_SINGLE_WRITER_LOST)
    from lib.tasks_pkg.manager import _state as mstate

    fx = _load(CAS_FIXTURE)
    conv_id = fx['conv_id']
    sibling_id = fx['task_id'] + '_midarchive_sib'
    messages, _turn_map = _compose_messages(fx, fx['turns'])
    store = _FakeRawStore(fx['raw_messages'], fx['initial_rev'])

    class _SiblingInjectingArchive(_ArchiveSpy):
        def __call__(self, conv_id_arg, messages_arg, summary='', **kwargs):
            # A concurrent non-carrier task goes live mid-archive.
            with mstate.tasks_lock:
                mstate.tasks[sibling_id] = {
                    'id': sibling_id, 'convId': conv_id_arg,
                    'status': 'running', 'aborted': False,
                }
            return super().__call__(
                conv_id_arg, messages_arg, summary, **kwargs)

    archive = _SiblingInjectingArchive(fx['archive_id_sequence'])
    saves, invalidations, notifies = _patch_seams(monkeypatch, store, archive)
    task = _make_active_task(fx, messages)
    try:
        _register_task(fx, task)
        parsed = json.loads(cp.checkpoint_tool_result(
            task=task, tool_call_id=fx['tool_call_id'],
            fn_args=copy.deepcopy(fx['args']), round_num=fx['round_num']))
        assert parsed['status'] == 'ACCEPTED'
        # Pipeline mimic: close the in-flight checkpoint pair before apply.
        messages.append({'role': 'tool', 'tool_call_id': fx['tool_call_id'],
                         'name': 'context_checkpoint', 'content': '{"status":"ACCEPTED"}'})

        prompt_before = copy.deepcopy(messages)
        raw_before = copy.deepcopy(store._raw)
        applied = cp.maybe_apply_context_checkpoint(
            task=task, cfg=task['config'], messages=messages,
            round_num=fx['round_num'] + 1)

        assert applied is False
        assert task['_agenticContextState'] == 'DEGRADED'
        assert (task['_agenticContextDegradedReason']
                == DEGRADED_SINGLE_WRITER_LOST)
        assert task['_agenticContextCandidate'] is None
        # The proof was re-run BEFORE the first CAS: no CAS, no writes, no
        # prompt splice, no server-store/cache/notify side effects.
        assert store.cas_calls == []
        assert store.writes == []
        assert len(archive.calls) == 1  # orphan archive, never rehydrated
        assert messages == prompt_before
        assert store._raw == raw_before
        assert saves == [] and invalidations == [] and notifies == []
    finally:
        _cleanup_tasks(fx, task['id'], sibling_id)


@pytest.mark.unit
def test_single_writer_reproven_after_cas_miss_before_retry_cas(monkeypatch):
    """FINDING-001-15 Red: a sibling that goes live after the FIRST CAS miss
    must block the single permitted retry CAS — reloading and re-verifying
    only the raw mapping is not enough. Expect exactly ONE CAS attempt and
    DEGRADED(SINGLE_WRITER_LOST)."""
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.agent_context.activation import (
        DEGRADED_SINGLE_WRITER_LOST)
    from lib.tasks_pkg.manager import _state as mstate

    fx = _load(CAS_FIXTURE)
    conv_id = fx['conv_id']
    sibling_id = fx['task_id'] + '_midretry_sib'
    messages, _turn_map = _compose_messages(fx, fx['turns'])

    class _SiblingOnMissStore(_FakeRawStore):
        def cas(self, conv_id_arg, messages_arg, expected_rev):
            result = super().cas(conv_id_arg, messages_arg, expected_rev)
            if result == 0:
                # The concurrent writer that won the race also spawned a
                # live sibling task for this conversation.
                with mstate.tasks_lock:
                    mstate.tasks[sibling_id] = {
                        'id': sibling_id, 'convId': conv_id_arg,
                        'status': 'running', 'aborted': False,
                    }
            return result

    store = _SiblingOnMissStore(
        fx['raw_messages'], fx['initial_rev'], cas_results=[0, 1])
    archive = _ArchiveSpy(fx['archive_id_sequence'])
    saves, invalidations, notifies = _patch_seams(monkeypatch, store, archive)
    task = _make_active_task(fx, messages)
    try:
        _register_task(fx, task)
        parsed = json.loads(cp.checkpoint_tool_result(
            task=task, tool_call_id=fx['tool_call_id'],
            fn_args=copy.deepcopy(fx['args']), round_num=fx['round_num']))
        assert parsed['status'] == 'ACCEPTED'
        # Pipeline mimic: close the in-flight checkpoint pair before apply.
        messages.append({'role': 'tool', 'tool_call_id': fx['tool_call_id'],
                         'name': 'context_checkpoint', 'content': '{"status":"ACCEPTED"}'})

        prompt_before = copy.deepcopy(messages)
        raw_before = copy.deepcopy(store._raw)
        applied = cp.maybe_apply_context_checkpoint(
            task=task, cfg=task['config'], messages=messages,
            round_num=fx['round_num'] + 1)

        assert applied is False
        assert task['_agenticContextState'] == 'DEGRADED'
        assert (task['_agenticContextDegradedReason']
                == DEGRADED_SINGLE_WRITER_LOST)
        assert task['_agenticContextCandidate'] is None
        # ONE CAS attempt only: the retry was blocked by the re-proven
        # single-writer check, and the same archive was NOT re-written.
        assert len(store.cas_calls) == 1
        assert store.writes == []
        assert len(archive.calls) == 1
        assert messages == prompt_before
        assert store._raw == raw_before
        assert saves == [] and invalidations == [] and notifies == []
    finally:
        _cleanup_tasks(fx, task['id'], sibling_id)


@pytest.mark.unit
def test_cas_commit_covers_fts_and_dual_write_mirror(monkeypatch):
    """FINDING-001-16 Red: transaction order of a landed rev-CAS. The
    authoritative commit currently runs BEFORE the FTS refresh and the
    flag-gated row mirror, and the mirror writes with ``commit=False`` — so
    the function can return with the mirror still uncommitted (a row-backed
    read would keep serving the replaced unit, and a later row-backed save
    could resurrect it). Required order:

        UPDATE conversations -> commit -> fts -> mirror(DELETE+upsert) -> commit

    A missed CAS must not mirror (and needs no second commit). Drives the
    REAL ``dual_write_conv``/``backfill_conv`` against a recording fake db.
    """
    import lib.database.messages_rows as rows_mod
    import lib.tasks_pkg.agent_context.store as store_mod

    class _FakeCursor:
        def __init__(self, rowcount):
            self.rowcount = rowcount

    class _RecordingDb:
        def __init__(self, rowcount):
            self.cursor = _FakeCursor(rowcount)
            self.events: list = []

        def execute(self, sql, params=()):
            self.events.append(('execute', ' '.join(str(sql).split())))
            return self.cursor

        def commit(self):
            self.events.append(('commit',))

    fake_db = _RecordingDb(1)
    monkeypatch.setattr('lib.database.get_thread_db', lambda _domain: fake_db)
    monkeypatch.setattr('lib.database.json_dumps_pg',
                        lambda m: json.dumps(m, ensure_ascii=False))
    monkeypatch.setattr('lib.conversations.build_search_text', lambda _m: 'st')
    monkeypatch.setattr(
        'lib.conversations.update_conversation_fts',
        lambda _db, conv_id, _st: fake_db.events.append(('fts', conv_id)))
    # The REAL flag-gated mirror: real dual_write_conv -> real backfill_conv
    # (DELETE + upsert, commit=False) -> real SQLAlchemy upsert compile.
    monkeypatch.setattr(rows_mod, 'rows_write_enabled', lambda: True)

    written = [{'role': 'assistant', 'content': 'marker'}]
    affected = store_mod.cas_rewrite_conversation('conv_commit', written, 41)
    assert affected == 1

    kinds = [e[0] for e in fake_db.events]
    mirror_idx = [i for i, e in enumerate(fake_db.events)
                  if e[0] == 'execute' and 'conversation_messages' in e[1]]
    commit_idx = [i for i, k in enumerate(kinds) if k == 'commit']
    fts_idx = kinds.index('fts')
    # The mirror really ran (DELETE + one upsert per message)...
    assert len(mirror_idx) == 1 + len(written), fake_db.events
    # ...AFTER the authoritative commit, and the FTS refresh sits between.
    assert commit_idx, fake_db.events
    assert commit_idx[0] < fts_idx < mirror_idx[0], fake_db.events
    # A post-mirror commit persists the rows before the function returns.
    assert commit_idx[-1] > mirror_idx[-1], (
        'mirror uncommitted on return: %r' % (fake_db.events,))
    assert fake_db.events[-1] == ('commit',), fake_db.events

    # A missed CAS mirrors nothing and needs no second commit.
    fake_db = _RecordingDb(0)
    affected = store_mod.cas_rewrite_conversation('conv_commit', written, 41)
    assert affected == 0
    assert not any('conversation_messages' in e[1]
                   for e in fake_db.events if e[0] == 'execute')
    assert [e[0] for e in fake_db.events] == ['execute', 'commit']


@pytest.mark.unit
def test_concurrent_checkpoint_calls_keep_single_candidate(monkeypatch):
    """R1-P1: parallel context_checkpoint calls (the registry dispatches
    non-write tools onto the pipeline's PARALLEL pool) must not both win
    the single pending-candidate slot.

    A barrier inside the store seam synchronizes both worker threads so
    that — without synchronization in the tool body — both pass the
    candidate-None check, both build a candidate and both return
    ACCEPTED (the exact race the stop-gate review reproduced). With the
    guard, exactly one call ACCEPTs and the other DEFERs
    CANDIDATE_PENDING.
    """
    import threading

    from lib.tasks_pkg.agent_context import checkpoint as cp

    fx = _load(CONTRACT_FIXTURE)
    defaults = fx['defaults']
    case = next(c for c in fx['cases'] if c['name'] == 'accept_largest_segment')
    messages, _turn_map = _compose_messages(fx, case['turns'])
    raw = copy.deepcopy(fx['raw_library'][case['raw']])

    barrier = threading.Barrier(2, timeout=1.0)

    class _BarrierStore(_FakeRawStore):
        def load(self, conv_id):
            self.load_calls += 1
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return copy.deepcopy(self._raw), self._rev

    store = _BarrierStore(raw, 41)
    archive = _ArchiveSpy([9001])
    _patch_seams(monkeypatch, store, archive)
    task = {
        'id': defaults['task_id'],
        'convId': defaults['conv_id'],
        'status': 'running',
        'aborted': False,
        'config': {'agenticContextMode': 'on'},
        'messages': messages,
        '_compact_messages': messages,
        '_agenticContextState': 'ACTIVE',
    }

    outcomes: dict = {}

    def _call(name: str, tool_call_id: str) -> None:
        outcomes[name] = cp.checkpoint_tool_result(
            task=task, tool_call_id=tool_call_id,
            fn_args=copy.deepcopy(defaults['valid_args']),
            round_num=defaults['round_num'])

    threads = [
        threading.Thread(target=_call, args=('a', 'call_conc_a')),
        threading.Thread(target=_call, args=('b', 'call_conc_b')),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads), \
        'checkpoint calls deadlocked'

    results = [json.loads(outcomes['a']), json.loads(outcomes['b'])]
    statuses = sorted(r['status'] for r in results)
    assert statuses == ['ACCEPTED', 'DEFERRED'], results
    deferred = next(r for r in results if r['status'] == 'DEFERRED')
    assert deferred['code'] == 'CANDIDATE_PENDING', results
    # Exactly one live candidate, and both tool_call_ids keep their own
    # deterministic ledger result.
    assert task.get('_agenticContextCandidate') is not None
    ledger = task.get('_agenticContextCheckpointCalls') or {}
    assert len(ledger) == 2
    accepted = next(r for r in results if r['status'] == 'ACCEPTED')
    assert (task['_agenticContextCandidate']['checkpoint_id']
            == accepted['checkpoint_id'])


@pytest.mark.unit
def test_apply_fails_closed_on_unclosed_tool_pair(monkeypatch):
    """R5-P1: PRD §7 condition 4 — the single-writer proof at EVERY history
    rewrite includes "no unclosed tool_call/tool_result" (the activation
    proof's ``_has_unclosed_tool_pair``). Tail growth between candidate and
    apply is legal, but a tail carrying an unclosed call must block the
    CAS entirely (no archive, no splice) and enter
    DEGRADED(SINGLE_WRITER_LOST)."""
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.agent_context.activation import (
        DEGRADED_SINGLE_WRITER_LOST)

    fx = _load(CAS_FIXTURE)
    messages, _turn_map = _compose_messages(fx, fx['turns'])
    store = _FakeRawStore(fx['raw_messages'], fx['initial_rev'])
    archive = _ArchiveSpy(fx['archive_id_sequence'])
    saves, invalidations, notifies = _patch_seams(monkeypatch, store, archive)
    task = _make_active_task(fx, messages)
    try:
        _register_task(fx, task)
        parsed = json.loads(cp.checkpoint_tool_result(
            task=task, tool_call_id=fx['tool_call_id'],
            fn_args=copy.deepcopy(fx['args']), round_num=fx['round_num']))
        assert parsed['status'] == 'ACCEPTED'
        # Close the in-flight checkpoint pair (pipeline mimic)...
        messages.append({'role': 'tool', 'tool_call_id': fx['tool_call_id'],
                         'name': 'context_checkpoint',
                         'content': '{"status":"ACCEPTED"}'})
        # ...then land an ANOMALOUS unclosed call in the legal tail (e.g. a
        # tool-timeout circuit break skipped remaining results).
        messages.append({'role': 'assistant', 'tool_calls': [{
            'id': 'call_unclosed_1', 'type': 'function',
            'function': {'name': 'bash', 'arguments': '{}'}}]})
        prompt_before = copy.deepcopy(messages)
        raw_before = copy.deepcopy(store._raw)

        applied = cp.maybe_apply_context_checkpoint(
            task=task, cfg=task['config'], messages=messages,
            round_num=fx['round_num'] + 1)

        assert applied is False
        assert task['_agenticContextState'] == 'DEGRADED'
        assert (task['_agenticContextDegradedReason']
                == DEGRADED_SINGLE_WRITER_LOST)
        assert task['_agenticContextCandidate'] is None
        assert len(archive.calls) == 0
        assert store.cas_calls == []
        assert store.writes == []
        assert messages == prompt_before
        assert store._raw == raw_before
        assert saves == [] and invalidations == [] and notifies == []
    finally:
        _cleanup_tasks(fx, task['id'])


@pytest.mark.unit
def test_candidate_creation_store_error_degrades(monkeypatch):
    """R5-P2: PRD §11 — an unclassified Handler exception (here: the raw
    store raising inside candidate creation) is terminal —
    REJECTED(STATE_DEGRADED) + DEGRADED(APPLY_ERROR) — never disguised as
    a routine DEFERRED(NO_ELIGIBLE_SEGMENT) while staying ACTIVE."""
    from lib.tasks_pkg.agent_context import checkpoint as cp

    fx = _load(CONTRACT_FIXTURE)
    defaults = fx['defaults']
    case = next(c for c in fx['cases'] if c['name'] == 'accept_largest_segment')
    messages, _turn_map = _compose_messages(fx, case['turns'])
    raw = copy.deepcopy(fx['raw_library'][case['raw']])
    store = _FakeRawStore(raw, 41, error=True)
    archive = _ArchiveSpy([9001])
    _patch_seams(monkeypatch, store, archive)
    task = {
        'id': defaults['task_id'],
        'convId': defaults['conv_id'],
        'status': 'running',
        'aborted': False,
        'config': {'agenticContextMode': 'on'},
        'messages': messages,
        '_compact_messages': messages,
        '_agenticContextState': 'ACTIVE',
    }

    result = json.loads(cp.checkpoint_tool_result(
        task=task, tool_call_id='call_err_1',
        fn_args=copy.deepcopy(defaults['valid_args']),
        round_num=defaults['round_num']))

    assert result['status'] == 'REJECTED'
    assert result['code'] == 'STATE_DEGRADED'
    assert task['_agenticContextState'] == 'DEGRADED'
    assert task['_agenticContextDegradedReason'] == 'APPLY_ERROR'
    assert task['_agenticContextCandidate'] is None
    assert len(archive.calls) == 0
