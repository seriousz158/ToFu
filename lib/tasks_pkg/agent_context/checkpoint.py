"""CP-001B: task-local checkpoint candidates and the archive + rev-CAS apply.
CP-001C: receipt rehydrate with wire-bounded paging and terminal DEGRADED
Context-tool stripping.

Frozen behaviour (TASK-001 CP-001B IFG):

- ``context_checkpoint`` only validates arguments against the frozen Tool
  Schema (serialized size <= 65,536 bytes) and creates ONE task-local
  pending candidate. It never archives, never CASes and never modifies
  live messages.
- ``checkpoint_id = "cp1_" + SHA-256(canonical JSON(
  version/conv_id/task_id/tool_call_id/arguments))``. The same
  tool_call_id with the same arguments returns the SAME result (per-task
  ledger); the same id with different arguments is
  REJECTED(TOOL_CALL_ID_CONFLICT).
- One pending candidate at a time: extra calls are
  DEFERRED(CANDIDATE_PENDING); a non-ACTIVE task is
  DEFERRED(STATE_NOT_ACTIVE); a DEGRADED task is REJECTED(STATE_DEGRADED).
- The agent never supplies message ids, archive ids, indexes, ranges or
  delete positions — any argument outside the frozen schema is
  REJECTED(SCHEMA_VIOLATION).
- The framework — never the agent — selects the archivable segment: one
  completed historical turn's full assistant/tool run. system, user/meta,
  the current turn, existing APPLIED markers and raw assistant units with
  branches are pinned. Selection is max canonical byte size, ties to the
  earliest turn. Half pairs, orphan results, duplicated/empty tool_call
  ids and unfinished turns fail closed (ineligible).
- The two message forms stay distinct: prompt/live (assistant tool_calls +
  separate tool results) maps to conversation/raw (assistant.toolRounds)
  via the user-turn ordinal and the normalized user anchor. The prompt
  list is NEVER written to the database.
- The CacheBoundarySnapshot freezes version, source task/round, turn
  ordinal, prefix SHA-256, candidate SHA-256 and the following-user anchor
  SHA-256.
- ``scope_sha256`` is the PRD §9.2 identity scope — principal, normalized
  project identity, branch identity and the conversation ID — stable
  across tasks of one conversation (rehydrate recomputes and compares);
  it is deliberately NOT the per-task snapshot hash.
- Apply runs at the next round's top (before ROUND_START and compaction):
  re-verify single-writer, scope and the snapshot; archive the replaced
  raw assistant unit (trigger="agent_checkpoint", emit_event=False); then
  ONE UPDATE lands the raw rewrite AND the APPLIED marker
  (version/checkpoint_id/archive_id/source_task_id/source_round/
  scope_sha256/content_sha256) under a conversation-rev CAS. The first
  CAS miss allows exactly one reload/revalidate/rebuild reusing the same
  archive; a second miss is terminal.
- Only after CAS success: splice the local prompt messages, refresh the
  server message store, invalidate the usage cache.
- archive failure, pinned/tool-pair crossing at apply, snapshot/scope
  mismatch, single-writer loss, two CAS misses or any unclassified error
  enter the terminal DEGRADED state (activation.py blocks re-activation;
  the handler rejects new checkpoints). An orphan archive (no APPLIED
  marker) must never be rehydrated.
- ``context_rehydrate`` (CP-001C) restores one verified, bounded archive
  page per call. The unique APPLIED receipt in the persisted raw
  conversation is the only authority; the identity scope and the archive
  content SHA-256 are re-verified before any archive byte is returned.
  Pages are priced on the complete tool message the next round receives
  — the serialized ACCEPTED payload plus the fixed structural overhead,
  via the same ``cheap_estimate`` heuristic — never on the raw items'
  top-level fields or the JSON text alone — so nested ``toolRounds`` or
  provider-specific raw content cannot bypass ``max_tokens``. A first
  item over budget is REJECTED(FIRST_ITEM_EXCEEDS_BUDGET) with no state
  change; receipt/archive/cursor invariant failures are terminal
  (DEGRADED). Continuation cursors are task-local, single-use and bound
  to the receipt identity; restarting from page one expires the previous
  continuation normally. Each round returns at most ONE ACCEPTED page —
  further calls in the same round are REJECTED(ROUND_PAGE_LIMIT) without
  consuming, expiring or issuing any cursor — which keeps the page's L0
  round-aggregate budget exemption (``_BUDGET_EXEMPT_TOOLS``) bounded:
  replacing the page JSON with a disk preview would silently destroy the
  messages/next_cursor contract the model must receive.
- off mode stays fully inert: no Prompt / Tool Schema / L0-L3 / messages /
  store change.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import threading

from lib.log import get_logger
from lib.telemetry_export.canonical_json import (
    CanonicalizationError,
    canonical_json_bytes,
    canonical_sha256,
)
from lib.tasks_pkg.agent_context.activation import (
    DEGRADED_APPLY_ERROR,
    DEGRADED_ARCHIVE_FAILED,
    DEGRADED_CAS_EXHAUSTED,
    DEGRADED_REHYDRATE_INVARIANT,
    DEGRADED_SCOPE_MISMATCH,
    DEGRADED_SINGLE_WRITER_LOST,
    STATE_ACTIVE,
    STATE_DEGRADED,
    mark_degraded,
)
from lib.tasks_pkg.agent_context.tool_defs import (
    MAX_CHECKPOINT_PARAMS_BYTES,
    MAX_REHYDRATE_TOKENS,
    MIN_REHYDRATE_TOKENS,
    context_checkpoint_tool,
    context_rehydrate_tool,
)

logger = get_logger(__name__)

CANDIDATE_VERSION = 1
SNAPSHOT_VERSION = 1
MARKER_VERSION = 1
SCOPE_VERSION = 1
CHECKPOINT_ID_PREFIX = 'cp1_'

#: Field on a raw/prompt assistant message marking an APPLIED checkpoint.
MARKER_FIELD = '_agenticContextCheckpoint'

STATUS_ACCEPTED = 'ACCEPTED'
STATUS_REJECTED = 'REJECTED'
STATUS_DEFERRED = 'DEFERRED'

REJECT_ARGUMENTS_TOO_LARGE = 'ARGUMENTS_TOO_LARGE'
REJECT_SCHEMA_VIOLATION = 'SCHEMA_VIOLATION'
REJECT_TOOL_CALL_ID_CONFLICT = 'TOOL_CALL_ID_CONFLICT'
REJECT_STATE_DEGRADED = 'STATE_DEGRADED'
REJECT_RECEIPT_NOT_SMALLER = 'RECEIPT_NOT_SMALLER'
REJECT_CHECKPOINT_NOT_APPLIED = 'CHECKPOINT_NOT_APPLIED'
REJECT_ARCHIVE_UNAVAILABLE = 'ARCHIVE_UNAVAILABLE'
REJECT_REHYDRATE_INVARIANT = 'REHYDRATE_INVARIANT'
REJECT_CURSOR_MISMATCH = 'CURSOR_MISMATCH'
REJECT_CURSOR_EXPIRED = 'CURSOR_EXPIRED'
REJECT_FIRST_ITEM_EXCEEDS_BUDGET = 'FIRST_ITEM_EXCEEDS_BUDGET'
REJECT_ROUND_PAGE_LIMIT = 'ROUND_PAGE_LIMIT'

DEFER_STATE_NOT_ACTIVE = 'STATE_NOT_ACTIVE'
DEFER_CANDIDATE_PENDING = 'CANDIDATE_PENDING'
DEFER_NO_ELIGIBLE_SEGMENT = 'NO_ELIGIBLE_SEGMENT'

# Frozen schema facts, derived once from the tool definition (the single
# source) so validation can never drift from the advertised Tool Schema.
_CHECKPOINT_PARAMS = context_checkpoint_tool()['function']['parameters']
_REASON_ENUM = frozenset(
    _CHECKPOINT_PARAMS['properties']['reason']['enum'])
_CHECKPOINT_FIELD_TYPES = {
    name: spec.get('type')
    for name, spec in
    _CHECKPOINT_PARAMS['properties']['checkpoint']['properties'].items()
}
_REHYDRATE_PARAMS = context_rehydrate_tool()['function']['parameters']


# ══════════════════════════════════════════════════════════
#  Tool-call result plumbing (deterministic, ledger-backed)
# ══════════════════════════════════════════════════════════
def _result(status: str, code: str | None, detail: str | None,
            extra: dict | None = None) -> str:
    payload: dict = {'status': status}
    if code:
        payload['code'] = code
    if detail:
        payload['detail'] = detail
    if extra:
        payload.update(extra)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _record(ledger: dict, tool_call_id: str, args_sha: str | None,
            result: str) -> str:
    if args_sha is not None:
        ledger[tool_call_id] = {'args_sha256': args_sha, 'result': result}
    return result


def _canonical_args(fn_args):
    """``(canonical_bytes, sha256_hex)`` or ``(None, None)`` when the parsed
    arguments are not RFC-8785-representable (e.g. a NaN token)."""
    try:
        canonical = canonical_json_bytes(fn_args)
    except (CanonicalizationError, ValueError, TypeError):
        return None, None
    return canonical, hashlib.sha256(canonical).hexdigest()


def _validate_schema(fn_args) -> str | None:
    """Mirror the frozen Tool Schema exactly; return a violation or None."""
    if not isinstance(fn_args, dict):
        return 'arguments must be a JSON object'
    extra = sorted(set(fn_args) - {'reason', 'checkpoint'})
    if extra:
        return 'unknown argument(s): ' + ','.join(extra)
    if 'reason' not in fn_args:
        return 'missing required argument: reason'
    if 'checkpoint' not in fn_args:
        return 'missing required argument: checkpoint'
    reason = fn_args['reason']
    if not isinstance(reason, str) or reason not in _REASON_ENUM:
        return 'reason must be one of the frozen enum'
    checkpoint = fn_args['checkpoint']
    if not isinstance(checkpoint, dict):
        return 'checkpoint must be a JSON object'
    extra = sorted(set(checkpoint) - set(_CHECKPOINT_FIELD_TYPES))
    if extra:
        return 'unknown checkpoint field(s): ' + ','.join(extra)
    missing = sorted(set(_CHECKPOINT_FIELD_TYPES) - set(checkpoint))
    if missing:
        return 'missing checkpoint field(s): ' + ','.join(missing)
    for field, field_type in _CHECKPOINT_FIELD_TYPES.items():
        value = checkpoint[field]
        if field_type == 'string':
            if not isinstance(value, str):
                return f'checkpoint.{field} must be a string'
        else:
            if (not isinstance(value, list)
                    or any(not isinstance(item, str) for item in value)):
                return f'checkpoint.{field} must be an array of strings'
    return None


def _validate_rehydrate_schema(fn_args) -> str | None:
    """Validate the frozen context_rehydrate schema without accepting bool.

    Python considers ``bool`` an ``int``; the explicit type check keeps the
    advertised JSON integer contract from accepting ``true`` or ``false``.
    """
    if not isinstance(fn_args, dict):
        return 'arguments must be a JSON object'
    allowed = set(_REHYDRATE_PARAMS['properties'])
    extra = sorted(set(fn_args) - allowed)
    if extra:
        return 'unknown argument(s): ' + ','.join(extra)
    for name in _REHYDRATE_PARAMS['required']:
        if name not in fn_args:
            return f'missing required argument: {name}'
    if not isinstance(fn_args['checkpoint_id'], str):
        return 'checkpoint_id must be a string'
    if not isinstance(fn_args['reason'], str):
        return 'reason must be a string'
    if 'cursor' in fn_args and not isinstance(fn_args['cursor'], str):
        return 'cursor must be a string'
    max_tokens = fn_args['max_tokens']
    if (type(max_tokens) is not int
            or not MIN_REHYDRATE_TOKENS <= max_tokens <= MAX_REHYDRATE_TOKENS):
        return (f'max_tokens must be an integer in '
                f'[{MIN_REHYDRATE_TOKENS}, {MAX_REHYDRATE_TOKENS}]')
    return None


# ══════════════════════════════════════════════════════════
#  Segment selection (prompt/live form) and raw mapping
# ══════════════════════════════════════════════════════════
def _normalize_user_text(msg) -> str:
    """Anchor text of a user message in either form.

    Raw-side content is a plain string; a prompt-side multimodal user
    message carries block lists — only the text blocks anchor.
    """
    if not isinstance(msg, dict):
        return ''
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


def _is_meta_user(msg) -> bool:
    return (isinstance(msg, dict) and msg.get('role') == 'user'
            and bool(msg.get('_isMeta')))


def _segment_well_formed(segment) -> bool:
    """A completed turn's full assistant/tool run, or nothing.

    Only assistant/tool roles; every tool_call id non-empty and unique
    within the segment; every result matched to an id opened earlier in
    the segment; nothing left pending; no APPLIED markers or branches;
    and the turn must END with assistant prose (no trailing tool_calls).
    """
    if not segment:
        return False
    pending: set = set()
    seen: set = set()
    for msg in segment:
        if not isinstance(msg, dict):
            return False
        role = msg.get('role')
        if role == 'assistant':
            if MARKER_FIELD in msg or msg.get('branches'):
                return False
            for call in msg.get('tool_calls') or []:
                call_id = call.get('id') if isinstance(call, dict) else None
                if not call_id or call_id in seen:
                    return False
                seen.add(call_id)
                pending.add(call_id)
        elif role == 'tool':
            call_id = msg.get('tool_call_id')
            if not call_id or call_id not in pending:
                return False
            pending.discard(call_id)
        else:
            return False
    if pending:
        return False
    last = segment[-1]
    return last.get('role') == 'assistant' and not last.get('tool_calls')


def _eligible_prompt_spans(messages) -> list:
    """Eligible ``{ordinal, start, end, size}`` spans, best first.

    Turn boundaries are non-meta user messages; the CURRENT turn (after
    the last boundary) is pinned. Trailing meta-user injects belong to
    the next turn's context and stay outside the span. Sorted by max
    canonical byte size, ties to the earliest turn.
    """
    user_indices = [
        i for i, m in enumerate(messages)
        if isinstance(m, dict) and m.get('role') == 'user'
        and not m.get('_isMeta')
    ]
    spans = []
    for k in range(len(user_indices) - 1):
        start = user_indices[k] + 1
        end = user_indices[k + 1]
        while end > start and _is_meta_user(messages[end - 1]):
            end -= 1
        segment = messages[start:end]
        if not _segment_well_formed(segment):
            continue
        spans.append({
            'ordinal': k,
            'start': start,
            'end': end,
            'size': len(canonical_json_bytes(segment)),
        })
    spans.sort(key=lambda span: (-span['size'], span['ordinal']))
    return spans


def _raw_user_indices(raw) -> list:
    """Raw user-message positions, skipping what the transform skips."""
    return [
        i for i, m in enumerate(raw)
        if isinstance(m, dict) and m.get('role') == 'user'
        and not m.get('_isEndpointReview')
    ]


def _map_span_to_raw(span, messages, raw, raw_users):
    """Map one eligible prompt span to its raw assistant unit, or None.

    The mapping contract is the user-turn ordinal plus the normalized
    user anchor: the raw user at the span's ordinal must carry the same
    anchor text (undecorated) or be contained in the decorated prompt
    text (reply quotes / conversation references / inline PDF blocks are
    prepended or appended by the builder). The unit between the two raw
    anchors must be all-assistant, without branches or an APPLIED marker.
    """
    k = span['ordinal']
    if k + 1 >= len(raw_users):
        return None
    raw_user_idx = raw_users[k]
    raw_following_idx = raw_users[k + 1]
    prompt_anchor = _normalize_user_text(messages[span['start'] - 1])
    raw_anchor = _normalize_user_text(raw[raw_user_idx])
    following_anchor = _normalize_user_text(raw[raw_following_idx])
    if not raw_anchor or not prompt_anchor or not following_anchor:
        return None
    if raw_anchor != prompt_anchor and raw_anchor not in prompt_anchor:
        return None
    unit = raw[raw_user_idx + 1:raw_following_idx]
    if not unit:
        return None
    for msg in unit:
        if not isinstance(msg, dict) or msg.get('role') != 'assistant':
            return None
        if msg.get('branches') or MARKER_FIELD in msg:
            return None
    return {
        'user_anchor_sha256': canonical_sha256(raw_anchor),
        'following_anchor_sha256': canonical_sha256(following_anchor),
        'unit_sha256': canonical_sha256(unit),
    }


# ══════════════════════════════════════════════════════════
#  Candidate creation (context_checkpoint tool body)
# ══════════════════════════════════════════════════════════
def _compute_scope_sha256(task, conv_id: str) -> str:
    """PRD §9.2 identity scope: principal, normalized project identity,
    branch identity and the conversation ID.

    The scope must be STABLE across tasks of the same conversation — a
    later task's rehydrate recomputes it and compares against the marker
    — so it is deliberately NOT derived from the per-task
    CacheBoundarySnapshot. ``principal`` mirrors the profile scope
    resolved at task creation (the multi-user tenant id) and falls back
    to the chatui single-user row owner ``user_id:1``. Branch entries
    stay INACTIVE under the CP-001A single-writer proof, so candidates
    only ever exist on the main conversation timeline.
    """
    cfg = task.get('config') or {}
    principal = task.get('_profileScope') or 'user_id:1'
    project = (cfg.get('projectPath') or '').strip()
    if project:
        project = os.path.normpath(project)
    return canonical_sha256({
        'version': SCOPE_VERSION,
        'principal': principal,
        'project': project,
        'branch': 'main',
        'conv_id': conv_id,
    })


def _build_candidate(*, task, tool_call_id, fn_args, round_num, messages):
    """Select + map the archivable segment.

    Returns ``(candidate, None)`` on success, or ``(None, failure_code)``
    where the failure is DEFER_NO_ELIGIBLE_SEGMENT (nothing eligible /
    mappable) or REJECT_RECEIPT_NOT_SMALLER (the rendered receipt would
    not shrink the best eligible segment — spans are tried largest-first,
    so no smaller span could pass either).
    """
    spans = _eligible_prompt_spans(messages)
    if not spans:
        return None, DEFER_NO_ELIGIBLE_SEGMENT
    conv_id = task.get('convId') or ''
    if not conv_id:
        return None, DEFER_NO_ELIGIBLE_SEGMENT
    from lib.tasks_pkg.agent_context import store as _store
    loaded = _store.load_raw_conversation(conv_id)
    if not loaded:
        return None, DEFER_NO_ELIGIBLE_SEGMENT
    raw, _rev = loaded
    raw_users = _raw_user_indices(raw)
    for span in spans:
        mapping = _map_span_to_raw(span, messages, raw, raw_users)
        if mapping is None:
            continue
        snapshot = {
            'version': SNAPSHOT_VERSION,
            'source_task_id': task.get('id') or '',
            'source_round': int(round_num or 0),
            'turn_ordinal': span['ordinal'],
            'prefix_sha256': canonical_sha256(messages[:span['start']]),
            'candidate_sha256': canonical_sha256(
                messages[span['start']:span['end']]),
            'following_user_anchor_sha256': mapping['following_anchor_sha256'],
        }
        arguments = copy.deepcopy(fn_args)
        checkpoint_id = CHECKPOINT_ID_PREFIX + hashlib.sha256(
            canonical_json_bytes({
                'version': CANDIDATE_VERSION,
                'conv_id': conv_id,
                'task_id': task.get('id') or '',
                'tool_call_id': tool_call_id,
                'arguments': arguments,
            })).hexdigest()
        # Prompt-enlargement gate: the rewrite exists to SHRINK context.
        # Measure the receipt exactly as it will render (generous
        # archive-id / unit-count placeholders overestimate by a few
        # bytes) and refuse when it would not shrink the selected span.
        receipt_text = _render_receipt(
            {'checkpoint_id': checkpoint_id, 'arguments': arguments},
            '0' * 12, 999)
        receipt_wire = len(canonical_json_bytes(
            [{'role': 'assistant', 'content': receipt_text}]))
        if receipt_wire >= span['size']:
            return None, REJECT_RECEIPT_NOT_SMALLER
        return {
            'version': CANDIDATE_VERSION,
            'checkpoint_id': checkpoint_id,
            'conv_id': conv_id,
            'task_id': task.get('id') or '',
            'tool_call_id': tool_call_id,
            'arguments': arguments,
            'status': 'PENDING',
            'snapshot': snapshot,
            'scope_sha256': _compute_scope_sha256(task, conv_id),
            'prompt_span': [span['start'], span['end']],
            'raw_unit_sha256': mapping['unit_sha256'],
            'raw_user_anchor_sha256': mapping['user_anchor_sha256'],
        }, None
    return None, DEFER_NO_ELIGIBLE_SEGMENT


def checkpoint_tool_result(*, task, tool_call_id, fn_args, round_num) -> str:
    """The ``context_checkpoint`` tool body: validate + create a candidate.

    Returns the deterministic tool-result JSON string. Never archives,
    never CASes, never mutates the live messages.

    The whole body runs under a task-local lock: ``context_checkpoint``
    is not a serial-write tool, so two calls in one batch execute on the
    pipeline's PARALLEL pool, and the streaming pre-executor adds another
    lane. The ledger check, the single-pending check and the candidate
    store must be one atomic section or two concurrent calls can both
    ACCEPT (one silently overwriting the other's candidate).
    """
    lock = task.setdefault('_agenticContextCheckpointLock', threading.Lock())
    with lock:
        return _checkpoint_tool_result_locked(
            task=task, tool_call_id=tool_call_id, fn_args=fn_args,
            round_num=round_num)


def _checkpoint_tool_result_locked(*, task, tool_call_id, fn_args,
                                   round_num) -> str:
    ledger = task.setdefault('_agenticContextCheckpointCalls', {})
    canonical, args_sha = _canonical_args(fn_args)

    if args_sha is not None:
        entry = ledger.get(tool_call_id)
        if entry is not None:
            if entry['args_sha256'] == args_sha:
                return entry['result']
            # Do NOT record: the original entry must keep answering the
            # original arguments with the original result, and a replay of
            # THESE arguments deterministically recomputes this conflict.
            return _result(
                STATUS_REJECTED, REJECT_TOOL_CALL_ID_CONFLICT,
                'tool_call_id was already used with different arguments')
    else:
        return _result(STATUS_REJECTED, REJECT_SCHEMA_VIOLATION,
                       'arguments are not canonical-JSON representable')

    state = task.get('_agenticContextState')
    if state == STATE_DEGRADED:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_STATE_DEGRADED,
            'agentic context is DEGRADED for this task '
            f"({task.get('_agenticContextDegradedReason') or 'unknown'})"))
    if state != STATE_ACTIVE:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_DEFERRED, DEFER_STATE_NOT_ACTIVE,
            'agentic context is not ACTIVE for this task'))

    if len(canonical) > MAX_CHECKPOINT_PARAMS_BYTES:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_ARGUMENTS_TOO_LARGE,
            f'serialized arguments are {len(canonical)} bytes '
            f'(limit {MAX_CHECKPOINT_PARAMS_BYTES})'))

    schema_error = _validate_schema(fn_args)
    if schema_error is not None:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_SCHEMA_VIOLATION, schema_error))

    if task.get('_agenticContextCandidate') is not None:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_DEFERRED, DEFER_CANDIDATE_PENDING,
            'a checkpoint candidate is already pending'))

    messages = task.get('_compact_messages') or task.get('messages') or []
    try:
        candidate, failure = _build_candidate(
            task=task, tool_call_id=tool_call_id, fn_args=fn_args,
            round_num=round_num, messages=messages)
    except Exception as e:
        # PRD §11: an unclassified Handler exception is TERMINAL, not a
        # routine deferral — a store/canonicalization fault must never be
        # disguised as "no eligible segment" while the task stays ACTIVE.
        logger.warning('[AgenticContext] candidate creation raised, '
                       'entering DEGRADED: %s', e, exc_info=True)
        mark_degraded(task, DEGRADED_APPLY_ERROR)
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_STATE_DEGRADED,
            f'agentic context is DEGRADED for this task '
            f'({DEGRADED_APPLY_ERROR})'))
    if candidate is None:
        if failure == REJECT_RECEIPT_NOT_SMALLER:
            return _record(ledger, tool_call_id, args_sha, _result(
                STATUS_REJECTED, REJECT_RECEIPT_NOT_SMALLER,
                'the rendered receipt would not shrink the selected '
                'segment — compact the checkpoint or let the history grow'))
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_DEFERRED, DEFER_NO_ELIGIBLE_SEGMENT,
            'no eligible completed historical turn'))

    task['_agenticContextCandidate'] = candidate
    logger.info('[AgenticContext] task=%s candidate=%s ACCEPTED turn=%s '
                'span=%s (%d bytes)',
                (task.get('id') or '')[:8], candidate['checkpoint_id'][:16],
                candidate['snapshot']['turn_ordinal'],
                candidate['prompt_span'],
                len(canonical_json_bytes(
                    messages[candidate['prompt_span'][0]:
                             candidate['prompt_span'][1]])))
    return _record(ledger, tool_call_id, args_sha, _result(
        STATUS_ACCEPTED, None, None, extra={
            'checkpoint_id': candidate['checkpoint_id'],
            'turn_ordinal': candidate['snapshot']['turn_ordinal'],
            'segment_messages': candidate['prompt_span'][1]
            - candidate['prompt_span'][0],
            'applies_at': 'next_round_boundary',
        }))


def _find_applied_marker(raw, checkpoint_id: str, expected_scope: str):
    """Return the unique verified APPLIED marker for this checkpoint.

    The persisted raw conversation is the only reliable source here: the
    prompt transform intentionally removes internal marker metadata before a
    later task receives its live prompt.
    """
    matches = []
    for message in raw or []:
        if not isinstance(message, dict) or MARKER_FIELD not in message:
            continue
        marker = message.get(MARKER_FIELD)
        if isinstance(marker, dict) and marker.get('checkpoint_id') == checkpoint_id:
            if message.get('role') != 'assistant':
                return None, REJECT_REHYDRATE_INVARIANT
            matches.append(marker)
    if not matches:
        return None, REJECT_CHECKPOINT_NOT_APPLIED
    if len(matches) != 1:
        return None, REJECT_REHYDRATE_INVARIANT
    marker = matches[0]
    archive_id = marker.get('archive_id')
    if (marker.get('version') != MARKER_VERSION
            or marker.get('status') != 'APPLIED'
            or marker.get('checkpoint_id') != checkpoint_id
            or type(archive_id) is not int or archive_id <= 0
            or not isinstance(marker.get('scope_sha256'), str)
            or not isinstance(marker.get('content_sha256'), str)
            or marker.get('scope_sha256') != expected_scope):
        return None, REJECT_REHYDRATE_INVARIANT
    return marker, None


def _rehydrate_invariant_result(task, ledger, tool_call_id, args_sha,
                                code: str, detail: str) -> str:
    mark_degraded(task, DEGRADED_REHYDRATE_INVARIANT)
    return _record(ledger, tool_call_id, args_sha,
                   _result(STATUS_REJECTED, code, detail))


def _cursor_mismatch_result(task, ledger, tool_call_id, args_sha,
                            detail: str) -> str:
    return _rehydrate_invariant_result(
        task, ledger, tool_call_id, args_sha, REJECT_CURSOR_MISMATCH, detail)


def _expire_pending_rehydrate_cursors(task: dict, cursors: dict,
                                      checkpoint_id: str) -> None:
    """A caller that explicitly restarts a checkpoint expires its continuations.

    This creates a deterministic normal-expiry path without a wall-clock or
    conversation-wide TTL lock.  Consumed cursors intentionally remain a
    mismatch: only an unconsumed cursor superseded by an explicit restart of
    the same checkpoint is a normal expiry.
    """
    expired = task.setdefault('_agenticContextExpiredRehydrateCursors', {})
    for cursor, record in list(cursors.items()):
        if (isinstance(record, dict) and not record.get('consumed')
                and record.get('checkpoint_id') == checkpoint_id):
            expired[cursor] = True
            del cursors[cursor]


def _new_rehydrate_cursor(cursors: dict, expired: dict) -> str:
    while True:
        cursor = secrets.token_urlsafe(24)
        if cursor not in cursors and cursor not in expired:
            return cursor


def _has_live_continuation(task, cursors: dict, conv_id: str,
                           checkpoint_id: str) -> bool:
    """An unconsumed task-local continuation for THIS checkpoint exists.

    Such a cursor could only have been issued after this task verified the
    APPLIED receipt, so it proves the receipt existed — regardless of what
    the current call carries (the cursor itself, a forged one, or none).
    Consumed cursors and cursors of other tasks, conversations or
    checkpoints are no proof; expired cursors no longer live in ``cursors``.
    """
    for record in cursors.values():
        if (isinstance(record, dict) and not record.get('consumed')
                and record.get('task_id') == task.get('id')
                and record.get('conv_id') == conv_id
                and record.get('checkpoint_id') == checkpoint_id):
            return True
    return False


def _rehydrate_tool_result_locked(*, task, tool_call_id, fn_args,
                                  round_num, ledger, args_sha) -> str:
    entry = ledger.get(tool_call_id) if args_sha is not None else None
    if entry is not None:
        if entry['args_sha256'] == args_sha:
            return entry['result']
        return _result(STATUS_REJECTED, REJECT_TOOL_CALL_ID_CONFLICT,
                       'tool_call_id was already used with different arguments')
    if args_sha is None:
        return _result(STATUS_REJECTED, REJECT_SCHEMA_VIOLATION,
                       'arguments are not canonical-JSON representable')

    state = task.get('_agenticContextState')
    if state == STATE_DEGRADED:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_STATE_DEGRADED,
            'agentic context is DEGRADED for this task '
            f"({task.get('_agenticContextDegradedReason') or 'unknown'})"))
    if state != STATE_ACTIVE:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_DEFERRED, DEFER_STATE_NOT_ACTIVE,
            'agentic context is not ACTIVE for this task'))

    schema_error = _validate_rehydrate_schema(fn_args)
    if schema_error is not None:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_SCHEMA_VIOLATION, schema_error))

    conv_id = task.get('convId') or ''
    if not conv_id:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_CHECKPOINT_NOT_APPLIED,
            'task has no conversation identity'))

    checkpoint_id = fn_args['checkpoint_id']
    cursor = fn_args.get('cursor')
    cursors = task.setdefault('_agenticContextRehydrateCursors', {})
    expired = task.setdefault('_agenticContextExpiredRehydrateCursors', {})
    cursor_record = cursors.get(cursor) if cursor is not None else None
    cursor_problem = None
    if isinstance(cursor_record, dict):
        if cursor_record.get('consumed'):
            cursor_problem = 'cursor was already consumed by a different tool call'
        elif (cursor_record.get('task_id') != task.get('id')
              or cursor_record.get('conv_id') != conv_id
              or cursor_record.get('checkpoint_id') != checkpoint_id):
            cursor_problem = (
                'cursor does not match this task, conversation, or checkpoint')

    # The APPLIED receipt is the only rehydrate authority. Validate it before
    # examining an untrusted cursor so a missing/orphan receipt without a
    # task-local cursor remains the normal CHECKPOINT_NOT_APPLIED outcome and
    # never reaches archive storage. A live task-local continuation proves
    # this task already verified the receipt — whether or not the current
    # call carries it — so losing the receipt (or the raw conversation
    # carrying it) afterwards is a terminal receipt/cursor invariant
    # failure, not a normal miss.
    from lib.tasks_pkg.agent_context import store as _store
    loaded = _store.load_raw_conversation(conv_id)
    if not loaded:
        if cursor_problem is not None:
            return _cursor_mismatch_result(
                task, ledger, tool_call_id, args_sha, cursor_problem)
        if _has_live_continuation(task, cursors, conv_id, checkpoint_id):
            return _rehydrate_invariant_result(
                task, ledger, tool_call_id, args_sha,
                REJECT_REHYDRATE_INVARIANT,
                'a task-local continuation cursor exists but the live '
                'conversation can no longer be loaded')
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_CHECKPOINT_NOT_APPLIED,
            'no live conversation receipt exists for this checkpoint'))
    raw, _rev = loaded
    expected_scope = _compute_scope_sha256(task, conv_id)
    marker, marker_error = _find_applied_marker(raw, checkpoint_id, expected_scope)
    if marker_error == REJECT_CHECKPOINT_NOT_APPLIED:
        # A known, task-local cursor can prove that its checkpoint id or
        # consumption was altered even if the altered id has no marker.
        if cursor_problem is not None:
            return _cursor_mismatch_result(
                task, ledger, tool_call_id, args_sha, cursor_problem)
        if _has_live_continuation(task, cursors, conv_id, checkpoint_id):
            return _rehydrate_invariant_result(
                task, ledger, tool_call_id, args_sha,
                REJECT_REHYDRATE_INVARIANT,
                'a task-local continuation cursor exists but the APPLIED '
                'receipt is no longer present')
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_CHECKPOINT_NOT_APPLIED,
            'no unique APPLIED receipt exists for this checkpoint'))
    if marker_error is not None:
        return _rehydrate_invariant_result(
            task, ledger, tool_call_id, args_sha, marker_error,
            'APPLIED receipt failed its invariant validation')

    archive_id = marker['archive_id']
    if cursor is not None:
        if cursor in expired:
            return _record(ledger, tool_call_id, args_sha, _result(
                STATUS_REJECTED, REJECT_CURSOR_EXPIRED,
                'cursor was superseded by a restart from page one'))
        cursor_record = cursors.get(cursor)
        if not isinstance(cursor_record, dict):
            return _cursor_mismatch_result(
                task, ledger, tool_call_id, args_sha,
                'cursor is unknown for this task')
        if cursor_problem is not None:
            return _cursor_mismatch_result(
                task, ledger, tool_call_id, args_sha, cursor_problem)
    if cursor_record is not None:
        offset = cursor_record.get('offset')
        if (cursor_record.get('archive_id') != archive_id
                or cursor_record.get('scope_sha256') != marker['scope_sha256']
                or cursor_record.get('content_sha256') != marker['content_sha256']
                or type(offset) is not int or offset < 0):
            return _cursor_mismatch_result(
                task, ledger, tool_call_id, args_sha,
                'cursor receipt or offset does not match the APPLIED marker')
    else:
        offset = 0

    archive = _store.load_transcript_archive(archive_id, conv_id)
    if archive is None:
        return _rehydrate_invariant_result(
            task, ledger, tool_call_id, args_sha, REJECT_ARCHIVE_UNAVAILABLE,
            'APPLIED receipt archive is unavailable for this conversation')
    if not isinstance(archive, list) or not archive:
        return _rehydrate_invariant_result(
            task, ledger, tool_call_id, args_sha, REJECT_REHYDRATE_INVARIANT,
            'APPLIED receipt archive is not a non-empty transcript list')
    try:
        content_sha256 = canonical_sha256(archive)
    except (CanonicalizationError, ValueError, TypeError):
        return _rehydrate_invariant_result(
            task, ledger, tool_call_id, args_sha, REJECT_REHYDRATE_INVARIANT,
            'APPLIED receipt archive cannot be canonically verified')
    if content_sha256 != marker['content_sha256']:
        return _rehydrate_invariant_result(
            task, ledger, tool_call_id, args_sha, REJECT_REHYDRATE_INVARIANT,
            'APPLIED receipt archive content hash does not match')
    if offset >= len(archive):
        return _cursor_mismatch_result(
            task, ledger, tool_call_id, args_sha,
            'cursor offset is outside the verified archive')

    max_tokens = fn_args['max_tokens']
    page = []
    page_tokens = 0
    next_offset = offset
    for message in archive[offset:]:
        candidate_page = page + [message]
        candidate_tokens = _rehydrate_page_wire_tokens(
            candidate_page, checkpoint_id)
        if candidate_tokens > max_tokens:
            if not page:
                return _record(ledger, tool_call_id, args_sha, _result(
                    STATUS_REJECTED, REJECT_FIRST_ITEM_EXCEEDS_BUDGET,
                    'the first complete archive item exceeds max_tokens'))
            break
        page = candidate_page
        page_tokens = candidate_tokens
        next_offset += 1

    # FINDING-CP001C-01: at most one ACCEPTED page per round. The L0
    # round-aggregate budget exempts ``context_rehydrate`` (a disk preview
    # would silently destroy the messages/next_cursor paging contract),
    # and this cap is what keeps that exemption bounded: one round adds at
    # most one wire-priced page. The check sits AFTER paging, so a budget
    # rejection never spends the round's slot, and BEFORE any cursor
    # consumption or expiry, so a capped call leaves continuation state
    # untouched and the same call succeeds in a later round.
    round_key = int(round_num or 0)
    accepted_pages = task.setdefault('_agenticContextRehydrateRoundPages', {})
    if round_key in accepted_pages:
        return _record(ledger, tool_call_id, args_sha, _result(
            STATUS_REJECTED, REJECT_ROUND_PAGE_LIMIT,
            'an ACCEPTED rehydrate page was already returned in this round; '
            'retry in the next round'))

    # The reported token count is the same wire upper bound the budget
    # check enforced, so ``returned_tokens <= max_tokens`` holds for every
    # ACCEPTED page by construction.
    returned_tokens = page_tokens
    complete = next_offset == len(archive)
    if cursor_record is not None:
        cursor_record['consumed'] = True
    else:
        _expire_pending_rehydrate_cursors(task, cursors, checkpoint_id)

    payload = {
        'status': STATUS_ACCEPTED,
        'checkpoint_id': checkpoint_id,
        'messages': copy.deepcopy(page),
        'returned_tokens': returned_tokens,
        'complete': complete,
    }
    if not complete:
        next_cursor = _new_rehydrate_cursor(cursors, expired)
        cursors[next_cursor] = {
            'task_id': task.get('id'),
            'conv_id': conv_id,
            'checkpoint_id': checkpoint_id,
            'archive_id': archive_id,
            'scope_sha256': marker['scope_sha256'],
            'content_sha256': marker['content_sha256'],
            'offset': next_offset,
            'consumed': False,
            'issued_round': int(round_num or 0),
        }
        payload['next_cursor'] = next_cursor
    accepted_pages[round_key] = tool_call_id
    return _record(ledger, tool_call_id, args_sha,
                   json.dumps(payload, ensure_ascii=False, sort_keys=True))


#: Wire-budget placeholders keep the measured payload shape at its upper
#: bound: ``returned_tokens`` never exceeds ``MAX_REHYDRATE_TOKENS`` (an
#: accepted page must fit the caller's budget, itself capped there), and a
#: continuation cursor is always 32 urlsafe chars
#: (``secrets.token_urlsafe(24)``). A not-complete page carries one more
#: field than a complete one, so measuring the not-complete shape covers
#: both.
_RETURNED_TOKENS_PLACEHOLDER = MAX_REHYDRATE_TOKENS
_CURSOR_PLACEHOLDER = '0' * 32


def _rehydrate_page_wire_tokens(page, checkpoint_id: str) -> int:
    """Upper-bound token cost of returning ``page`` as the tool result.

    The raw conversation form stores tool calls and results in nested
    fields (``assistant.toolRounds`` and any provider-specific payloads)
    that the message-walking estimators never see, so pricing the raw
    items directly can under-count the real tool result by orders of
    magnitude. The budget is therefore priced on the COMPLETE tool message
    the next round receives — the serialized ACCEPTED payload as the tool
    content, estimated with the same ``cheap_estimate`` heuristic the
    request assembly applies, including its fixed structural overhead.
    Every returned byte contributes, however deeply it is nested, and the
    declared budget is the price the model actually pays.
    """
    from lib.token_counter.heuristic import cheap_estimate

    payload = {
        'status': STATUS_ACCEPTED,
        'checkpoint_id': checkpoint_id,
        'messages': page,
        'returned_tokens': _RETURNED_TOKENS_PLACEHOLDER,
        'complete': False,
        'next_cursor': _CURSOR_PLACEHOLDER,
    }
    return cheap_estimate([{
        'role': 'tool',
        'tool_call_id': 'call_rehydrate_page',
        'content': json.dumps(payload, ensure_ascii=False, sort_keys=True),
    }])


def rehydrate_tool_result(*, task, tool_call_id, fn_args, round_num) -> str:
    """Restore one verified, bounded archive page under the task-local lock."""
    ledger = None
    args_sha = None
    try:
        _canonical, args_sha = _canonical_args(fn_args)
        lock = task.setdefault('_agenticContextCheckpointLock', threading.Lock())
        with lock:
            ledger = task.setdefault('_agenticContextRehydrateCalls', {})
            return _rehydrate_tool_result_locked(
                task=task, tool_call_id=tool_call_id, fn_args=fn_args,
                round_num=round_num, ledger=ledger, args_sha=args_sha)
    except Exception as e:
        logger.warning('[AgenticContext] rehydrate failed closed: %s', e,
                       exc_info=True)
        mark_degraded(task, DEGRADED_APPLY_ERROR)
        result = _result(
            STATUS_REJECTED, REJECT_STATE_DEGRADED,
            f'agentic context is DEGRADED for this task '
            f'({DEGRADED_APPLY_ERROR})')
        if not isinstance(ledger, dict):
            existing = task.get('_agenticContextRehydrateCalls')
            ledger = existing if isinstance(existing, dict) else {}
            task['_agenticContextRehydrateCalls'] = ledger
        return _record(ledger, tool_call_id, args_sha, result)


# ══════════════════════════════════════════════════════════
#  Apply: archive → rev-CAS rewrite + APPLIED marker
# ══════════════════════════════════════════════════════════
def _verify_raw_mapping(candidate, raw):
    """Re-derive the raw unit span on a FRESH load and verify the snapshot.

    Returns ``(unit_start, unit_end)`` on success, ``None`` on any drift
    (ordinal/anchor/unit hash mismatch, non-assistant rows, branches or a
    marker appearing inside the unit). Indices are always re-derived from
    the fresh raw — never reused from candidate time.
    """
    raw_users = _raw_user_indices(raw)
    k = candidate['snapshot']['turn_ordinal']
    if k + 1 >= len(raw_users):
        return None
    raw_user_idx = raw_users[k]
    raw_following_idx = raw_users[k + 1]
    if (canonical_sha256(_normalize_user_text(raw[raw_user_idx]))
            != candidate['raw_user_anchor_sha256']):
        return None
    if (canonical_sha256(_normalize_user_text(raw[raw_following_idx]))
            != candidate['snapshot']['following_user_anchor_sha256']):
        return None
    unit = raw[raw_user_idx + 1:raw_following_idx]
    if not unit:
        return None
    for msg in unit:
        if not isinstance(msg, dict) or msg.get('role') != 'assistant':
            return None
        if msg.get('branches') or MARKER_FIELD in msg:
            return None
    if canonical_sha256(unit) != candidate['raw_unit_sha256']:
        return None
    return raw_user_idx + 1, raw_following_idx


def _render_receipt(candidate, archive_id, unit_len: int) -> str:
    """The marker's visible content: the agent's structured checkpoint,
    compactly rendered so the model keeps it in context."""
    args = candidate['arguments']
    checkpoint = args['checkpoint']

    def _join(items) -> str:
        return ' | '.join(items) if items else '-'

    lines = [
        f"[CONTEXT CHECKPOINT {candidate['checkpoint_id']} APPLIED — "
        f'{unit_len} raw assistant message(s) archived as '
        f'transcript_archive #{archive_id}]',
        f"Goal: {checkpoint['goal']}",
        f"Stable facts: {_join(checkpoint['stable_facts'])}",
        f"Decisions: {_join(checkpoint['decisions'])}",
        f"Completed: {_join(checkpoint['completed'])}",
        f"Open items: {_join(checkpoint['open_items'])}",
        f"Next action: {checkpoint['next_action']}",
        f"Reason: {args['reason']}",
        'If archived details are needed, call context_rehydrate with '
        f"checkpoint_id={candidate['checkpoint_id']}.",
    ]
    return '\n'.join(lines)


def _build_marker(candidate, archive_id, content_sha256, unit_len) -> dict:
    """The raw assistant unit's replacement: receipt + APPLIED receipt."""
    snapshot = candidate['snapshot']
    return {
        'role': 'assistant',
        'content': _render_receipt(candidate, archive_id, unit_len),
        MARKER_FIELD: {
            'version': MARKER_VERSION,
            'status': 'APPLIED',
            'checkpoint_id': candidate['checkpoint_id'],
            'archive_id': int(archive_id),
            'source_task_id': snapshot['source_task_id'],
            'source_round': snapshot['source_round'],
            'scope_sha256': candidate['scope_sha256'],
            'content_sha256': content_sha256,
        },
    }


def _single_writer_lost(task, cfg, messages) -> bool:
    """Re-execute the CP-001A single-writer proof for THIS task, right now.

    PRD §7 requires the proof at EVERY history rewrite, not just at apply
    entry: the archive write and a lost CAS race both take time in which a
    sibling task can go live, so the proof is re-run after the archive
    (before the first CAS) and after a CAS miss (before the single
    permitted retry). The proof includes condition 4 — no unclosed
    tool_call/tool_result anywhere on the timeline (an unclosed pair in
    the legal, hash-unverified tail means the boundary is not clean).
    """
    if task.get('_agenticContextState') != STATE_ACTIVE:
        return True
    from lib.tasks_pkg.agent_context.activation import (
        _check_single_writer, _has_unclosed_tool_pair)
    if _check_single_writer(task, cfg) is not None:
        return True
    return _has_unclosed_tool_pair(messages)


def _pre_cas_proof_lost(task, cfg, conv_id, candidate, messages) -> bool:
    """Re-run the FULL single-writer proof immediately before a CAS.

    PRD §7/§9.1: state, latest-task/sibling, scope AND the prompt snapshot
    are all re-verified after the archive (before the first CAS) and after
    the reload (before the single permitted retry CAS). The raw mapping is
    NOT re-checked here — it stays arbitrated by the rev token: a
    concurrent raw write bumps rev and forces the bounded retry, which
    re-verifies the mapping fresh. Any lost proof is terminal: the caller
    degrades SINGLE_WRITER_LOST and no CAS runs.
    """
    snapshot = candidate['snapshot']
    start, end = candidate['prompt_span']
    if _single_writer_lost(task, cfg, messages):
        return True
    if _compute_scope_sha256(task, conv_id) != candidate['scope_sha256']:
        return True
    if (canonical_sha256(messages[:start]) != snapshot['prefix_sha256']
            or canonical_sha256(messages[start:end])
            != snapshot['candidate_sha256']):
        return True
    return False


def maybe_apply_context_checkpoint(*, task, cfg, messages, round_num) -> bool:
    """Apply the pending candidate at a clean round boundary.

    Inert fast path when no candidate is pending (off mode untouched).
    Never raises: any unclassified error degrades the feature, not the
    task. Returns True only when the CAS landed and the local rewrite
    completed. Shares the tool body's task-local lock so a candidate can
    never appear or be consumed mid-apply.
    """
    if task.get('_agenticContextCandidate') is None:
        return False
    lock = task.setdefault('_agenticContextCheckpointLock', threading.Lock())
    with lock:
        candidate = task.get('_agenticContextCandidate')
        if candidate is None:
            return False
        try:
            return _apply_candidate(
                task=task, cfg=cfg, messages=messages, candidate=candidate,
                round_num=round_num)
        except Exception as e:
            logger.warning('[AgenticContext] apply failed closed: %s', e,
                           exc_info=True)
            mark_degraded(task, DEGRADED_APPLY_ERROR)
            return False


def _apply_candidate(*, task, cfg, messages, candidate, round_num) -> bool:
    conv_id = candidate.get('conv_id') or ''
    snapshot = candidate['snapshot']
    start, end = candidate['prompt_span']

    # Re-verify the single-writer conditions captured at activation.
    if _single_writer_lost(task, cfg, messages):
        mark_degraded(task, DEGRADED_SINGLE_WRITER_LOST)
        return False

    # Re-verify the PRD §9.2 identity scope (single-writer, scope,
    # CacheBoundarySnapshot and rev — in that order).
    if _compute_scope_sha256(task, conv_id) != candidate['scope_sha256']:
        mark_degraded(task, DEGRADED_SCOPE_MISMATCH)
        return False

    # Re-verify the prompt-side snapshot (prefix + candidate segment; the
    # tail beyond the segment may have grown — that is expected).
    if (canonical_sha256(messages[:start]) != snapshot['prefix_sha256']
            or canonical_sha256(messages[start:end])
            != snapshot['candidate_sha256']):
        mark_degraded(task, DEGRADED_SCOPE_MISMATCH)
        return False

    from lib.tasks_pkg.agent_context import store as _store
    loaded = _store.load_raw_conversation(conv_id)
    if not loaded:
        mark_degraded(task, DEGRADED_SCOPE_MISMATCH)
        return False
    raw, rev = loaded
    span = _verify_raw_mapping(candidate, raw)
    if span is None:
        mark_degraded(task, DEGRADED_SCOPE_MISMATCH)
        return False
    unit_start, unit_end = span

    # Archive BEFORE any CAS attempt: the replaced raw assistant unit.
    archived_unit = raw[unit_start:unit_end]
    content_sha256 = canonical_sha256(archived_unit)
    from lib.tasks_pkg.compaction._archive import _archive_transcript
    archive_id = _archive_transcript(
        conv_id, archived_unit,
        trigger='agent_checkpoint', task=task,
        round_num=int(snapshot.get('source_round') or 0),
        reason=candidate['checkpoint_id'], emit_event=False)
    if archive_id is None:
        mark_degraded(task, DEGRADED_ARCHIVE_FAILED)
        return False

    # The entry-time proof is stale after the archive write: re-run the
    # FULL single-writer proof (state, latest-task/sibling, scope, prompt
    # snapshot) immediately BEFORE the first CAS (PRD §7 — every history
    # rewrite must prove it). The archive row written above stays an
    # orphan (no APPLIED marker) and must never be rehydrated.
    if _pre_cas_proof_lost(task, cfg, conv_id, candidate, messages):
        mark_degraded(task, DEGRADED_SINGLE_WRITER_LOST)
        return False

    marker = _build_marker(candidate, archive_id, content_sha256,
                           len(archived_unit))

    # ONE UPDATE lands the raw rewrite AND the APPLIED marker, guarded by
    # the conversation rev (never updated_at, no unconditional fallback).
    rewritten = raw[:unit_start] + [marker] + raw[unit_end:]
    affected = _store.cas_rewrite_conversation(conv_id, rewritten, rev)
    if not affected:
        # Exactly ONE reload/revalidate/rebuild, reusing the same archive
        # and marker; the concurrent writer's fresh tail is preserved.
        loaded = _store.load_raw_conversation(conv_id)
        if not loaded:
            mark_degraded(task, DEGRADED_SCOPE_MISMATCH)
            return False
        raw, rev = loaded
        span = _verify_raw_mapping(candidate, raw)
        if span is None:
            mark_degraded(task, DEGRADED_SCOPE_MISMATCH)
            return False
        # A lost race means ANOTHER writer touched the row — the reload
        # above re-verified the raw mapping fresh; now re-run the rest of
        # the single-writer proof before the single permitted retry CAS.
        if _pre_cas_proof_lost(task, cfg, conv_id, candidate, messages):
            mark_degraded(task, DEGRADED_SINGLE_WRITER_LOST)
            return False
        unit_start, unit_end = span
        rewritten = raw[:unit_start] + [marker] + raw[unit_end:]
        affected = _store.cas_rewrite_conversation(conv_id, rewritten, rev)
        if not affected:
            mark_degraded(task, DEGRADED_CAS_EXHAUSTED)
            return False

    # CAS landed — only NOW rewrite the local prompt messages, refresh the
    # server message store and invalidate the usage cache.
    prompt_marker = {
        'role': 'assistant',
        'content': marker['content'],
        MARKER_FIELD: copy.deepcopy(marker[MARKER_FIELD]),
    }
    messages[start:end] = [prompt_marker]
    try:
        from lib.tasks_pkg import server_message_store
        server_message_store.save_messages(conv_id, messages)
    except Exception as e:
        logger.debug('[AgenticContext] server store refresh failed: %s', e)
    try:
        from lib.token_counter import usage_cache
        usage_cache.invalidate(conv_id)
    except Exception as e:
        logger.debug('[AgenticContext] usage-cache invalidate failed: %s', e)
    # Notify connected clients: the rewrite changed the conversation body,
    # and no later writer is guaranteed to notify (a task that stops before
    # its terminal sync would leave clients displaying the removed turn).
    # Best-effort, same discipline as the settle-time reconcile.
    try:
        from lib.agent_core.store import get_conversation_store
        get_conversation_store().notify_conversation_changed(conv_id)
    except Exception as e:
        logger.debug('[AgenticContext] conv-changed notify failed: %s', e)

    task['_agenticContextCandidate'] = None
    task['_agenticContextLastApplied'] = {
        'checkpoint_id': candidate['checkpoint_id'],
        'archive_id': archive_id,
        'turn_ordinal': snapshot.get('turn_ordinal'),
        'applied_round': int(round_num or 0),
    }
    logger.info('[AgenticContext] task=%s checkpoint=%s APPLIED archive=%s '
                'turn=%s round=%s',
                (task.get('id') or '')[:8], candidate['checkpoint_id'][:16],
                archive_id, snapshot.get('turn_ordinal'), round_num)
    return True


__all__ = [
    'CANDIDATE_VERSION',
    'CHECKPOINT_ID_PREFIX',
    'MARKER_FIELD',
    'MARKER_VERSION',
    'SNAPSHOT_VERSION',
    'checkpoint_tool_result',
    'maybe_apply_context_checkpoint',
    'rehydrate_tool_result',
]
