"""TASK-001 CP-001D: Langfuse thin adapter — TEST-001-07 / TEST-001-08.

Drives the frozen ``emit_task_trace(task) -> None`` seam (never raises,
task-local idempotent, bounded flush) and the payload contract:

- TEST-001-07: N apiRounds -> N generations in order, retry/reactive/fallback
  tags preserved, provider/model/round carried, Token integers exact, and
  the ALREADY-PERSISTED ToFu ``round.cost`` snapshot exported unchanged
  (numeric fields AND an RFC 8785 canonical string from that same object);
  compaction is a separate span and never re-added to generation totals.
- TEST-001-08: the full serialized payload (not just attribute keys) contains
  no canary from any forbidden source; SDK-missing / init / emit / flush
  failures never raise and never mutate the task; a blocking flush cannot
  hold the task beyond the frozen bound.
- CP-001D rework findings: the production ``_dispatch`` must really submit
  observations through a faithful fake Langfuse/OTel SDK seam (isolated
  module-private ``TracerProvider`` passed explicitly to the client, one
  generation per apiRounds, one observation per span, one ``flush``);
  concurrent terminal emits for one task must claim atomically so exactly
  one dispatch wins; timed-out dispatch workers must be capped so a hung
  SDK cannot accumulate unbounded threads.

The fake capture seam is the module-private ``_dispatch``: most tests
replace it to capture the payload, to raise, or to block. The SDK-wiring
and concurrency tests instead install a faithful fake ``langfuse`` /
``opentelemetry.sdk.trace`` module pair into ``sys.modules`` and let the
production ``_dispatch`` import and submission path run unpatched.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest


FIXTURE_DIR = Path(__file__).parent / 'fixtures'
USAGE_FIXTURE = FIXTURE_DIR / 'usage-mapping-v1.json'
CANARY_FIXTURE = FIXTURE_DIR / 'otlp-canary-v1.json'

#: Frozen Langfuse 4.14.2 ``get_common_release_envs()`` list (client reads
#: LANGFUSE_RELEASE first, then the first present CI release env).
_CI_RELEASE_ENVS = ('RENDER_GIT_COMMIT', 'CI_COMMIT_SHA', 'CIRCLE_SHA1',
                    'SOURCE_VERSION', 'TRAVIS_COMMIT', 'GIT_COMMIT',
                    'GITHUB_SHA', 'BITBUCKET_COMMIT', 'BUILD_SOURCEVERSION',
                    'DRONE_COMMIT_SHA')


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _fresh_task(fx: dict) -> dict:
    return copy.deepcopy(fx['task'])


@pytest.mark.unit
def test_exported_cost_is_the_persisted_snapshot_not_a_second_truth(
        monkeypatch):
    """FINDING-CP001D-05 (P1): the Langfuse export must be the SAME ToFu
    cost snapshot the durable layer persisted — never a recomputed second
    truth. The fixture's ``round.cost`` stands in for the persisted
    snapshot (what ``_sync`` / ``_finalize`` stamp before durability); the
    adapter must export that snapshot unchanged (canonical from the SAME
    object) and omit cost entirely when no snapshot exists (fail closed).
    """
    from lib.telemetry_export.canonical_json import canonical_json_bytes
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    task = _fresh_task(fx)

    captured: list[dict] = []
    monkeypatch.setattr(langfuse_adapter, '_dispatch', captured.append)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)

    langfuse_adapter.emit_task_trace(task)
    assert len(captured) == 1
    payload = captured[0]

    rounds = task['apiRounds']
    generations = payload['generations']
    assert len(generations) == len(rounds), \
        'N apiRounds -> N generations'
    for i, (gen, round_) in enumerate(zip(generations, rounds)):
        snapshot = round_.get('cost')
        if isinstance(snapshot, dict) and snapshot:
            assert gen.get('cost') is not None, \
                f'round {i}: the persisted snapshot must be exported'
            # The canonical must come from the SAME snapshot object — any
            # recompute produces a different (second) cost truth.
            assert gen['cost']['canonical'] == \
                canonical_json_bytes(snapshot).decode('utf-8'), \
                f'round {i}: export must be the persisted snapshot, not ' \
                'a recomputed second truth'
            assert gen['cost']['costCny'] == snapshot.get('costCny')
            assert gen['cost']['costUsd'] == snapshot.get('costUsd')
        else:
            # Fail closed: no snapshot -> no cost at all.
            assert 'cost' not in gen, \
                f'round {i}: missing snapshot must omit cost (fail closed)'


@pytest.mark.unit
def test_no_conversation_finalize_prices_once_and_reuses_snapshot(
        monkeypatch):
    """FINDING-CP001D-06: on a NO-conversation path (inline-message task,
    which skips the regular conversation sync) the finalizer prices the
    rounds EXACTLY ONCE with the ACTUAL dispatch identity; a second call
    never reprices (existing snapshots are never overwritten); and the
    Langfuse canonical comes from that same snapshot.
    """
    import lib.cost as lib_cost

    from lib.tasks_pkg.orchestrator._finalize import _stamp_done_event_costs
    from lib.telemetry_export.canonical_json import canonical_json_bytes
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    task = _fresh_task(fx)
    task['_inline_messages'] = True  # no-conversation path
    # A freshly finalized inline task has NO snapshots yet — the finalizer
    # prices each round exactly once.
    for rd in task['apiRounds']:
        rd.pop('cost', None)

    calls: list = []
    real_compute_cost = lib_cost.compute_cost

    def _counting_cost(*args, **kwargs):
        calls.append(1)
        return real_compute_cost(*args, **kwargs)

    monkeypatch.setattr(lib_cost, 'compute_cost', _counting_cost)

    done_evt = {
        'model': task.get('model'),
        'usage': {'prompt_tokens': 100, 'completion_tokens': 5,
                  'total_tokens': 105},
        'apiRounds': task.get('apiRounds'),
    }
    _stamp_done_event_costs(done_evt, task)
    assert len(calls) == 11, \
        'the finalizer must price each round once (10 rounds + msg), ' \
        f'got {len(calls)}'
    r7 = next(rd for rd in task['apiRounds'] if rd.get('round') == 7)
    assert r7['cost']['costCny'] == 0.0008, \
        'the finalizer must price with the ACTUAL dispatch identity'
    assert done_evt['apiRounds'][6]['cost'] == r7['cost'], \
        'done-event and task share the SAME snapshot object'
    calls_before = len(calls)
    _stamp_done_event_costs(done_evt, task)
    assert len(calls) == calls_before, \
        'existing snapshots must never be repriced (no second truth)'

    # Langfuse export is that SAME snapshot.
    captured: list[dict] = []
    monkeypatch.setattr(langfuse_adapter, '_dispatch', captured.append)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)
    langfuse_adapter.emit_task_trace(task)
    assert len(captured) == 1
    payload = captured[0]
    gen_r7 = next(g for g in payload['generations'] if g['round'] == 7)
    assert gen_r7['cost']['canonical'] == \
        canonical_json_bytes(r7['cost']).decode('utf-8'), \
        'the Langfuse canonical must come from the finalizer snapshot'


@pytest.mark.unit
def test_committed_message_is_single_cost_truth_across_real_paths(
        monkeypatch):
    """FINDING-CP001D-06 (P1): the committed message is the ONLY cost
    authority on the conversation path. FINDING-CP001D-07: the test must
    NOT false-green — fixture cost snapshots are removed BEFORE the real
    sync (so the sync must really price N rounds + 1 message), the
    exchange-rate patch targets the binding ``lib.cost`` actually uses,
    and the compute-call count is asserted after BOTH finalizer calls.
    """
    import time
    import uuid

    import lib.cost as lib_cost
    from lib.database import DOMAIN_CHAT, get_thread_db
    from lib.tasks_pkg.manager._persist import build_result_meta
    from lib.tasks_pkg.manager._sync import _sync_result_to_conversation
    from lib.tasks_pkg.orchestrator._finalize import _stamp_done_event_costs
    from lib.telemetry_export.canonical_json import canonical_json_bytes
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    task = _fresh_task(fx)
    task['convId'] = f'conv_cp1d06_{uuid.uuid4().hex[:10]}'
    task['content'] = 'cp1d06 sync content'
    task['_initial_msg_count'] = 1
    # FINDING-CP001D-07: the fixture carries cost snapshots — remove them so
    # the real sync MUST price every round itself (no false green).
    task.pop('cost', None)
    for rd in task['apiRounds']:
        rd.pop('cost', None)

    # Seed a real conversation row (session-scoped fresh SQLite from
    # conftest) so the REAL sync path can commit.
    db = get_thread_db(DOMAIN_CHAT)
    _now = int(time.time() * 1000)
    try:
        db.execute(
            'INSERT INTO users (id, username, display_name, created_at, '
            'updated_at) VALUES (?, ?, ?, ?, ?)',
            (1, 'cp1d06-user', 'cp1d06', _now, _now))
    except Exception:
        db.rollback()  # user already present from another test
    db.execute(
        'INSERT INTO conversations (id, user_id, title, messages, '
        'created_at, updated_at, settings, msg_count, search_text, rev) '
        'VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)',
        (task['convId'], 'cp1d06',
         json.dumps([{'role': 'user', 'content': 'hi'},
                     {'role': 'assistant', 'content': '',
                      'status': 'streaming'}]),
         _now, _now, '{}', 2, '', 0))
    db.commit()

    # Track every compute_cost call across BOTH real paths.
    calls: list = []
    real_compute_cost = lib_cost.compute_cost

    def _counting_cost(*args, **kwargs):
        calls.append(1)
        return real_compute_cost(*args, **kwargs)

    monkeypatch.setattr(lib_cost, 'compute_cost', _counting_cost)

    # REAL durable path: build_result_meta + _sync_result_to_conversation.
    meta = build_result_meta(task)
    _sync_result_to_conversation(task, meta)
    committed = task.get('_committedMsg')
    assert committed is not None, \
        'a successful sync must stamp task._committedMsg'
    # With the fixture costs removed, the sync must price exactly
    # len(apiRounds) rounds + the message-level usage.
    assert len(calls) == len(task['apiRounds']) + 1, \
        'the real sync must price each round once plus the message, ' \
        f'got {len(calls)} calls'
    calls_after_sync = len(calls)
    committed_r7 = next(rd for rd in committed['apiRounds']
                        if rd.get('round') == 7)
    assert committed_r7['cost']['costCny'] == 0.0008, \
        'the committed message must carry the ACTUAL dispatch identity cost'
    # Every committed AND every task round carries a cost, and the reflow
    # must hand over the SAME objects (strict identity, not equality).
    committed_rounds = committed['apiRounds']
    task_rounds = task['apiRounds']
    assert len(committed_rounds) == len(task_rounds)
    for _crd, _trd in zip(committed_rounds, task_rounds):
        assert isinstance(_crd.get('cost'), dict) and _crd['cost'], \
            f'committed round {_crd.get("round")} must carry a cost'
        assert isinstance(_trd.get('cost'), dict) and _trd['cost'], \
            f'task round {_trd.get("round")} must carry a cost (reflow)'
        assert _crd['cost'] is _trd['cost'], \
            'task round cost must be the SAME object as the committed one'
    assert isinstance(task.get('cost'), dict), \
        'the message-level cost must reflow onto the task'
    assert task['cost'] is committed['cost'], \
        'task.cost must be the SAME object as the committed message cost'

    # Live exchange-rate change AFTER the durable commit. FINDING-CP001D-07:
    # patch the binding lib.cost actually uses (it imported get_pricing_data
    # into its own namespace), not lib.pricing.
    monkeypatch.setattr(lib_cost, 'get_pricing_data',
                        lambda: {'usdToCny': 99.0})
    # Prove a fresh calculation WOULD differ under the new rate.
    _u7 = {'prompt_tokens': 500, 'completion_tokens': 60,
           'total_tokens': 560}
    _recomputed = real_compute_cost(_u7, model_id='gpt-4o-mini',
                                    provider_id='openai')
    assert _recomputed is not None
    assert _recomputed['costCny'] != committed_r7['cost']['costCny'], \
        'the patched rate must actually change a fresh calculation ' \
        f'({_recomputed["costCny"]} vs {committed_r7["cost"]["costCny"]})'

    # REAL finalizer cost path on the SAME task/done-event objects.
    done_evt = {'model': task.get('model'), 'apiRounds': task.get('apiRounds')}
    _stamp_done_event_costs(done_evt, task)
    assert len(calls) == calls_after_sync, \
        'the conversation path must NEVER call compute_cost again ' \
        f'(got {len(calls) - calls_after_sync} extra calls)'

    # task.apiRounds and the done event reuse the committed snapshot.
    task_r7 = next(rd for rd in task['apiRounds'] if rd.get('round') == 7)
    assert task_r7['cost']['costCny'] == 0.0008, \
        'task.apiRounds must reuse the committed snapshot (reflow)'
    assert done_evt['apiRounds'][6]['cost'] == task_r7['cost'], \
        'the done event must share the committed snapshot'
    # The done event's message-level cost reuses the committed one too, and
    # the SECOND finalizer call (now with usage present) must still not
    # reprice anything.
    done_evt['usage'] = task.get('usage')
    _stamp_done_event_costs(done_evt, task)
    assert len(calls) == calls_after_sync, \
        'the second finalizer call must not reprice either ' \
        f'(got {len(calls) - calls_after_sync} extra calls)'
    assert done_evt.get('cost') == task.get('cost') == committed.get('cost'), \
        'the done event must reuse the committed message-level cost ' \
        '(no second pricing)'

    # Langfuse canonical comes from that SAME committed snapshot.
    captured: list[dict] = []
    monkeypatch.setattr(langfuse_adapter, '_dispatch', captured.append)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)
    langfuse_adapter.emit_task_trace(task)
    assert len(captured) == 1
    payload = captured[0]
    gen_r7 = next(g for g in payload['generations'] if g['round'] == 7)
    assert gen_r7['cost']['canonical'] == \
        canonical_json_bytes(committed_r7['cost']).decode('utf-8'), \
        'the Langfuse canonical must come from the committed snapshot'


@pytest.mark.unit
def test_api_round_generation_and_tofu_cost_mapping(monkeypatch):
    """TEST-001-07 / AC-001-07: exact per-apiRound generation + cost mapping.

    The adapter must turn each apiRounds element into exactly one generation
    in the same order, carrying round/tag/model/provider, exact Token
    integers (OpenAI prompt-total and Anthropic uncached+cache-creation+
    cache-read conventions), and the ALREADY-PERSISTED ToFu ``round.cost``
    snapshot as numeric fields plus an RFC 8785 canonical string from that
    same object — the adapter never calls ``lib.cost.compute_cost`` and a
    round without a snapshot carries no cost at all (fail closed).
    compactionUsage is a separate span; generation totals never add it in.
    Emission is task-local idempotent.
    """
    from lib.telemetry_export.canonical_json import canonical_json_bytes
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    task = _fresh_task(fx)
    expected = fx['expected']

    captured: list[dict] = []
    monkeypatch.setattr(langfuse_adapter, '_dispatch', captured.append)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)

    langfuse_adapter.emit_task_trace(task)
    assert len(captured) == 1, 'exactly one payload per task'
    payload = captured[0]

    generations = payload['generations']
    assert len(generations) == expected['generation_count']
    assert [g['round'] for g in generations] == expected['rounds']
    assert [g['tag'] for g in generations] == expected['tags']
    assert [g['model'] for g in generations] == expected['models']
    assert [g['provider'] for g in generations] == expected['providers']

    rounds = fx['task']['apiRounds']
    for i, gen in enumerate(generations):
        tokens = gen['tokens']
        assert tokens['totalInput'] == expected['total_inputs'][i]
        assert tokens['cacheRead'] == expected['cache_reads'][i]
        assert tokens['cacheWrite'] == expected['cache_writes'][i]
        assert tokens['reasoning'] == expected['reasonings'][i]
        assert all(isinstance(v, int) for v in tokens.values()), \
            f'round {i}: Token values must be exact integers'
        snapshot = rounds[i].get('cost')
        exp_canonical = (expected['cost_canonicals'][i]
                         if i < len(expected['cost_canonicals']) else None)
        if exp_canonical is not None:
            # The exported cost IS the persisted ToFu snapshot: the frozen
            # canonical must match and come from that same object.
            assert isinstance(snapshot, dict) and snapshot, \
                f'round {i}: a frozen canonical requires a snapshot'
            assert gen['cost']['canonical'] == exp_canonical
            assert gen['cost']['canonical'] == \
                canonical_json_bytes(snapshot).decode('utf-8'), \
                f'round {i}: export must be the persisted snapshot'
            assert gen['cost']['costCny'] == snapshot['costCny']
            assert gen['cost']['costUsd'] == snapshot['costUsd']
        else:
            # Fail closed: no persisted snapshot -> no cost at all — the
            # adapter must never create a second cost truth.
            assert 'cost' not in gen, \
                f'round {i}: missing snapshot must omit cost (fail closed)'

    # compactionUsage is an independent span, never folded into generations.
    spans = payload['spans']
    comp = next(s for s in spans if s['kind'] == 'compaction')
    assert comp == expected['compaction_span']
    gen_input_total = sum(g['tokens']['totalInput'] for g in generations)
    assert gen_input_total != (task.get('usage') or {}).get('prompt_tokens', 0), \
        'generation totals must not include the already-folded compaction'
    # Frozen aggregate: sum(apiRound generation totalInput) + compaction
    # totalInput must equal the fixture's frozen total exactly — the folded
    # task.usage is never added on top.
    assert gen_input_total + comp['tokens']['totalInput'] == \
        expected['total_input_sum_frozen'], \
        'generation + compaction Token totals must match the frozen sum'

    # Context ledger spans export only counts/status/enum reasons.
    for kind, count in expected['context_spans'].items():
        span = next(s for s in spans if s['kind'] == kind)
        assert span['count'] == count, kind

    assert payload['task']['mode'] == expected['task_mode']
    assert payload['task']['agenticState'] == 'ACTIVE'

    # The ACTUAL dispatch identity (usage._dispatch) wins over the
    # requested/round/task fields: the requested alias 'gpt-4o' and the
    # task-level provider 'openai' must NOT mask the real served slot.
    assert generations[6]['model'] == 'gpt-4o-mini', \
        'usage._dispatch.model must override the requested alias'
    assert generations[6]['provider'] == 'openai'
    assert generations[7]['model'] == 'claude-sonnet-4-5', \
        'usage._dispatch.model must override the round model'
    assert generations[7]['provider'] == 'anthropic', \
        'usage._dispatch.provider_id must override the task provider'
    # Round 9 has NO round-level identity: the requested side falls back to
    # the task-level fields, and the dispatch identity still wins over both.
    assert generations[8]['model'] == 'claude-sonnet-4-5', \
        'usage._dispatch.model must override the task-level fallback'
    assert generations[8]['provider'] == 'anthropic', \
        'usage._dispatch.provider_id must override the task-level fallback'
    # Only model/provider_id are read from _dispatch — never key, key_tail,
    # latency, attempt, 429_retries or mode.
    for gen in generations:
        assert set(gen.keys()) <= {
            'round', 'tag', 'model', 'provider', 'tokens', 'cost'}, \
            f'generation carries a forbidden field: {sorted(gen)}'

    # Idempotent: a second terminal persist must not duplicate generations.
    langfuse_adapter.emit_task_trace(task)
    assert len(captured) == 1, 'repeat emit must be a no-op (task-local)'


@pytest.mark.unit
def test_full_otlp_payload_privacy_and_fail_open(monkeypatch):
    """TEST-001-08 / AC-001-08: no canary in the full payload; fail-open.

    Canaries planted in prompt/reply/thinking/tool-result/source/archive/
    absolute-path/credential/error sources must be absent from the
    SERIALIZED complete payload. SDK missing, dispatch raising, payload
    building raising and a blocking flush must never raise and never mutate
    the task dict; the master flag off means no payload at all.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(CANARY_FIXTURE)
    task = _fresh_task(fx)
    canaries = fx['canaries']

    captured: list[dict] = []
    real_dispatch = langfuse_adapter._dispatch
    monkeypatch.setattr(langfuse_adapter, '_dispatch', captured.append)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)

    before = copy.deepcopy(task)
    langfuse_adapter.emit_task_trace(task)
    assert len(captured) == 1
    payload = captured[0]

    serialized = json.dumps(payload, ensure_ascii=False)
    for canary in canaries:
        assert canary not in serialized, f'canary leaked into payload: {canary}'

    # Emission must not rewrite or strip the task's own payload sources.
    for key, value in before.items():
        if key == langfuse_adapter.EMITTED_FIELD:
            continue
        assert task.get(key) == value, f'emit mutated task field {key}'

    # ── Fail-open matrix (fresh task per scenario) ────────────────────────
    # 1. Real path with NO Langfuse SDK installed: the UNPATCHED _dispatch
    #    must fail open — no raise, no payload, task unchanged (the claimed
    #    marker excepted). The module slot is pinned to None so the
    #    ImportError branch is taken even on hosts where the SDK is present.
    monkeypatch.setattr(langfuse_adapter, '_dispatch', real_dispatch)
    monkeypatch.setenv('LANGFUSE_BASE_URL', 'http://127.0.0.1:3000')
    monkeypatch.setenv('LANGFUSE_PUBLIC_KEY', 'pk-test-0000000000000000')
    monkeypatch.setenv('LANGFUSE_SECRET_KEY', 'sk-test-0000000000000000')
    monkeypatch.setitem(sys.modules, 'langfuse', None)
    fresh = _fresh_task(fx)
    before_sdk = copy.deepcopy(fresh)
    assert langfuse_adapter.emit_task_trace(fresh) is None
    for key, value in before_sdk.items():
        if key == langfuse_adapter.EMITTED_FIELD:
            continue
        assert fresh.get(key) == value, f'emit mutated task field {key}'

    # 2. Dispatch raises: telemetry dropped, task untouched.
    def _boom(_payload):
        raise RuntimeError('simulated SDK emit failure')

    monkeypatch.setattr(langfuse_adapter, '_dispatch', _boom)
    fresh = _fresh_task(fx)
    langfuse_adapter.emit_task_trace(fresh)
    assert fresh['status'] == 'done'

    # 3. Payload builder raises: still fail-open.
    def _build_boom(_task):
        raise RuntimeError('simulated builder failure')

    monkeypatch.setattr(langfuse_adapter, '_build_trace_payload', _build_boom)
    fresh = _fresh_task(fx)
    langfuse_adapter.emit_task_trace(fresh)
    assert fresh['finishReason'] == 'finished'

    # 4. Blocking flush: bounded wait, never holds the task.
    def _block(_payload):
        time.sleep(0.3)

    monkeypatch.setattr(langfuse_adapter, '_dispatch', _block)
    monkeypatch.setattr(langfuse_adapter, '_FLUSH_TIMEOUT_SECONDS', 0.05)
    fresh = _fresh_task(fx)
    started = time.monotonic()
    langfuse_adapter.emit_task_trace(fresh)
    elapsed = time.monotonic() - started
    assert elapsed < 0.3, f'blocking flush held the task {elapsed:.3f}s'

    # 5. Master flag off (default): nothing is built or dispatched.
    monkeypatch.setattr(langfuse_adapter, '_dispatch', captured.append)
    monkeypatch.delenv('LANGFUSE_ENABLED', raising=False)
    captured.clear()
    fresh = _fresh_task(fx)
    langfuse_adapter.emit_task_trace(fresh)
    assert captured == [], 'master flag off must produce no payload'


