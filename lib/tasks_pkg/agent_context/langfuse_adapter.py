"""CP-001D Langfuse thin adapter: ``emit_task_trace(task) -> None`` (never raises).

Frozen behaviour (TASK-001 CP-001D IFG, verdict APPROVE_CP001D):

- ``emit_task_trace`` is the ONLY public entry. It derives one task-local
  trace payload from the existing task ledger and dispatches it. Any failure
  (SDK missing, config missing, init/emit/flush failure, service unavailable)
  drops ONLY telemetry — task output, status, Agent Context state,
  persistence and queue progress are never affected.
- ``LANGFUSE_ENABLED`` is the ToFu master flag, default OFF;
  ``LANGFUSE_TRACING_ENABLED`` explicitly false disables too. Both are fully
  independent of ``agenticContextMode``, so ``off`` tasks may still be
  recorded.
- The SDK is optional/lazy-imported inside ``_dispatch``. The target
  interface is Langfuse Python SDK v4 with a module-private isolated
  ``TracerProvider`` passed explicitly to the client; global
  ``set_tracer_provider`` and automatic HTTP/DB instrumentation are
  forbidden. A missing SDK or OTel SDK fails open (telemetry dropped).
- Client configuration is loopback-only and explicit: ``LANGFUSE_BASE_URL``
  must be set and its host must be ``localhost`` / ``127.0.0.1`` / ``::1``;
  ``LANGFUSE_PUBLIC_KEY`` and ``LANGFUSE_SECRET_KEY`` must both be set.
  Missing or non-loopback configuration fails open WITHOUT constructing a
  Langfuse client, so the SDK's default cloud endpoint is never reachable.
  The SDK's ``environment`` / ``release`` span attributes are pinned to
  explicit allowlisted constants so ``LANGFUSE_TRACING_ENVIRONMENT``,
  ``LANGFUSE_RELEASE`` and CI release envs can never leak into the
  exported envelope; the instrumentation scope's ``public_key`` (project
  identifier, not a credential) is adjudicated acceptable.
- Every trace is rooted by ONE task parent span (``as_type='span'``); each
  generation is submitted with ``as_type='generation'`` and every child
  observation (generations and ledger spans) carries the parent's
  ``trace_context`` so the whole task is a single trace. Provider and
  client initialization are serialized under a module lock with
  double-check, so concurrent first dispatches create exactly one
  ``TracerProvider``. The provider's OTLP Resource is the strict module
  allowlist built directly via ``Resource(dict(...))`` — never
  ``Resource.create``, so ``OTEL_RESOURCE_ATTRIBUTES`` /
  ``OTEL_SERVICE_NAME`` environment detectors can never enter the exported
  envelope.
- One generation per ``apiRounds`` element, in order, carrying
  round/tag/provider/model and exact Token integers; retry/reactive/fallback
  rounds are never merged or duplicated. The actual served identity is
  resolved with the frozen precedence ``usage['_dispatch']`` (real slot)
  -> round requested fields -> task-level fields, and only ``model`` /
  ``provider_id`` are ever read from ``_dispatch`` (key, key_tail,
  latency, attempt and other dispatch metadata are never exported). The
  exported cost is the ALREADY-PERSISTED ToFu ``round.cost`` snapshot,
  unchanged — the durable layer (``_sync`` / ``_finalize``) stamps it with
  the actual dispatch identity before persistence, so the adapter never
  recomputes or owns a second cost truth; a round without a snapshot
  carries no cost at all (fail closed). Each generation and each ledger
  span becomes one ``start_observation`` (``name='generation'`` with
  ``as_type='generation'`` for the former, ``name=<span kind>`` with
  ``as_type='span'`` for the latter), all observations are ended, then
  ``flush`` is called exactly once.
- Cost is the ALREADY-PERSISTED ToFu ``round.cost`` snapshot, exported
  unchanged; the adapter never calls ``lib.cost.compute_cost`` (the
  durable layer ``_sync`` / ``_finalize`` is the only cost authority).
  Numeric fields AND an RFC 8785 canonical string of that SAME snapshot
  are exported; Langfuse's own auto-pricing is never trusted.
- ``compactionUsage`` becomes one independent compaction span; its exact
  Token integers ride in the span's allowlisted metadata (a plain span
  ignores ``usage_details`` in Langfuse 4.14.2) and the already folded
  ``task.usage`` is never re-added to generation totals.
- Context-ledger spans export only count / status / frozen enum reason; no
  checkpoint content, ids, archive ids, hashes or details.
- Only PRD §12.2 attributes are allowed: prompts, replies, thinking, tool
  args/results, source, archives, absolute paths, error bodies, keys and
  credentials never enter any observation, metadata, resource or payload.
- Emission is task-local idempotent: the check-and-claim is atomic under a
  lock and happens BEFORE any worker starts, so repeat or concurrent
  terminal persists produce no duplicate generations. A claimed task is
  considered attempted even when the dispatch worker times out — the worker
  cannot be cancelled, so it is never retried.
- Dispatch workers are bounded: at most ``_MAX_OUTSTANDING_WORKERS`` daemon
  workers may be alive; when capacity is exhausted telemetry is dropped.
  Flush has a strict bounded wait.
"""

