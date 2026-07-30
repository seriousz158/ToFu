"""FINDING-001-09 / P2: usage-cache hits must be gated on a tool-schema signature.

The cached ``prompt_tokens`` prices the RECORD-time request — including the
tool schema that request carried. ``UsageCacheCounter`` historically ignored
the caller's ``tools`` on a hit, so a mid-conversation schema change (Apply-now
latch clear / latch disabled) made every consumer of the cache stale by the
WHOLE schema delta:

  * cached light schema + current heavy schema → under-count → the ``auto``
    12k activation gate (and the compaction gate) fire LATE or never;
  * cached heavy schema + current light schema → stale high count → gates
    fire EARLY.

Frozen fix semantics (CP-001A rework ruling):

  * ``_UsageEntry`` stores only the schema's SHA-256 signature — order-
    sensitive across the tool list, content-sensitive, dict-key-order
    insensitive, ``None`` ≡ ``[]``;
  * a hit requires signature equality; mismatch / missing / uncomputable →
    ``None`` so the resolver falls back to the local heuristic — never
    raising, never touching the shared cache;
  * the compaction token gate's same-schema behaviour is unchanged.
"""
from __future__ import annotations

import pytest

from lib.token_counter.api import count_tokens
from lib.token_counter.usage_cache import invalidate, record_usage

MODEL = 'gpt-4o-mini'

