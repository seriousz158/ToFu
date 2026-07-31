"""CP-001B: task-local checkpoint candidates and the archive + rev-CAS apply.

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
- ``context_rehydrate`` is a fail-closed stub:
  REJECTED(NOT_AVAILABLE_CP001C); it never reads an archive. The full
  DEGRADED matrix and rehydrate execution belong to CP-001C and are NOT
  implemented here.
- off mode stays fully inert: no Prompt / Tool Schema / L0-L3 / messages /
  store change.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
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
    DEGRADED_SCOPE_MISMATCH,
    DEGRADED_SINGLE_WRITER_LOST,
    STATE_ACTIVE,
    STATE_DEGRADED,
    mark_degraded,
)
from lib.tasks_pkg.agent_context.tool_defs import (
    MAX_CHECKPOINT_PARAMS_BYTES,
    context_checkpoint_tool,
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
REJECT_NOT_AVAILABLE_CP001C = 'NOT_AVAILABLE_CP001C'
REJECT_RECEIPT_NOT_SMALLER = 'RECEIPT_NOT_SMALLER'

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


def rehydrate_tool_result(*, task, tool_call_id, fn_args, round_num) -> str:
    """Fail-closed CP-001C stub: registered, never reads an archive."""
    return _result(STATUS_REJECTED, REJECT_NOT_AVAILABLE_CP001C,
                   'context_rehydrate is not available until CP-001C')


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
        'Restoration via context_rehydrate becomes available in a later '
        'checkpoint.',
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