from __future__ import annotations

import os
import threading
from urllib.parse import urlparse

from lib.cost import normalize_usage
from lib.log import get_logger
from lib.telemetry_export.canonical_json import canonical_json_bytes

logger = get_logger(__name__)

__all__ = [
    'EMITTED_FIELD',
    'emit_task_trace',
]

#: Task-local marker proving one terminal emission already happened.
EMITTED_FIELD = '_agenticContextTelemetryEmitted'

#: Frozen upper bound (seconds) for the dispatch+flush wait. A hung SDK flush
#: must never hold the task past this bound — the telemetry is dropped.
_FLUSH_TIMEOUT_SECONDS = 2.0

#: Frozen cap on simultaneously alive dispatch workers. A hung SDK flush
#: must never accumulate unbounded daemon threads: once the cap is reached
#: further telemetry is dropped until an outstanding worker terminates.
_MAX_OUTSTANDING_WORKERS = 4

_TRUTHY = ('1', 'true', 'yes', 'on')

#: Serializes the per-task emission claim and the worker-slot ledger.
_CLAIM_LOCK = threading.Lock()
_WORKERS_LOCK = threading.Lock()
_outstanding_workers = 0

#: Serializes the lazy provider/client initialization (double-checked).
_INIT_LOCK = threading.Lock()

#: Module-private isolated ``TracerProvider``, created once and passed
#: explicitly to every Langfuse client. Never registered globally.
_tracer_provider = None

#: The ONLY hosts a Langfuse client may target (local self-hosted service).
_LOOPBACK_HOSTS = ('localhost', '127.0.0.1', '::1')

#: The ONLY resource attributes allowed in the OTLP envelope. Constructed
#: with ``Resource(dict(...))`` directly — never ``Resource.create``, which
#: would merge environment detectors (``OTEL_RESOURCE_ATTRIBUTES``,
#: ``OTEL_SERVICE_NAME``) into the exported envelope (AC-001-08).
_RESOURCE_ATTRIBUTES = {
    'service.name': 'tofu',
    'service.version': 'task-001-cp-001d',
    'telemetry.sdk.name': 'tofu-langfuse-adapter',
    'telemetry.sdk.language': 'python',
}

#: Explicit allowlisted values for the SDK's ``environment`` / ``release``
#: span attributes. Langfuse 4.14.2 otherwise falls back to
#: ``LANGFUSE_TRACING_ENVIRONMENT`` / ``LANGFUSE_RELEASE`` / CI release
#: envs and writes them onto every span — passing explicit values keeps
#: environment-derived content out of the exported envelope (AC-001-08).
#: The instrumentation scope's ``public_key`` (project identifier, NOT a
#: credential) is adjudicated acceptable and cannot be disabled via
#: constructor arguments.
_SDK_ENVIRONMENT = 'default'
_SDK_RELEASE = 'tofu-task-001'