def _install_fake_sdk(monkeypatch, langfuse_cls, tracer_provider_cls,
                      resource_cls=None, with_config: bool = True):
    """Install a faithful fake ``langfuse`` / ``opentelemetry.sdk`` module
    pair so the production ``_dispatch`` import path runs unpatched.

    The fake mirrors the frozen Langfuse SDK v4 surface the adapter uses:
    ``Langfuse(tracer_provider=..., public_key=..., secret_key=...,
    base_url=...)``, ``start_observation(name, as_type='span', ...)``
    returning an observation with ``end()``, and ``flush()``. The fake OTel
    side provides ``TracerProvider`` AND ``opentelemetry.sdk.resources``.
    ``Resource`` is SDK-faithful: it may only be constructed directly with
    a dict (never ``Resource.create``, which merges environment detectors
    into the exported envelope). With ``with_config=True`` (default) a
    loopback-only client configuration is pinned; pass
    ``with_config=False`` to exercise the fail-open config gate.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    def _forbidden_set_tracer_provider(*args, **kwargs):
        raise AssertionError('set_tracer_provider must never be called')

    if resource_cls is None:
        resource_cls = _FaithfulResource
    langfuse_mod = types.ModuleType('langfuse')
    langfuse_mod.Langfuse = langfuse_cls
    otel_sdk_mod = types.ModuleType('opentelemetry.sdk')
    otel_sdk_mod.__path__ = []
    otel_trace_mod = types.ModuleType('opentelemetry.sdk.trace')
    otel_trace_mod.TracerProvider = tracer_provider_cls
    otel_resources_mod = types.ModuleType('opentelemetry.sdk.resources')
    otel_resources_mod.Resource = resource_cls
    # A fake ``opentelemetry.trace`` too: the global-provider guard must
    # work even on hosts without the opentelemetry package (no real import
    # ever happens).
    otel_trace_api_mod = types.ModuleType('opentelemetry.trace')
    otel_trace_api_mod.set_tracer_provider = _forbidden_set_tracer_provider
    monkeypatch.setitem(sys.modules, 'langfuse', langfuse_mod)
    monkeypatch.setitem(sys.modules, 'opentelemetry.sdk', otel_sdk_mod)
    monkeypatch.setitem(sys.modules, 'opentelemetry.sdk.trace', otel_trace_mod)
    monkeypatch.setitem(sys.modules, 'opentelemetry.sdk.resources',
                        otel_resources_mod)
    monkeypatch.setitem(sys.modules, 'opentelemetry.trace', otel_trace_api_mod)
    monkeypatch.setattr(langfuse_adapter, '_tracer_provider', None,
                        raising=False)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)
    if with_config:
        monkeypatch.setenv('LANGFUSE_BASE_URL', 'http://127.0.0.1:3000')
        monkeypatch.setenv('LANGFUSE_PUBLIC_KEY', 'pk-test-0000000000000000')
        monkeypatch.setenv('LANGFUSE_SECRET_KEY', 'sk-test-0000000000000000')


class _FaithfulResource:
    """SDK-faithful ``opentelemetry.sdk.resources.Resource``.

    The real SDK's ``Resource.create`` merges environment detectors
    (``OTEL_RESOURCE_ATTRIBUTES`` / ``OTEL_SERVICE_NAME``) into the
    exported envelope — exactly what AC-001-08 forbids. The adapter must
    therefore construct ``Resource(dict(...))`` directly; a call to
    ``create`` fails hard so any implementation that merges env-detector
    defaults surfaces in the test instead of silently passing.
    """

    def __init__(self, attributes):
        self.attributes = dict(attributes)

    @classmethod
    def create(cls, *args, **kwargs):
        raise AssertionError(
            'Resource.create must never be called (it merges environment '
            'detectors into the exported envelope)')


@pytest.mark.unit
def test_dispatch_submits_generations_and_spans_via_faithful_sdk(monkeypatch):
    """CP-001D finding 1 (P1): SDK-present path must really emit.

    With a faithful fake SDK installed, the production ``_dispatch`` must
    create ONE module-private isolated ``TracerProvider`` and pass it
    explicitly to the client, submit exactly N generation observations plus
    one observation per ledger span (all ended), call ``flush`` exactly
    once, never touch the global tracer provider, and keep every canary out
    of the complete serialized SDK argument payload.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(CANARY_FIXTURE)
    task = _fresh_task(fx)
    expected = langfuse_adapter._build_trace_payload(task)
    assert expected is not None

    observations: list = []
    flush_calls: list = []

    class FakeObservation:
        _next_id = 1

        def __init__(self, client, name, **kwargs):
            self.client = client
            self.name = name
            # Faithful to the frozen SDK v4: start_observation defaults to
            # as_type='span', and trace_context carries the parent link.
            self.as_type = kwargs.get('as_type', 'span')
            if self.as_type != 'generation':
                # Langfuse 4.14.2 ignores generation-only parameters
                # (usage_details) on plain spans — drop them like the real
                # SDK so compaction Token loss is observable.
                kwargs.pop('usage_details', None)
            self.trace_context = kwargs.get('trace_context')
            self.kwargs = kwargs
            self.ended = False
            self.id = f'obs-{FakeObservation._next_id:04d}'
            self.trace_id = f'trace-{FakeObservation._next_id:04d}'
            FakeObservation._next_id += 1
            observations.append(self)

        def end(self):
            self.ended = True

    class FakeLangfuse:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.flush_calls = 0
            FakeLangfuse.instances.append(self)

        def start_observation(self, name, **kwargs):
            return FakeObservation(self, name, **kwargs)

        def flush(self):
            self.flush_calls += 1
            flush_calls.append(self)

    class FakeTracerProvider:
        instances = []

        def __init__(self, **kwargs):
            self.resource = kwargs.get('resource')
            FakeTracerProvider.instances.append(self)

    _install_fake_sdk(monkeypatch, FakeLangfuse, FakeTracerProvider)
    # Environment detectors must NEVER reach the exported envelope: the
    # provider's Resource must be the strict allowlist, not the env-merged
    # default resource the OTel SDK would otherwise build.
    monkeypatch.setenv('OTEL_RESOURCE_ATTRIBUTES',
                       'service.name=CANARY_RESOURCE_8D2E,secret=sk-CANARY_9F1B')
    monkeypatch.setenv('OTEL_SERVICE_NAME', 'CANARY_SERVICE_7A11')

    langfuse_adapter.emit_task_trace(task)

    assert len(FakeLangfuse.instances) == 1, 'exactly one client per dispatch'
    client = FakeLangfuse.instances[0]
    assert isinstance(client.kwargs.get('tracer_provider'),
                      FakeTracerProvider), \
        'the module-private isolated TracerProvider must be passed explicitly'
    assert client.kwargs.get('base_url') == 'http://127.0.0.1:3000', \
        'the validated loopback base_url must be passed explicitly'
    assert client.kwargs.get('public_key') == 'pk-test-0000000000000000'
    assert client.kwargs.get('secret_key') == 'sk-test-0000000000000000'
    assert len(FakeTracerProvider.instances) == 1, \
        'the isolated provider must be created once and reused'
    assert len(flush_calls) == 1, 'flush must be called exactly once'
    assert client.flush_calls == 1

    # One task parent span roots the trace; every child observation —
    # generations AND ledger spans — carries the same trace_context and
    # therefore belongs to that single task trace.
    task_spans = [o for o in observations
                  if o.as_type == 'span' and o.name == 'task']
    assert len(task_spans) == 1, \
        f'exactly one task parent span, got {len(task_spans)}'
    task_span = task_spans[0]
    assert observations[0] is task_span, \
        'the task parent span must be created first'
    assert task_span.ended, 'the task parent span must be ended'
    assert task_span.kwargs.get('metadata') == {
        'taskId': task.get('id'),
        'status': task.get('status'),
        'finishReason': task.get('finishReason'),
        'provider': task.get('provider_id'),
        'model': task.get('model'),
        'mode': expected['task']['mode'],
        'agenticState': task.get('_agenticContextState'),
    }, 'task metadata must stay on the strict allowlist'

    expected_context = {
        'trace_id': task_span.trace_id,
        'parent_span_id': task_span.id,
    }

    gens = [o for o in observations if o.as_type == 'generation']
    assert len(gens) == len(expected['generations']), \
        f'N apiRounds -> N as_type=generation observations, got {len(gens)}'
    for got, exp in zip(gens, expected['generations']):
        assert got.ended, 'every generation observation must be ended'
        assert got.trace_context == expected_context, \
            'every generation must belong to the single task trace'
        assert got.kwargs.get('model') == exp['model'], \
            'the ACTUAL dispatch model must reach the SDK'
        assert got.kwargs.get('usage_details') == exp['tokens'], \
            'exact Token integers must reach the SDK'
        assert got.kwargs.get('metadata') == {
            'round': exp['round'],
            'tag': exp['tag'],
            'provider': exp['provider'],
            **({'costCny': exp['cost']['costCny'],
                'costUsd': exp['cost']['costUsd'],
                'canonical': exp['cost']['canonical']}
               if isinstance(exp.get('cost'), dict) else {}),
        }, 'generation metadata must stay on the strict allowlist'

    spans = [o for o in observations
             if o.as_type == 'span' and o.name != 'task']
    assert len(spans) == len(expected['spans']), \
        f'every ledger span submitted, got {len(spans)}'
    for got, exp in zip(spans, expected['spans']):
        assert got.ended, 'every span observation must be ended'
        assert got.name == exp['kind']
        assert got.trace_context == expected_context, \
            'every ledger span must belong to the single task trace'
        # A plain span ignores usage_details in Langfuse 4.14.2, so the
        # compaction Token integers must be visible in the span metadata.
        assert got.kwargs.get('metadata') == \
            {k: v for k, v in exp.items() if k != 'kind'}, \
            'span metadata must carry the full allowlisted payload'

    # The compaction span's exact Token integers survive the SDK-faithful
    # span path (usage_details dropped) inside the span metadata.
    comp = next(s for s in spans if s.name == 'compaction')
    assert comp.kwargs.get('metadata', {}).get('tokens') == \
        expected['spans'][0]['tokens'], \
        'compaction Token integers must be visible in span metadata'

    # The provider's OTLP Resource must be the strict module allowlist —
    # constructed via Resource(dict(...)), NOT Resource.create (which would
    # merge OTEL_RESOURCE_ATTRIBUTES / OTEL_SERVICE_NAME into the envelope).
    provider = FakeTracerProvider.instances[0]
    assert isinstance(provider.resource, _FaithfulResource), \
        'the provider must receive a controlled Resource'
    assert provider.resource.attributes == \
        langfuse_adapter._RESOURCE_ATTRIBUTES, \
        'the provider Resource must be the strict allowlist, not env-merged'
    assert all(c not in json.dumps(provider.resource.attributes)
               for c in ('CANARY_RESOURCE_8D2E', 'CANARY_SERVICE_7A11',
                         'sk-CANARY_9F1B')), \
        'environment detectors must never reach the provider Resource'

    # Complete serialized SDK argument payload contains no canary.
    all_args = [client.kwargs] + [o.kwargs for o in observations]
    serialized = json.dumps(all_args, ensure_ascii=False, default=str)
    for canary in fx['canaries']:
        assert canary not in serialized, f'canary leaked into SDK args: {canary}'


