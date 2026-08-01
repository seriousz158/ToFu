# HOT_PATH
"""Per-conversation accumulator for LLM usage spent *inside* compaction.

Why this exists
---------------
Compaction can itself call the LLM:
  * Layer 2 ``smart_summary_compact`` → ``_generate_query_aware_summary``
  * the advanced host's ``ctx.summarize`` (OpenCode/Hermes/OpenClaw arms)

Historically both did ``content, usage = dispatch_chat(...)`` and threw
``usage`` away. The orchestrator's ``task['usage']`` only sums the main
agent-loop rounds, so the summary calls' tokens were invisible — making
summary-based strategies look cheaper than they really are. For a
cost-comparison experiment that is a real bias (it under-reports exactly
the arms that summarize).

This module is the single place those calls report their token usage.
The orchestrator drains it at task finalize and folds it into
``task['usage']`` so the reported cost is complete, and also exposes it
separately as ``task['compactionUsage']`` for a per-arm "compaction
overhead" breakdown.

Thread-safety: a task runs in one worker thread, but the dispatch path
may touch this from helper threads; a lock keeps the per-conv dict
consistent under the concurrent SWE-bench harness.
"""

from __future__ import annotations

import copy
import threading

from lib.log import get_logger

logger = get_logger(__name__)

_lock = threading.Lock()
# conv_id → accumulated usage dict (prompt_tokens / completion_tokens /
# total_tokens / cache_read_tokens / cache_write_tokens / n_calls) plus
# the private '_calls' per-call provenance ledger (FINDING-CP001D-08).
# The aggregate and the ledger live in the SAME dict under the SAME lock,
# so they are written and drained atomically; the legacy get/pop APIs
# filter the private '_calls' key and keep the exact legacy shape.
_usage: dict[str, dict] = {}

# The keys we accumulate. Mirrors the usage dict shape dispatch_chat returns.
_NUMERIC_KEYS = (
    'prompt_tokens', 'completion_tokens', 'total_tokens',
    'input_tokens', 'output_tokens',
    'cache_read_tokens', 'cache_write_tokens', 'cached_tokens',
)

# Frozen per-call record shape (FINDING-CP001D-08). Only these keys may
# ever leave this module; anything else (key, key_tail, latency, attempt,
# 429_retries, raw _dispatch) is dropped at the record boundary.
_CALL_ALLOWED_KEYS = ('seq', 'kind', 'model', 'provider_id', 'usage',
                      'provenance')
_CALL_KINDS = ('L2', 'advanced')
_CALL_PRIVATE_KEY = '_calls'


def _normalize_kind(kind: str) -> str:
    """Kind is frozen to L2/advanced — anything else (e.g. the legacy
    default 'summary') is normalized so no odd value reaches persistence
    or logs."""
    return kind if kind in _CALL_KINDS else 'advanced'


def _sanitized_call(seq: int, usage: dict, kind: str) -> dict:
    """Build ONE frozen per-call record from a real dispatch usage dict.

    model/provider_id come from ``usage._dispatch`` when present, else
    stay None (never guessed from the task's requested identity). Only
    numeric _NUMERIC_KEYS are copied. No dispatch internals or secrets.
    """
    dispatch = usage.get('_dispatch')
    if isinstance(dispatch, dict):
        model = dispatch.get('model')
        provider_id = dispatch.get('provider_id')
    else:
        model = None
        provider_id = None
    # str-or-None at the SOURCE (LOW from security review): non-str values
    # never enter the in-memory ledger; the persist boundary re-checks.
    model = model if isinstance(model, str) and model else None
    provider_id = (provider_id
                   if isinstance(provider_id, str) and provider_id else None)
    numeric_usage = {k: usage[k] for k in _NUMERIC_KEYS
                     if isinstance(usage.get(k), (int, float))
                     and not isinstance(usage.get(k), bool)}
    return {
        'seq': seq,
        'kind': _normalize_kind(kind),
        'model': model,
        'provider_id': provider_id,
        'usage': numeric_usage,
        'provenance': {'source': 'compaction_usage',
                       'identity': f'compaction-{seq}'},
    }