def _langfuse_config() -> dict | None:
    """Validate and return the loopback-only Langfuse client configuration.

    Returns ``None`` (and therefore fails open WITHOUT constructing a
    Langfuse client) when any of ``LANGFUSE_BASE_URL``,
    ``LANGFUSE_PUBLIC_KEY`` or ``LANGFUSE_SECRET_KEY`` is missing, or when
    the base URL's host is not ``localhost`` / ``127.0.0.1`` / ``::1``.
    The SDK's default cloud endpoint must never be reachable.
    """
    base_url = os.environ.get('LANGFUSE_BASE_URL', '').strip()
    public_key = os.environ.get('LANGFUSE_PUBLIC_KEY', '').strip()
    secret_key = os.environ.get('LANGFUSE_SECRET_KEY', '').strip()
    if not (base_url and public_key and secret_key):
        return None
    try:
        parsed = urlparse(base_url)
        host = parsed.hostname
        port = parsed.port  # raises ValueError on a malformed port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ('http', 'https') or host is None \
            or host.lower() not in _LOOPBACK_HOSTS:
        return None
    return {
        'base_url': base_url,
        'public_key': public_key,
        'secret_key': secret_key,
        # Explicit allowlisted values override the SDK's env fallbacks
        # (LANGFUSE_TRACING_ENVIRONMENT / LANGFUSE_RELEASE / CI envs).
        'environment': _SDK_ENVIRONMENT,
        'release': _SDK_RELEASE,
    }


def _get_tracer_provider(provider_cls, resource_cls):
    """Return the module-private isolated provider, creating it exactly once.

    Locked double-check: concurrent first dispatches may only ever produce
    one ``TracerProvider`` instance, reused by every client. The provider's
    OTLP Resource is the strict module allowlist constructed directly via
    ``Resource(dict(...))`` — never ``Resource.create`` (environment
    detectors must not reach the exported envelope).
    """
    global _tracer_provider
    if _tracer_provider is None:
        with _INIT_LOCK:
            if _tracer_provider is None:
                _tracer_provider = provider_cls(
                    resource=resource_cls(dict(_RESOURCE_ATTRIBUTES)))
    return _tracer_provider


def _env_flag(name: str):
    """Tri-state env flag: ``None`` when unset, ``bool`` otherwise."""
    raw = os.environ.get(name, '')
    if raw == '':
        return None
    return raw.strip().lower() in _TRUTHY


def _tracing_enabled() -> bool:
    """Master flag on AND tracing not explicitly disabled (default off)."""
    if _env_flag('LANGFUSE_ENABLED') is not True:
        return False
    return _env_flag('LANGFUSE_TRACING_ENABLED') is not False


def _total_input(usage: dict) -> int:
    """PRD §13 total-input convention, mirroring ``lib.cost``.

    OpenAI-style ``prompt_tokens`` already includes the cached subset, so
    total = input alone; Anthropic-style ``input_tokens`` is the uncached
    residual, so total = uncached + cache creation + cache read. The
    ``input <= cache_write + cache_read`` heuristic is the same convention
    detector the single cost engine uses.
    """
    inp, cw, cr = usage['input'], usage['cache_write'], usage['cache_read']
    if (cw > 0 or cr > 0) and inp <= cw + cr:
        return inp + cw + cr
    return inp


def _token_fields(usage: dict) -> dict:
    """Exact-integer Token fields for one generation or the compaction span."""
    return {
        'input': usage['input'],
        'output': usage['output'],
        'cacheRead': usage['cache_read'],
        'cacheWrite': usage['cache_write'],
        'reasoning': usage['thinking'],
        'totalInput': _total_input(usage),
    }