@pytest.mark.unit
def test_provider_resource_is_strict_allowlist_not_env_merged(monkeypatch):
    """CP-001D round-3 finding 1 (P1): the provider's OTLP Resource must be
    the strict module allowlist, constructed via ``Resource(dict(...))`` —
    never ``Resource.create``, which merges ``OTEL_RESOURCE_ATTRIBUTES`` /
    ``OTEL_SERVICE_NAME`` into the exported envelope (AC-001-08).
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    instances: list = []

    class FakeObservation:
        def __init__(self, client, name, **kwargs):
            pass

        def end(self):
            pass

    class FakeLangfuse:
        def __init__(self, **kwargs):
            instances.append(kwargs)

        def start_observation(self, name, **kwargs):
            return FakeObservation(self, name, **kwargs)

        def flush(self):
            pass

    class FakeTracerProvider:
        instances = []

        def __init__(self, **kwargs):
            self.resource = kwargs.get('resource')
            FakeTracerProvider.instances.append(self)

    _install_fake_sdk(monkeypatch, FakeLangfuse, FakeTracerProvider)
    # Environment detectors carrying canaries: if the adapter merged env
    # attributes (Resource.create / default resource), the canaries would
    # reach the exported envelope and the assertions below fail.
    monkeypatch.setenv('OTEL_RESOURCE_ATTRIBUTES',
                       'service.name=CANARY_RESOURCE_8D2E,secret=sk-CANARY_9F1B')
    monkeypatch.setenv('OTEL_SERVICE_NAME', 'CANARY_SERVICE_7A11')

    langfuse_adapter.emit_task_trace(_fresh_task(fx))

    assert len(instances) == 1, \
        'a valid loopback config must construct a client'
    assert len(FakeTracerProvider.instances) == 1, \
        'exactly one provider must be created'
    resource = FakeTracerProvider.instances[0].resource
    assert isinstance(resource, _FaithfulResource), \
        'the provider must receive a controlled Resource'
    assert resource.attributes == langfuse_adapter._RESOURCE_ATTRIBUTES, \
        'Resource must be the strict allowlist only'
    serialized = json.dumps(resource.attributes)
    for c in ('CANARY_RESOURCE_8D2E', 'CANARY_SERVICE_7A11', 'sk-CANARY_9F1B'):
        assert c not in serialized, f'env detector canary leaked: {c}'


@pytest.mark.unit
def test_sdk_added_attributes_never_carry_environment_canaries(monkeypatch):
    """CP-001D round-4 finding 2 (P1, security): the Langfuse 4.14.2 SDK
    reads ``LANGFUSE_TRACING_ENVIRONMENT`` / ``LANGFUSE_RELEASE`` / CI
    release envs and writes them as span attributes, and puts the
    ``public_key`` into the instrumentation scope. The adapter must pass
    explicit allowlisted ``environment`` / ``release`` values so no
    environment canary can reach the POST-SDK OTLP shape; the
    instrumentation scope is adjudicated to carry ONLY the non-secret
    ``public_key`` (a project identifier, not a credential).
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    observations: list = []
    scope_attributes: list = []
    instances: list = []

    class FakeObservation:
        def __init__(self, client, name, **kwargs):
            self.name = name
            self.kwargs = kwargs
            # Langfuse 4.14.2 writes environment/release onto every span.
            self.sdk_span_attributes = {
                'langfuse.environment': client.sdk_environment,
                'langfuse.release': client.sdk_release,
            }
            observations.append(self)

        def end(self):
            pass

    class FakeLangfuse:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            # Faithful 4.14.2 env fallbacks:
            # environment or LANGFUSE_TRACING_ENVIRONMENT;
            # release or LANGFUSE_RELEASE or first CI release env.
            self.sdk_environment = (
                kwargs.get('environment')
                or os.environ.get('LANGFUSE_TRACING_ENVIRONMENT'))
            self.sdk_release = (kwargs.get('release')
                                or os.environ.get('LANGFUSE_RELEASE'))
            if not self.sdk_release:
                for name in _CI_RELEASE_ENVS:
                    if os.environ.get(name):
                        self.sdk_release = os.environ[name]
                        break
            instances.append(self)
            # SDK 4.14.2 registers the instrumentation scope with the
            # public_key on every client init (get_tracer attributes).
            kwargs['tracer_provider'].get_tracer(
                'langfuse', '4.14.2',
                attributes={'public_key': kwargs.get('public_key')})

        def start_observation(self, name, **kwargs):
            return FakeObservation(self, name, **kwargs)

        def flush(self):
            pass

    class FakeTracerProvider:
        def __init__(self, **kwargs):
            self.resource = kwargs.get('resource')

        def get_tracer(self, name, version=None, attributes=None):
            scope_attributes.append(dict(attributes or {}))
            return object()

    _install_fake_sdk(monkeypatch, FakeLangfuse, FakeTracerProvider)
    # Environment canaries: if the adapter does not pass explicit
    # environment/release, the SDK-faithful fake falls back to these.
    monkeypatch.setenv('LANGFUSE_TRACING_ENVIRONMENT', 'CANARY_ENV_1')
    monkeypatch.setenv('LANGFUSE_RELEASE', 'sk-CANARY_RELEASE_2')
    monkeypatch.setenv('GITHUB_SHA', 'CANARY_SHA_3C9D')

    langfuse_adapter.emit_task_trace(_fresh_task(fx))

    assert len(instances) == 1, 'a valid loopback config must construct a client'
    client = instances[0]
    # The adapter must pass explicit allowlisted values, not rely on env.
    assert client.kwargs.get('environment') == 'default', \
        'an explicit allowlisted environment must be passed'
    assert client.kwargs.get('release') == 'tofu-task-001', \
        'an explicit allowlisted release must be passed'
    # POST-SDK OTLP shape: SDK-added span attributes + scope attributes +
    # every observation argument, serialized, must contain no canary.
    all_attrs = ([client.kwargs] + [o.kwargs for o in observations]
                 + [o.sdk_span_attributes for o in observations]
                 + scope_attributes)
    serialized = json.dumps(all_attrs, ensure_ascii=False, default=str)
    for c in ('CANARY_ENV_1', 'sk-CANARY_RELEASE_2', 'CANARY_SHA_3C9D'):
        assert c not in serialized, f'SDK-added attribute canary leaked: {c}'
    # Adjudicated: the instrumentation scope carries ONLY the non-secret
    # public_key (project identifier, not a credential).
    assert scope_attributes == [{'public_key': 'pk-test-0000000000000000'}], \
        'instrumentation scope must carry only the non-secret public_key'


