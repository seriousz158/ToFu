"""Tier 1 "last-known-good" usage cache.

Inspired by **OpenCode** (packages/opencode/src/session/message-v2.ts)
and **Claude Code** (src/services/tokenEstimation.ts): after every
successful LLM call, the provider tells us the exact prompt-token
count in the response's ``usage`` block. That's authoritative — the
same number the billing system charges.

We cache the most recent ``usage`` per conversation, and next round
compute::

    estimated = last_usage.prompt_tokens + count_new_text_since()

This is nearly exact, zero network latency, zero heuristics. The
short delta between rounds is the only thing we need to estimate —
and we can use tiktoken on it to keep that estimate tight.

Concurrency: a simple dict-with-lock works fine. Entries age out
after ``USAGE_CACHE_TTL_SEC`` so stale data doesn't mislead a
days-old conversation.

Invalidation: ``record_usage()`` is called by ``lib/llm/stream.py``
after each streamed response. If the conversation compacts, the
caller should invalidate via ``invalidate(conv_id)``.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

from lib.log import get_logger

from .base import TokenCounter, iter_message_texts
from .config import USAGE_CACHE_TTL_SEC

logger = get_logger(__name__)


def _strip_cache_control(tools: Any) -> Any:
    """Drop ``cache_control`` ONLY at its wire location — the per-tool
    ``function`` dict, where ``add_cache_breakpoints`` annotates (and its
    Phase 0 strips) the SHARED list in place after dispatch. The same
    schema can therefore arrive pristine or annotated; both must hash
    identically. Anything deeper — e.g. a parameter PROPERTY literally
    named ``cache_control`` — is real schema content and stays signed
    (3rd re-review P2)."""
    if not isinstance(tools, list):
        return tools
    normalized = []
    for tool in tools:
        if (isinstance(tool, dict)
                and isinstance(tool.get('function'), dict)
                and 'cache_control' in tool['function']):
            tool = {**tool,
                    'function': {k: v for k, v in tool['function'].items()
                                 if k != 'cache_control'}}
        normalized.append(tool)
    return normalized


def tool_schema_signature(tools: Any) -> Optional[str]:
    """SHA-256 signature of a tool-schema list (FINDING-001-09).

    Canonical JSON form: order-sensitive ACROSS the tool list, content-
    sensitive, dict-key-order INSENSITIVE (``sort_keys``), with ``None``
    and ``[]`` equivalent (both hash the empty list). Transient
    ``cache_control`` markers are normalized away first — they are wire
    metadata added by ``add_cache_breakpoints``, not schema content.
    Returns ``None`` when the schema cannot be canonicalized — callers
    must treat that as "no trustworthy signature" and refuse the cache
    hit. Never raises.
    """
    try:
        blob = json.dumps(_strip_cache_control(tools or []), sort_keys=True,
                          ensure_ascii=False, separators=(',', ':'))
        # NOTE: the encode MUST live inside the try — json.dumps emits lone
        # surrogates raw (no validation), so a user-supplied schema carrying
        # e.g. '\ud800' dumps fine but raises UnicodeEncodeError here.
        return hashlib.sha256(blob.encode('utf-8')).hexdigest()
    except Exception:
        return None


# ───────────────────────────────────────────────────────────────────────────
# Storage
# ───────────────────────────────────────────────────────────────────────────

@dataclass
class _UsageEntry:
    prompt_tokens: int
    model: str
    ts: float
    # Number of messages at the time of the recording. Used to estimate
    # the delta for new messages appended since.
    message_count: int
    # Signature of the tail (role + first 120 chars of content) so we
    # can detect whether the tail changed vs. just grew.
    tail_signature: str
    # SHA-256 of the RECORD-time tool schema (see tool_schema_signature).
    # The cached prompt_tokens priced THAT schema; a hit is only valid
    # for a caller carrying the same one. None = unrecorded → no hit.
    tool_schema_sig: Optional[str] = None


_lock = threading.Lock()
_cache: dict[str, _UsageEntry] = {}


def _signature(messages: list, n_tail: int = 3) -> str:
    """Short signature of the last n_tail messages — used to detect
    whether the tail changed (e.g. a regenerate or edit) vs. simply
    had new messages appended."""
    parts = []
    for m in (messages or [])[-n_tail:]:
        role = m.get('role', '')
        content = m.get('content')
        if isinstance(content, str):
            s = content[:120]
        elif isinstance(content, list):
            s = ''
            for blk in content:
                if isinstance(blk, dict) and isinstance(blk.get('text'), str):
                    s = blk['text'][:120]
                    break
        else:
            s = ''
        parts.append(f'{role}:{s}')
    return '|'.join(parts)


def record_usage(conv_id: str, *,
                 prompt_tokens: int,
                 model: str,
                 message_count: int,
                 messages: Optional[list] = None,
                 tool_schema_sig: Optional[str] = None) -> None:
    """Record a successful API call's ``prompt_tokens`` for ``conv_id``.

    Called from ``lib/llm/stream.py`` after each stream completes.
    ``messages`` is the message list sent *in that call* — used to
    compute the tail signature for staleness detection.
    ``tool_schema_sig`` is the :func:`tool_schema_signature` of the
    PRISTINE tool schema sent in that call (computed before any
    cache_control / wire mutation); without it later hits are refused.
    """
    if not conv_id or not isinstance(prompt_tokens, int) or prompt_tokens < 0:
        return
    try:
        sig = _signature(messages or [])
        with _lock:
            _cache[conv_id] = _UsageEntry(
                prompt_tokens=prompt_tokens,
                model=model or '',
                ts=time.time(),
                message_count=max(0, message_count),
                tail_signature=sig,
                tool_schema_sig=tool_schema_sig,
            )
        logger.debug('[TokenCounter][UsageCache] conv=%s recorded %d tokens '
                     '(model=%s, msgs=%d)',
                     conv_id[:8], prompt_tokens, model, message_count)
    except Exception as e:
        logger.debug('[TokenCounter][UsageCache] record_usage failed: %s', e)


def invalidate(conv_id: str) -> None:
    """Drop the cached entry for ``conv_id`` (call after compaction)."""
    with _lock:
        _cache.pop(conv_id, None)


def _lookup(conv_id: str) -> Optional[_UsageEntry]:
    if not conv_id:
        return None
    with _lock:
        entry = _cache.get(conv_id)
    if entry is None:
        return None
    if time.time() - entry.ts > USAGE_CACHE_TTL_SEC:
        invalidate(conv_id)
        return None
    return entry


# ───────────────────────────────────────────────────────────────────────────
# Counter
# ───────────────────────────────────────────────────────────────────────────

class UsageCacheCounter(TokenCounter):
    """Reuse the authoritative ``prompt_tokens`` from the last API call.

    Works when:
      1. The caller passes ``conv_id``.
      2. We have a cached entry for that conv less than
         ``USAGE_CACHE_TTL_SEC`` old.
      3. The new message list starts with the same historical messages
         (i.e. we're only appending new turns, not editing/regenerating).
      4. The caller's current tool schema carries the SAME signature as
         the record-time one (FINDING-001-09): the cached number priced
         the record-time schema, so a changed/missing/uncomputable
         signature means the count is stale by the whole schema delta.

    When the tail signature of the first ``cached.message_count``
    messages matches what we recorded, we trust the cached number
    for the prefix and use the heuristic only for the appended delta.

    Accuracy: within 1-2 % of the real number for normal append-only
    turns; we explicitly return None (and let the next tier take over)
    when we detect that the prefix has changed.
    """

    name = 'usage_cache'
    confidence = 'exact'
    needs_network = False

    def supports(self, model: str) -> bool:
        return True  # model-agnostic

    def count(self, messages: list, *, model: str,
              system: Any = None, tools: Any = None,
              conv_id: Optional[str] = None,
              **kwargs) -> Optional[int]:
        if not conv_id:
            return None
        entry = _lookup(conv_id)
        if entry is None:
            return None

        # Safety: if the model changed between rounds, the tokenizer
        # changed too — our cached number is no longer trustworthy.
        if entry.model and model and _family(entry.model) != _family(model):
            logger.debug('[TokenCounter][UsageCache] model family changed '
                         '%s → %s, invalidating cache for conv=%s',
                         entry.model, model, conv_id[:8])
            return None

        # Safety (FINDING-001-09): the cached prompt_tokens priced the
        # RECORD-time tool schema. Reuse it only when BOTH signatures are
        # present AND equal — a changed (mid-conversation toolset toggle /
        # Apply-now / latch disabled), missing (legacy or signature-less
        # record) or uncomputable signature leaves the cached count stale
        # by the whole schema delta, which can suppress or prematurely
        # fire the token gates built on this estimate. Note ``None ==
        # None`` is NOT a match: two unverifiable schemas say nothing
        # about each other. Refuse the hit and let the resolver's next
        # LOCAL tier count the CURRENT request. Never raise; never clear
        # the shared cache — the entry stays valid for a later caller
        # with the old schema.
        current_sig = tool_schema_signature(tools)
        if (current_sig is None or entry.tool_schema_sig is None
                or current_sig != entry.tool_schema_sig):
            logger.debug('[TokenCounter][UsageCache] conv=%s tool-schema '
                         'signature mismatch/missing — refusing hit',
                         conv_id[:8])
            return None

        # Safety: messages must be at least as long as at recording time.
        if not messages or len(messages) < entry.message_count:
            return None

        # Safety: the tail of the recorded-at-time prefix must still
        # match. We cheaply verify with a signature of the messages up
        # to entry.message_count.
        prefix = messages[:entry.message_count]
        if _signature(prefix) != entry.tail_signature:
            # The conversation was edited mid-flight — e.g. a message
            # was regenerated or truncated. Don't trust the cache.
            return None

        # Estimate delta tokens for the appended suffix.
        from .heuristic import cheap_estimate_text
        suffix = messages[entry.message_count:]
        delta_tokens = 0
        for m in suffix:
            for txt in iter_message_texts([m]):
                delta_tokens += cheap_estimate_text(txt)

        # IMPORTANT: do NOT add the tool-schema / system-prompt cost here.
        # ``entry.prompt_tokens`` is the gateway's exact count for the
        # PREVIOUS request, which ALREADY included that round's tools +
        # system. The signature gate above guarantees the caller's schema
        # is identical to the record-time one, so counting it fresh and
        # adding it on top would DOUBLE-count the entire tool schema — on
        # a tool-heavy config that is tens of thousands of phantom tokens,
        # firing compaction early.
        # We only add the appended-suffix delta; system-prompt drift
        # between rounds remains negligible vs. that double-count risk.
        total = entry.prompt_tokens + delta_tokens
        logger.debug('[TokenCounter][UsageCache] conv=%s hit: %d (cached) + '
                     '%d (suffix) = %d',
                     conv_id[:8], entry.prompt_tokens, delta_tokens, total)
        return total


def _family(model: str) -> str:
    """Return a tokenizer-family key for cross-round validity check."""
    m = (model or '').lower()
    if 'claude' in m or 'anthropic' in m: return 'claude'
    if 'gpt-4o' in m or 'gpt-5' in m or 'o200k' in m: return 'o200k'
    if 'deepseek' in m: return 'deepseek'
    if 'gemini' in m: return 'gemini'
    if 'qwen' in m: return 'qwen'
    if 'doubao' in m: return 'doubao'
    if 'minimax' in m: return 'minimax'
    if 'glm' in m: return 'glm'
    return 'cl100k'


__all__ = ['UsageCacheCounter', 'record_usage', 'invalidate',
           'tool_schema_signature']