def _round_identity(round_, task) -> tuple:
    """Resolve the ACTUAL model/provider that served this round.

    Frozen precedence (CP-001D round 3): ``usage['_dispatch']`` records the
    real slot that served the call, then the round's own requested fields,
    then the task-level final fields. Only ``model`` and ``provider_id``
    are read from ``_dispatch`` — key, key_tail, latency, attempt and other
    dispatch metadata are never exported.
    """
    usage = round_.get('usage')
    dispatch = usage.get('_dispatch') if isinstance(usage, dict) else None
    if not isinstance(dispatch, dict):
        dispatch = {}
    model = (dispatch.get('model') or round_.get('model')
             or task.get('model'))
    provider = (dispatch.get('provider_id')
                or round_.get('provider_id')
                or round_.get('providerId')
                or task.get('provider_id'))
    return model, provider


def _build_generation(task: dict, round_) -> dict:
    """One generation per apiRounds element — never merged, never duplicated.

    The generation carries the ACTUAL served identity (``usage._dispatch``
    -> round -> task) and the ALREADY-PERSISTED ToFu cost snapshot,
    unchanged: the adapter never recomputes or replaces ``round.cost`` (the
    durable layer stamps it with the actual identity before persistence, so
    no second cost truth exists). When no snapshot exists the cost is
    omitted entirely (fail closed).
    """
    usage = normalize_usage(round_.get('usage'))
    model, provider = _round_identity(round_, task)
    generation = {
        'round': round_.get('round'),
        'tag': round_.get('tag'),
        'model': model,
        'provider': provider,
        'tokens': _token_fields(usage),
    }
    cost = round_.get('cost')
    if isinstance(cost, dict) and cost:
        generation['cost'] = {
            'costCny': cost.get('costCny'),
            'costUsd': cost.get('costUsd'),
            'canonical': canonical_json_bytes(cost).decode('utf-8'),
        }
    return generation


def _build_spans(task: dict, comp) -> list:
    """Internal spans derived ONLY from structured ledger counts and enums.

    ``compactionUsage`` is reported as one independent L2/L3 span — the
    already-folded ``task.usage`` is never re-added to generation totals.
    Context spans export only count / status / frozen enum reason: no
    checkpoint content, ids, archive ids, hashes or detail.
    """
    spans = []
    if isinstance(comp, dict) and comp:
        usage = normalize_usage(comp)
        spans.append({
            'kind': 'compaction',
            'calls': int(comp.get('n_calls') or 0),
            'tokens': _token_fields(usage),
        })
    checkpoint_calls = task.get('_agenticContextCheckpointCalls')
    if isinstance(checkpoint_calls, dict) and checkpoint_calls:
        spans.append({'kind': 'context_checkpoint',
                      'count': len(checkpoint_calls)})
    if task.get('_agenticContextLastApplied'):
        spans.append({'kind': 'context_apply', 'count': 1})
        spans.append({'kind': 'context_rewrite', 'count': 1})
    rehydrate_calls = task.get('_agenticContextRehydrateCalls')
    if isinstance(rehydrate_calls, dict) and rehydrate_calls:
        spans.append({'kind': 'context_rehydrate',
                      'count': len(rehydrate_calls)})
    if task.get('_agenticContextState') == 'DEGRADED':
        spans.append({
            'kind': 'context_degraded',
            'reason': task.get('_agenticContextDegradedReason') or 'unknown',
        })
    return spans


def _build_trace_payload(task: dict) -> dict | None:
    """Derive the trace payload from the existing task ledger.

    Reads ONLY structured numeric/enum fields — never content, thinking,
    messages, tool rounds, error bodies, source, archives, paths or
    credentials. Returns ``None`` when there is nothing to report (no
    apiRounds, no compaction usage, no agentic-context activity).
    """
    rounds = task.get('apiRounds')
    if not isinstance(rounds, list):
        rounds = []
    comp = task.get('compactionUsage')
    spans = _build_spans(task, comp)
    if not rounds and not comp and not spans:
        return None
    cfg = task.get('config')
    mode = cfg.get('agenticContextMode') if isinstance(cfg, dict) else None
    return {
        'resource': dict(_RESOURCE_ATTRIBUTES),
        'trace': {'name': 'task-run'},
        'task': {
            'id': task.get('id'),
            'status': task.get('status'),
            'finishReason': task.get('finishReason'),
            'provider': task.get('provider_id'),
            'model': task.get('model'),
            'mode': mode,
            'agenticState': task.get('_agenticContextState'),
        },
        'generations': [_build_generation(task, r) for r in rounds],
        'spans': spans,
    }