def _aggregate_without_private(acc: dict) -> dict:
    """The legacy aggregate view: n_calls + numeric keys, no '_calls'."""
    return {k: v for k, v in acc.items() if k != _CALL_PRIVATE_KEY}


def record_compaction_usage(conv_id: str, usage: dict | None,
                            kind: str = 'summary') -> None:
    """Add one compaction LLM call's ``usage`` to the conversation's tally.

    Args:
        conv_id: Conversation ID (no-op when empty — stateless calls).
        usage:   The usage dict returned by ``dispatch_chat`` (may be None).
        kind:    Free-form label for logging (e.g. 'L2', 'advanced').

    Each REAL call also appends exactly one sanitized per-call record to
    the private ``_calls`` ledger (FINDING-CP001D-08), atomically with
    the aggregate update under the same lock.
    """
    if not conv_id or not isinstance(usage, dict):
        return
    normalized_kind = _normalize_kind(kind)
    with _lock:
        acc = _usage.setdefault(conv_id, {'n_calls': 0, _CALL_PRIVATE_KEY: []})
        acc['n_calls'] += 1
        for k in _NUMERIC_KEYS:
            v = usage.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                acc[k] = acc.get(k, 0) + v
        call = _sanitized_call(acc['n_calls'], usage, normalized_kind)
        acc[_CALL_PRIVATE_KEY].append(call)
    safe_usage = call['usage']
    logger.info('[CompactUsage] conv=%s +%s call: prompt=%s completion=%s',
                conv_id[:8] if conv_id else '?', normalized_kind,
                (safe_usage['prompt_tokens']
                 if 'prompt_tokens' in safe_usage
                 else safe_usage.get('input_tokens', 0)),
                (safe_usage['completion_tokens']
                 if 'completion_tokens' in safe_usage
                 else safe_usage.get('output_tokens', 0)))


def get_compaction_usage(conv_id: str) -> dict:
    """Return a copy of the accumulated compaction usage for ``conv_id``
    (empty dict if none). Aggregate shape only — private per-call ledger
    fields are filtered out."""
    if not conv_id:
        return {}
    with _lock:
        acc = _usage.get(conv_id)
        return dict(_aggregate_without_private(acc)) if acc else {}


def get_compaction_usage_calls(conv_id: str) -> list:
    """FINDING-CP001D-08: return the per-call provenance ledger for
    ``conv_id`` as fully DETACHED deep copies (empty list if none) —
    mutating a returned record (nested usage/provenance included) never
    touches the internal ledger (FINDING-CP001D-10)."""
    if not conv_id:
        return []
    with _lock:
        acc = _usage.get(conv_id)
        return copy.deepcopy(acc.get(_CALL_PRIVATE_KEY, [])) if acc else []


def pop_compaction_usage(conv_id: str) -> dict:
    """Return AND clear the accumulated compaction usage for ``conv_id``.
    Called by the orchestrator at task finalize so a reused conv_id does
    not double-count across turns. Aggregate shape only."""
    if not conv_id:
        return {}
    with _lock:
        acc = _usage.pop(conv_id, {}) or {}
        return _aggregate_without_private(acc)


def pop_compaction_usage_with_calls(conv_id: str) -> tuple:
    """FINDING-CP001D-08: atomically return AND clear (aggregate, calls)
    in ONE lock critical section — the drain can never leave one half
    behind. The returned calls are fully DETACHED deep copies
    (FINDING-CP001D-10)."""
    if not conv_id:
        return {}, []
    with _lock:
        acc = _usage.pop(conv_id, {}) or {}
        agg = _aggregate_without_private(acc)
        calls = copy.deepcopy(acc.get(_CALL_PRIVATE_KEY, []))
        return agg, calls


def reset_compaction_usage(conv_id: str) -> None:
    """Drop a conversation's compaction-usage tally (call on conv reset).
    Clears aggregate AND the per-call ledger together."""
    if not conv_id:
        return
    with _lock:
        _usage.pop(conv_id, None)