@pytest.mark.unit
def test_incomplete_or_non_loopback_config_fails_open(monkeypatch):
    """CP-001D finding 2 (P1, security): missing public/secret key or
    base-url, and a NON-loopback base-url, must fail open WITHOUT ever
    constructing a Langfuse client — the SDK's default cloud endpoint must
    never be reachable. Only localhost / 127.0.0.1 / ::1 are allowed, and
    the validated base_url is passed explicitly to the client.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(CANARY_FIXTURE)
    instances: list = []

    class FakeObservation:
        def __init__(self, client, name, **kwargs):
            pass

        def end(self):
            pass

    class FakeLangfuse:
        def __init__(self, **kwargs):
            instances.append(kwargs)

        def start_observation(self, name, **kwargs):
            return FakeObservation(self, name, **kwargs)

        def flush(self):
            pass

    class FakeTracerProvider:
        def __init__(self, **kwargs):
            pass

    def _env(**kwargs):
        monkeypatch.delenv('LANGFUSE_BASE_URL', raising=False)
        monkeypatch.delenv('LANGFUSE_PUBLIC_KEY', raising=False)
        monkeypatch.delenv('LANGFUSE_SECRET_KEY', raising=False)
        for key, value in kwargs.items():
            monkeypatch.setenv(key, value)

    # Missing base-url only.
    _install_fake_sdk(monkeypatch, FakeLangfuse, FakeTracerProvider,
                      with_config=False)
    _env(LANGFUSE_PUBLIC_KEY='pk-x', LANGFUSE_SECRET_KEY='sk-x')
    langfuse_adapter.emit_task_trace(_fresh_task(fx))
    assert instances == [], 'missing base-url must not construct a client'

    # Missing public key only.
    _env(LANGFUSE_BASE_URL='http://127.0.0.1:3000', LANGFUSE_SECRET_KEY='sk-x')
    langfuse_adapter.emit_task_trace(_fresh_task(fx))
    assert instances == [], 'missing public key must not construct a client'

    # Missing secret key only.
    _env(LANGFUSE_BASE_URL='http://127.0.0.1:3000', LANGFUSE_PUBLIC_KEY='pk-x')
    langfuse_adapter.emit_task_trace(_fresh_task(fx))
    assert instances == [], 'missing secret key must not construct a client'

    # Complete config but a non-loopback base-url (a real cloud URL is
    # rejected even though it is a valid HTTPS URL), a non-http scheme,
    # a scheme-less URL, and a malformed-port hostname trick are all
    # rejected before any client is constructed.
    for bad in ('https://cloud.langfuse.com',
                'http://example.com:3000',
                'https://10.0.0.8:3000',
                'file://localhost:3000',
                '//localhost:3000',
                'http://localhost:3000.evil.com'):
        _env(LANGFUSE_BASE_URL=bad,
             LANGFUSE_PUBLIC_KEY='pk-x',
             LANGFUSE_SECRET_KEY='sk-x')
        langfuse_adapter.emit_task_trace(_fresh_task(fx))
    assert instances == [], \
        'non-loopback or malformed base-url must not construct a client'

    # Loopback is allowed (hostname and IPv6 literal) and the validated
    # URL reaches the client.
    for ok in ('http://localhost:3000', 'http://[::1]:3000'):
        _env(LANGFUSE_BASE_URL=ok,
             LANGFUSE_PUBLIC_KEY='pk-x',
             LANGFUSE_SECRET_KEY='sk-x')
        langfuse_adapter.emit_task_trace(_fresh_task(fx))
    assert len(instances) == 2, 'loopback config must construct a client'
    assert instances[0]['base_url'] == 'http://localhost:3000', \
        'the validated loopback base_url must be passed explicitly'
    assert instances[1]['base_url'] == 'http://[::1]:3000'

    # An explicit LANGFUSE_TRACING_ENABLED=false disables emission even
    # with a complete loopback configuration.
    _env(LANGFUSE_BASE_URL='http://localhost:3000',
         LANGFUSE_PUBLIC_KEY='pk-x',
         LANGFUSE_SECRET_KEY='sk-x')
    monkeypatch.setenv('LANGFUSE_TRACING_ENABLED', 'false')
    langfuse_adapter.emit_task_trace(_fresh_task(fx))
    assert len(instances) == 2, \
        'explicit tracing=false must disable emission entirely'


@pytest.mark.unit
def test_concurrent_first_dispatch_creates_single_tracer_provider(monkeypatch):
    """CP-001D finding 3 (P2): four concurrent first dispatches for four
    different tasks must create exactly ONE module-private TracerProvider.

    The fake client constructor blocks on a barrier so all four workers are
    guaranteed to reach the first provider initialization simultaneously —
    in the unsynchronized code this deterministically constructs four
    providers. The fixed code guards provider/client initialization with a
    module lock and double-check.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    provider_instances: list = []
    provider_created = threading.Event()
    release_workers = threading.Event()

    class FakeObservation:
        def end(self):
            pass

    class FakeLangfuse:
        def __init__(self, **kwargs):
            pass

        def start_observation(self, name, **kwargs):
            return FakeObservation()

        def flush(self):
            pass

    class FakeTracerProvider:
        def __init__(self, **kwargs):
            provider_instances.append(self)
            provider_created.set()
            # Park every constructor before it returns: in the unlocked
            # code each racing thread has ALREADY seen ``_tracer_provider
            # is None`` (the assignment happens only after __init__
            # returns), so every thread deterministically constructs its
            # own provider. The fixed code serializes construction under a
            # module lock, so only one provider ever appears here.
            release_workers.wait(5.0)

    _install_fake_sdk(monkeypatch, FakeLangfuse, FakeTracerProvider)

    tasks = [_fresh_task(fx) for _ in range(4)]
    threads = [threading.Thread(
        target=langfuse_adapter.emit_task_trace, args=(t,)) for t in tasks]
    for thread in threads:
        thread.start()
    assert provider_created.wait(5.0), 'first provider must be created'
    release_workers.set()
    for thread in threads:
        thread.join(5.0)

    assert len(provider_instances) == 1, \
        'concurrent first dispatches must create ONE provider, ' \
        f'got {len(provider_instances)}'