def _generation_metadata(gen: dict) -> dict:
    """Structured round identity plus the ToFu cost snapshot (PRD §12.3).

    Only round/tag/provider and the frozen cost fields (numeric + RFC 8785
    canonical string) are exported — never content, thinking, tool results,
    source, archives, paths or credentials.
    """
    metadata = {
        'round': gen.get('round'),
        'tag': gen.get('tag'),
        'provider': gen.get('provider'),
    }
    cost = gen.get('cost')
    if isinstance(cost, dict) and cost:
        metadata['costCny'] = cost.get('costCny')
        metadata['costUsd'] = cost.get('costUsd')
        metadata['canonical'] = cost.get('canonical')
    return metadata


def _task_metadata(payload: dict) -> dict:
    """Task-level metadata on the strict allowlist for the task parent span.

    Only the structured identifiers already present in the payload
    (id/status/finishReason/provider/model/mode/agenticState) are exported
    — never content, thinking, messages, paths or credentials.
    """
    task = payload.get('task') or {}
    return {
        'taskId': task.get('id'),
        'status': task.get('status'),
        'finishReason': task.get('finishReason'),
        'provider': task.get('provider'),
        'model': task.get('model'),
        'mode': task.get('mode'),
        'agenticState': task.get('agenticState'),
    }


def _dispatch(payload: dict) -> None:
    """Lazy-import the optional Langfuse SDK and submit the payload.

    Fail-open: a missing/non-loopback configuration, a missing SDK or OTel
    SDK, or any SDK error, drops ONLY telemetry (surfaced to
    ``emit_task_trace``). The provider is a module-private isolated
    ``TracerProvider`` created exactly once under a lock and passed
    explicitly to the client — global ``set_tracer_provider`` and
    automatic instrumentation are never used. The base URL (validated
    loopback) is always passed explicitly so the SDK's cloud default is
    never reachable. One task parent span roots the trace; every child
    observation (``as_type='generation'`` per apiRound, ``as_type='span'``
    per ledger span) carries the parent's ``trace_context``, all
    observations are ended, then exactly one ``flush``.
    """
    config = _langfuse_config()
    if config is None:
        logger.debug('[AgenticContext:Langfuse] missing or non-loopback '
                     'config; telemetry dropped (fail-open)')
        return
    try:
        from langfuse import Langfuse
    except ImportError:
        logger.debug('[AgenticContext:Langfuse] SDK not installed; '
                     'telemetry dropped (fail-open)')
        return
    try:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.resources import Resource
    except ImportError:
        logger.debug('[AgenticContext:Langfuse] OTel SDK not installed; '
                     'telemetry dropped (fail-open)')
        return
    client = Langfuse(
        tracer_provider=_get_tracer_provider(TracerProvider, Resource),
        **config,
    )
    try:
        task_observation = client.start_observation(
            name='task',
            as_type='span',
            metadata=_task_metadata(payload),
        )
        trace_context = {
            'trace_id': task_observation.trace_id,
            'parent_span_id': task_observation.id,
        }
        for gen in payload.get('generations', []):
            observation = client.start_observation(
                name='generation',
                as_type='generation',
                model=gen.get('model'),
                usage_details=gen.get('tokens'),
                metadata=_generation_metadata(gen),
                trace_context=trace_context,
            )
            observation.end()
        for span in payload.get('spans', []):
            # A plain span ignores usage_details in Langfuse 4.14.2, so the
            # compaction Token integers must travel inside the span's
            # allowlisted metadata (all fields of the span dict except the
            # kind marker are already on the strict allowlist).
            observation = client.start_observation(
                name=span['kind'],
                as_type='span',
                metadata={k: v for k, v in span.items() if k != 'kind'},
                trace_context=trace_context,
            )
            observation.end()
        task_observation.end()
    finally:
        client.flush()