_LIGHT_TOOLS = [{
    'type': 'function',
    'function': {
        'name': 'read_files',
        'description': 'Read files from the workspace.',
        'parameters': {
            'type': 'object',
            'properties': {'paths': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['paths'],
            'additionalProperties': False,
        },
    },
}]

# Mirrors the matrix's big_schema: its JSON size alone crosses the 12k
# activation threshold on a heuristic count (~50k chars → ~16.6k tokens).
_HEAVY_TOOLS = [{
    'type': 'function',
    'function': {
        'name': 'big_schema',
        'description': 'D' * 50000,
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
}]

_MESSAGES = [{'role': 'user', 'content': 'Please analyze this file.'}]


def _record(conv_id: str, prompt_tokens: int, **kwargs) -> None:
    record_usage(conv_id, prompt_tokens=prompt_tokens, model=MODEL,
                 message_count=len(_MESSAGES), messages=_MESSAGES, **kwargs)


def _count(conv_id: str, tools) -> dict:
    return count_tokens(list(_MESSAGES), model=MODEL, tools=tools,
                        conv_id=conv_id, mode='usage_cache')


@pytest.mark.unit
def test_cached_light_current_heavy_is_not_underestimated():
    """Case 1: cached light-schema count must not suppress a heavy-schema
    estimate — neither via a missing signature (legacy entry) nor via a
    mismatched one."""
    conv_legacy, conv_signed = 'conv_f9_c1_legacy', 'conv_f9_c1_signed'
    try:
        # Legacy entry (recorded without a signature — signature MISSING).
        _record(conv_legacy, 5000)
        result = _count(conv_legacy, _HEAVY_TOOLS)
        assert result['method'] != 'usage_cache'
        assert result['tokens'] >= 12000

        # Signed entry whose signature does NOT match the current schema.
        from lib.token_counter.usage_cache import tool_schema_signature
        _record(conv_signed, 5000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        result = _count(conv_signed, _HEAVY_TOOLS)
        assert result['method'] != 'usage_cache'
        assert result['tokens'] >= 12000
    finally:
        invalidate(conv_legacy)
        invalidate(conv_signed)


@pytest.mark.unit
def test_cached_heavy_current_light_does_not_reuse_stale_high_value():
    """Case 2: a cached heavy-schema count must not leak into a light-schema
    estimate (premature activation / early compaction)."""
    conv_legacy, conv_signed = 'conv_f9_c2_legacy', 'conv_f9_c2_signed'
    try:
        _record(conv_legacy, 20000)
        result = _count(conv_legacy, _LIGHT_TOOLS)
        assert result['method'] != 'usage_cache'
        assert result['tokens'] < 12000

        from lib.token_counter.usage_cache import tool_schema_signature
        _record(conv_signed, 20000,
                tool_schema_sig=tool_schema_signature(_HEAVY_TOOLS))
        result = _count(conv_signed, _LIGHT_TOOLS)
        assert result['method'] != 'usage_cache'
        assert result['tokens'] < 12000
    finally:
        invalidate(conv_legacy)
        invalidate(conv_signed)


@pytest.mark.unit
def test_same_schema_dict_key_reorder_still_hits():
    """Case 3: the signature is dict-key-order INSENSITIVE — a semantically
    identical schema with reordered keys must still cache-hit."""
    from lib.token_counter.usage_cache import tool_schema_signature

    conv_id = 'conv_f9_c3'
    reordered = [{
        'function': {  # 'function' before 'type'; nested keys reordered too
            'parameters': {
                'additionalProperties': False,
                'required': ['paths'],
                'properties': {'paths': {'items': {'type': 'string'}, 'type': 'array'}},
                'type': 'object',
            },
            'description': 'Read files from the workspace.',
            'name': 'read_files',
        },
        'type': 'function',
    }]
    # Same dict CONTENT, different insertion order (dicts compare
    # order-insensitively, so prove the order difference via key lists).
    assert list(reordered[0].keys()) != list(_LIGHT_TOOLS[0].keys())
    assert reordered == _LIGHT_TOOLS
    try:
        _record(conv_id, 15000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        result = _count(conv_id, reordered)
        # ...but the SAME canonical schema → signature match → exact hit.
        assert result['method'] == 'usage_cache'
        assert result['tokens'] == 15000
    finally:
        invalidate(conv_id)


@pytest.mark.unit
def test_tool_order_or_content_change_misses_to_heuristic():
    """Case 4: list-order and content are both signature-sensitive."""
    from lib.token_counter.usage_cache import tool_schema_signature

    second_tool = {
        'type': 'function',
        'function': {
            'name': 'bash',
            'description': 'Run a shell command.',
            'parameters': {'type': 'object', 'properties': {},
                           'additionalProperties': False},
        },
    }
    base = _LIGHT_TOOLS + [second_tool]
    conv_order, conv_content = 'conv_f9_c4_order', 'conv_f9_c4_content'
    try:
        # Same tools, different LIST order → miss.
        _record(conv_order, 15000, tool_schema_sig=tool_schema_signature(base))
        result = _count(conv_order, [second_tool] + _LIGHT_TOOLS)
        assert result['method'] != 'usage_cache'
        assert result['tokens'] != 15000

        # Same order, one tool's content changed → miss.
        import copy
        mutated = copy.deepcopy(_LIGHT_TOOLS)
        mutated[0]['function']['description'] += ' (v2)'
        _record(conv_content, 15000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        result = _count(conv_content, mutated)
        assert result['method'] != 'usage_cache'
        assert result['tokens'] != 15000
    finally:
        invalidate(conv_order)
        invalidate(conv_content)


@pytest.mark.unit
def test_none_and_empty_list_are_the_same_signature():
    """Case 5: ``None`` ≡ ``[]`` — a no-tool record hits a no-tool count in
    both directions."""
    from lib.token_counter.usage_cache import tool_schema_signature

    conv_none, conv_empty = 'conv_f9_c5_none', 'conv_f9_c5_empty'
    try:
        _record(conv_none, 8000,
                tool_schema_sig=tool_schema_signature(None))
        result = _count(conv_none, [])
        assert result['method'] == 'usage_cache'
        assert result['tokens'] == 8000

        _record(conv_empty, 8000,
                tool_schema_sig=tool_schema_signature([]))
        result = _count(conv_empty, None)
        assert result['method'] == 'usage_cache'
        assert result['tokens'] == 8000
    finally:
        invalidate(conv_none)
        invalidate(conv_empty)


@pytest.mark.unit
def test_cache_control_annotation_does_not_change_signature():
    """P2 (2nd re-review): on cache-marker models ``build_body`` assigns the
    SHARED tool list to ``body['tools']`` and ``add_cache_breakpoints``
    annotates it in place (``function.cache_control`` on the last tool).
    The next round's ``body['tools']`` therefore arrives PRE-annotated,
    while round 1 recorded a pristine signature. ``cache_control`` is wire
    metadata, not schema content — the signature must normalize it away so
    the first same-schema hit is not refused."""
    import copy

    from lib.token_counter.usage_cache import tool_schema_signature

    annotated = copy.deepcopy(_LIGHT_TOOLS)
    annotated[-1] = {
        **annotated[-1],
        'function': {**annotated[-1]['function'],
                     'cache_control': {'type': 'ephemeral', 'ttl': '1h'}},
    }
    assert tool_schema_signature(annotated) == tool_schema_signature(_LIGHT_TOOLS)

    conv_id = 'conv_f9_p2_cache_control'
    try:
        # Round 1 records the PRISTINE signature...
        _record(conv_id, 15000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        # ...round 2 queries with the same list, now cache_control-annotated.
        result = _count(conv_id, annotated)
        assert result['method'] == 'usage_cache'
        assert result['tokens'] == 15000
    finally:
        invalidate(conv_id)


@pytest.mark.unit
def test_both_signatures_missing_still_misses():
    """P2 (3rd re-review): a hit requires BOTH signatures present AND equal.
    A signature-less (legacy) entry followed by an uncanonicalizable
    schema (lone surrogate) leaves both sides ``None`` — and ``None ==
    None`` must NOT be accepted as a match: the frozen rule is missing OR
    uncomputable → miss."""
    conv_id = 'conv_f9_p2_both_none'
    toxic = [{
        'type': 'function',
        'function': {
            'name': 'toxic',
            'description': chr(0xD800),  # lone high surrogate
            'parameters': {'type': 'object', 'properties': {},
                           'additionalProperties': False},
        },
    }]
    try:
        _record(conv_id, 15000)  # legacy entry: NO signature recorded
        result = _count(conv_id, toxic)  # uncomputable sig → must miss
        assert result['method'] != 'usage_cache'
        assert result['tokens'] != 15000
    finally:
        invalidate(conv_id)


@pytest.mark.unit
def test_parameter_named_cache_control_stays_signature_content():
    """P2 (3rd re-review): only the WIRE location — the per-tool
    ``function.cache_control`` key that ``add_cache_breakpoints``
    annotates — is normalized away. A tool whose parameter schema
    legitimately contains a ``cache_control`` property is real schema
    content: changing it must change the signature."""
    import copy

    from lib.token_counter.usage_cache import tool_schema_signature

    with_cc_param = copy.deepcopy(_LIGHT_TOOLS)
    with_cc_param[0]['function']['parameters']['properties']['cache_control'] = {
        'type': 'string'}
    changed = copy.deepcopy(with_cc_param)
    changed[0]['function']['parameters']['properties']['cache_control'] = {
        'type': 'integer'}
    sig_a = tool_schema_signature(with_cc_param)
    sig_b = tool_schema_signature(changed)
    assert sig_a is not None and sig_b is not None
    assert sig_a != sig_b  # parameter content must stay signed

    # ...while the wire location still normalizes (regression guard).
    annotated = copy.deepcopy(with_cc_param)
    annotated[-1] = {
        **annotated[-1],
        'function': {**annotated[-1]['function'],
                     'cache_control': {'type': 'ephemeral', 'ttl': '1h'}},
    }
    assert tool_schema_signature(annotated) == sig_a


@pytest.mark.unit
def test_lone_surrogate_signature_fails_soft():
    """P2 (re-review): a lone surrogate in the schema must not crash the
    signature. ``json.dumps(ensure_ascii=False)`` emits lone surrogates
    raw; the UTF-8 encode then raises UnicodeEncodeError. The signature
    must degrade to ``None`` (→ cache miss, heuristic fallback), never
    raise — ``_stream.py`` computes it unguarded before dispatch."""
    from lib.token_counter.usage_cache import tool_schema_signature

    toxic = [{
        'type': 'function',
        'function': {
            'name': 'toxic',
            'description': chr(0xD800),  # lone high surrogate
            'parameters': {'type': 'object', 'properties': {},
                           'additionalProperties': False},
        },
    }]
    assert tool_schema_signature(toxic) is None  # must NOT raise

    conv_id = 'conv_f9_p2_surrogate'
    try:
        _record(conv_id, 15000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        result = _count(conv_id, toxic)  # uncomputable sig → local fallback
        assert result['method'] != 'usage_cache'
        assert result['tokens'] > 0
    finally:
        invalidate(conv_id)


@pytest.mark.unit
def test_compaction_gate_same_schema_behaviour_unchanged():
    """Case 6: the compaction token gate still gets its usage-cache hit when
    the schema is unchanged, and degrades safely (no raise, real number)
    when it drifted."""
    from lib.tasks_pkg.compaction._tokens import _count_tokens_authoritative
    from lib.token_counter.usage_cache import tool_schema_signature

    conv_hit, conv_drift = 'conv_f9_c6_hit', 'conv_f9_c6_drift'
    task_hit = {'config': {'model': MODEL}, 'convId': conv_hit,
                '_tool_schema': _LIGHT_TOOLS}
    task_drift = {'config': {'model': MODEL}, 'convId': conv_drift,
                  '_tool_schema': _HEAVY_TOOLS}
    try:
        # Recorded with the SAME schema the gate will pass → exact hit.
        _record(conv_hit, 15000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        tokens, method = _count_tokens_authoritative(list(_MESSAGES), task_hit)
        assert method == 'usage_cache'
        assert tokens == 15000

        # Recorded light, gate sees heavy → no stale reuse; the gate still
        # returns a real count (heuristic path, never raises).
        _record(conv_drift, 5000,
                tool_schema_sig=tool_schema_signature(_LIGHT_TOOLS))
        tokens, method = _count_tokens_authoritative(list(_MESSAGES), task_drift)
        assert method != 'usage_cache'
        assert tokens >= 12000  # the heavy schema is priced by the fallback
    finally:
        invalidate(conv_hit)
        invalidate(conv_drift)