@pytest.mark.unit
def test_concurrent_terminal_emits_win_once_and_keep_generation_count(
        monkeypatch):
    """CP-001D finding 2 (P1): concurrent terminal emits duplicate nothing.

    Two threads call ``emit_task_trace`` on the SAME task at once. The fake
    dispatch blocks on an event, so in the broken (non-atomic
    check-then-mark) code both racers are guaranteed to pass the check and
    dispatch — creating two clients and duplicating generations. The fixed
    code must claim atomically BEFORE starting any worker: exactly one
    dispatch wins and the generation count stays N.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    task = _fresh_task(fx)
    expected = fx['expected']

    arrived = threading.Event()
    build_entered = threading.Event()
    build_release = threading.Event()
    build_count = []
    instances = []
    generations: list = []
    errors: list = []
    real_build = langfuse_adapter._build_trace_payload

    class FakeLangfuse:
        def __init__(self):
            instances.append(self)
            arrived.set()

    def _fake_dispatch(payload):
        FakeLangfuse()
        for gen in payload.get('generations', []):
            generations.append(gen)

    def _blocking_build(task):
        # Both threads pass the idempotency check first (the check -> mark
        # window in the broken code spans the payload build), then park
        # inside the build until the main thread releases them, making the
        # race deterministic. The fixed code claims after the build, so a
        # single thread wins and the other returns without dispatching.
        build_count.append(1)
        if len(build_count) == 2:
            build_entered.set()
            build_release.wait(5.0)
        else:
            build_entered.wait(5.0)
        return real_build(task)

    monkeypatch.setattr(langfuse_adapter, '_dispatch', _fake_dispatch)
    monkeypatch.setattr(langfuse_adapter, '_build_trace_payload',
                        _blocking_build)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)

    start = threading.Barrier(2)

    def _worker():
        try:
            start.wait()
            langfuse_adapter.emit_task_trace(task)
        except Exception as e:  # noqa: BLE001 — surfaced for the assertion
            errors.append(e)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    assert build_entered.wait(5.0), \
        'both threads must pass the idempotency check (broken code)'
    build_release.set()
    assert arrived.wait(5.0), 'dispatch must be attempted at least once'
    t1.join(5.0)
    t2.join(5.0)

    assert not errors, errors
    assert len(instances) == 1, \
        f'concurrent terminal emits must dispatch exactly once, got {len(instances)}'
    assert len(generations) == expected['generation_count'], \
        f'generation count must stay N, got {len(generations)}'


@pytest.mark.unit
def test_outstanding_dispatch_workers_are_bounded(monkeypatch):
    """CP-001D finding 3 (P2): timed-out dispatch workers are capped.

    A hung dispatch (simulated SDK flush) blocks every worker. Eight
    consecutive terminal emits must leave at most the frozen cap of live
    threads; once the cap is reached further telemetry is dropped. After
    the dispatch unblocks every worker must terminate and release its slot.
    """
    from lib.tasks_pkg.agent_context import langfuse_adapter

    fx = _load(USAGE_FIXTURE)
    release = threading.Event()

    def _blocked_dispatch(_payload):
        release.wait(10.0)  # simulated hung SDK flush

    monkeypatch.setattr(langfuse_adapter, '_dispatch', _blocked_dispatch)
    monkeypatch.setattr(langfuse_adapter, '_FLUSH_TIMEOUT_SECONDS', 0.05)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)

    # Let any lingering worker from earlier tests terminate first so the
    # thread accounting below is stable.
    time.sleep(0.6)
    base = threading.active_count()

    tasks = [_fresh_task(fx) for _ in range(8)]
    for t in tasks:
        langfuse_adapter.emit_task_trace(t)

    live = threading.active_count() - base
    cap = getattr(langfuse_adapter, '_MAX_OUTSTANDING_WORKERS', 4)
    assert live <= cap, \
        f'{live} live dispatch workers exceed the frozen cap {cap}'

    release.set()
    deadline = time.monotonic() + 5.0
    while (threading.active_count() - base) != 0 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert threading.active_count() - base == 0, \
        'all workers must terminate once the dispatch unblocks'


# ═════════════════════════════════════════════════════════════════════
#  FINDING-CP001D-08: per-call compaction provenance NEVER enters
#  Langfuse or the logs — only the aggregate span does.
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.unit
def test_compaction_provenance_never_enters_langfuse_or_logs(caplog):
    """FINDING-CP001D-08: the per-call compaction provenance produced by
    the REAL accumulator/finalizer must never reach the Langfuse payload
    (only the aggregate compaction span with count/tokens) nor the logs.
    Canary model/provider/identity/secret values prove the sweep."""
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, reset_compaction_usage)
    from lib.tasks_pkg.orchestrator._finalize import _fold_compaction_usage_into_task
    from lib.tasks_pkg.agent_context.langfuse_adapter import _build_trace_payload

    conv_id = 'cv-cp001d-langfuse'
    reset_compaction_usage(conv_id)
    try:
        # FINDING-CP001D-11: capture ALL log levels BEFORE the FIRST
        # record_compaction_usage — the accumulator's own log record must
        # provably be captured too, or the canary sweep below would be
        # vacuous for the record path.
        caplog.set_level(0)
        record_compaction_usage(conv_id, {
            'prompt_tokens': 900, 'completion_tokens': 100,
            'total_tokens': 1000,
            '_dispatch': {'model': 'claude-COMPACTION-CANARY-3',
                          'provider_id': 'anthropic-canary',
                          'key': 'sk-secret-canary', 'key_tail': '7777',
                          'latency_ms': 42, 'attempt': 3, '429_retries': 2}},
            'L2')
        task = {
            'id': 'task-cp001d-lf', 'convId': conv_id, 'status': 'done',
            'finishReason': 'finished', 'model': 'gpt-4o',
            'provider_id': 'openai',
            'config': {'agenticContextMode': 'auto'},
            'usage': {'prompt_tokens': 5000, 'completion_tokens': 300,
                      'total_tokens': 5300},
            'apiRounds': [{
                'round': 1, 'tag': 'R1', 'model': 'gpt-4o',
                'provider_id': 'openai',
                'usage': {'prompt_tokens': 5000, 'completion_tokens': 300,
                          'total_tokens': 5300}}],
        }
        # Capture ALL log levels from here on, so the fold INFO record is
        # provably captured (the canary sweep below must not be vacuous).
        caplog.set_level(0)
        # REAL accumulator -> REAL finalizer fold (no hand-built calls).
        _fold_compaction_usage_into_task(task)
        assert task['compactionUsage']['n_calls'] == 1
        assert task['compactionUsageCalls'][0]['model'] == (
            'claude-COMPACTION-CANARY-3')

        payload = _build_trace_payload(task)
        assert payload is not None
        blob = json.dumps(payload)
        # The aggregate compaction span survives with count + tokens.
        comp_spans = [s for s in payload['spans']
                      if s['kind'] == 'compaction']
        assert comp_spans, 'compaction span missing'
        assert comp_spans[0]['calls'] == 1
        assert comp_spans[0]['tokens']['totalInput'] == 900
        # Per-call provenance and secrets never reach the payload.
        for banned in ('COMPACTION-CANARY', 'anthropic-canary',
                       'compaction-1', 'compaction_usage',
                       'sk-secret-canary', '7777', 'latency_ms',
                       'attempt', '429_retries', '_dispatch'):
            assert banned not in blob, f'{banned} leaked into payload'
        # …and never reach the logs either. BOTH the accumulator record
        # log and the fold log MUST be present (proving the sweep is
        # live, not vacuously green because nothing was captured) and
        # carry no canary.
        acc_logs = [r for r in caplog.records
                    if '[CompactUsage]' in r.getMessage()]
        fold_logs = [r for r in caplog.records
                     if 'folded compaction usage' in r.getMessage()]
        assert acc_logs, 'accumulator log missing — sweep is vacuous'
        assert fold_logs, 'fold log missing — sweep is vacuous'
        # Sweep the MESSAGE BODIES only (caplog.text prefixes every line
        # with the module path, e.g. compaction._compaction_usage, which
        # would be a false positive).
        log_text = ' '.join(r.getMessage() for r in caplog.records)
        for banned in ('COMPACTION-CANARY', 'anthropic-canary',
                       'compaction-1', 'compaction_usage',
                       'sk-secret-canary', '7777', 'latency_ms',
                       'attempt', '429_retries', '_dispatch',
                       'gpt-4o-mini', 'key_tail'):
            assert banned not in log_text, f'{banned} leaked into logs'
    finally:
        reset_compaction_usage(conv_id)


@pytest.mark.unit
def test_compaction_usage_logs_only_sanitized_token_values(caplog):
    """FINDING-CP001D-13: malformed token fields must not escape through
    the accumulator INFO log. The real finalizer fold must still log too, so
    this cannot pass merely by deleting either logging path."""
    from lib.tasks_pkg.compaction._compaction_usage import (
        record_compaction_usage, reset_compaction_usage)
    from lib.tasks_pkg.orchestrator._finalize import _fold_compaction_usage_into_task

    conv_id = 'cv-cp001d-raw-usage-log'
    canaries = (
        'CANARY_RAW_USAGE_LOG_PROMPT',
        'CANARY_RAW_USAGE_LOG_INPUT',
        'CANARY_RAW_USAGE_LOG_COMPLETION',
        'CANARY_RAW_USAGE_LOG_OUTPUT',
    )
    reset_compaction_usage(conv_id)
    try:
        # Capture before the FIRST record call: both accumulator log entries
        # must be in scope for the no-canary sweep below.
        caplog.set_level(0)
        record_compaction_usage(conv_id, {
            'prompt_tokens': canaries[0],
            'completion_tokens': canaries[2],
        }, 'L2')
        record_compaction_usage(conv_id, {
            'input_tokens': canaries[1],
            'output_tokens': canaries[3],
        }, 'advanced')

        _fold_compaction_usage_into_task({
            'convId': conv_id,
            'usage': {},
        })

        accumulator_logs = [record for record in caplog.records
                            if '[CompactUsage]' in record.getMessage()]
        fold_logs = [record for record in caplog.records
                     if 'folded compaction usage' in record.getMessage()]
        assert accumulator_logs, 'accumulator log missing — sweep is vacuous'
        assert fold_logs, 'fold log missing — sweep is vacuous'

        # Inspect message bodies rather than caplog.text: logger names may
        # contain source/module strings unrelated to payload privacy.
        message_text = ' '.join(record.getMessage() for record in caplog.records)
        for canary in canaries:
            assert canary not in message_text, f'{canary} leaked into INFO logs'
    finally:
        reset_compaction_usage(conv_id)