def _try_acquire_worker() -> bool:
    """Atomically reserve one dispatch-worker slot if capacity remains."""
    global _outstanding_workers
    with _WORKERS_LOCK:
        if _outstanding_workers >= _MAX_OUTSTANDING_WORKERS:
            return False
        _outstanding_workers += 1
        return True


def _release_worker() -> None:
    """Return one dispatch-worker slot (called when the worker ends)."""
    global _outstanding_workers
    with _WORKERS_LOCK:
        _outstanding_workers -= 1


def _dispatch_with_bounded_wait(payload: dict) -> None:
    """Run ``_dispatch`` on a daemon thread with a strict bounded join.

    A hung SDK flush must never hold the task: the join returns at
    ``_FLUSH_TIMEOUT_SECONDS`` and the telemetry is dropped. The slot is
    held until the worker truly terminates, so a timed-out (still alive)
    worker keeps counting against ``_MAX_OUTSTANDING_WORKERS``; when the
    cap is exhausted further telemetry is dropped instead of starting new
    threads. The daemon thread keeps no handles into task state beyond the
    payload copy.
    """
    if not _try_acquire_worker():
        logger.debug('[AgenticContext:Langfuse] dispatch worker capacity '
                     'exhausted; telemetry dropped')
        return
    holder = {}

    def _target():
        try:
            _dispatch(payload)
            holder['ok'] = True
        except Exception as e:  # noqa: BLE001 — surfaced to the fail-open caller
            holder['err'] = e
        finally:
            _release_worker()

    thread = threading.Thread(target=_target, daemon=True)
    try:
        thread.start()
    except Exception:
        # The worker never ran, so its slot was never reserved-for-release
        # by ``_target``'s finally: give it back before surfacing the error
        # (the fail-open caller drops telemetry only).
        _release_worker()
        raise
    thread.join(_FLUSH_TIMEOUT_SECONDS)
    if thread.is_alive():
        logger.debug('[AgenticContext:Langfuse] dispatch+flush exceeded %.1fs; '
                     'telemetry dropped', _FLUSH_TIMEOUT_SECONDS)
        return
    if 'err' in holder:
        raise holder['err']


def _claim_emission(task: dict) -> bool:
    """Atomically claim the one allowed terminal emission for ``task``.

    The check-and-set must be atomic: concurrent or repeated terminal
    persists for the same task may only win once, otherwise generations
    would be duplicated. The claim is taken BEFORE any worker starts — a
    claimed task is considered attempted even when the worker times out
    (it cannot be cancelled), so it is never retried.
    """
    with _CLAIM_LOCK:
        if task.get(EMITTED_FIELD):
            return False
        task[EMITTED_FIELD] = True
        return True


def emit_task_trace(task) -> None:
    """Emit one task-local trace. Never raises, bounded, idempotent.

    Contract (CP-001D): any failure drops telemetry only; the task output,
    status, Agent Context state, persistence and queue progress are never
    affected. The task-local emission claim is taken atomically before any
    worker starts, so repeat or concurrent terminal persists produce no
    duplicate generations; a claimed (attempted) task is never retried.
    """
    try:
        if not isinstance(task, dict):
            return
        if not _tracing_enabled():
            return
        payload = _build_trace_payload(task)
        if payload is None:
            return
        if not _claim_emission(task):
            return
        _dispatch_with_bounded_wait(payload)
    except Exception as e:  # noqa: BLE001 — fail-open by contract
        logger.debug('[AgenticContext:Langfuse] emit_task_trace failed '
                     '(non-fatal): %s', e)
