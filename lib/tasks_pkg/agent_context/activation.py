"""CP-001A activation: mode resolution, single-writer proof and tool assembly.

Frozen behaviour (TASK-001 CP-001A IFG):

- Modes are ``off``/``auto``/``on``; the default is ``off`` and any missing,
  empty, wrongly-typed or illegal value fails closed to ``off``.
- ``off`` never counts tokens and never assembles Context tools, keeping the
  Prompt / Tool Schema / L0-L3 byte baseline.
- ``auto`` activates only when ``estimated_next_request_input_tokens`` is
  >= 12,000 (inclusive) AND every safety condition holds. The estimate MUST
  come from ``count_tokens(..., mode='usage_cache')`` — the zero-network
  usage-cache path with its local heuristic fallback; Anthropic/Gemini
  count APIs are never invoked.
- ``on`` skips only the token threshold; every other safety condition still
  applies. It never forces a checkpoint.
- The single-writer proof reuses ``manager._state._latest_task_for_conv``
  and the ``tasks_lock`` sibling scan; branch (``_agenticContextParallelEntry``),
  swarm (``swarmEnabled`` / ``_swarmAutoContinue`` / live-or-pending swarm)
  and unclosed assistant tool_call/tool_result boundaries stay INACTIVE.
- Any exception during the safety checks leaves the task INACTIVE and the
  tool list untouched (no partial assembly).
- Activation appends ``context_checkpoint`` then ``context_rehydrate`` on a
  NEW list; caller-supplied tool objects, their order and their content are
  never modified. The round cap 0 is lifted to the unlimited value, the
  task's ``_tool_schema`` is swapped, and the usage cache is invalidated.

Task-local state fields (CP-001A only establishes INACTIVE -> ACTIVE)::

    _agenticContextState                'INACTIVE' | 'ACTIVE' | 'DEGRADED'
    _agenticContextActivationReason     frozen reason code (see below)
    _agenticContextEstimatedInputTokens int | None

CP-001B adds the terminal ``DEGRADED`` state: an archive failure, a
snapshot/scope mismatch, a single-writer loss at apply, two CAS misses or
an unclassified apply error degrade the feature for the rest of the task.
``DEGRADED`` is NEVER left again — the activation short-circuit below
guarantees no re-activation. Caller-owned tool objects are never
modified, but the two Context schemas are stripped from the assembled
tool list on terminal degradation.
"""

from __future__ import annotations

from lib.log import get_logger
from lib.tasks_pkg.agent_context.tool_defs import (
    RESERVED_TOOL_NAMES,
    context_tool_schemas,
)

logger = get_logger(__name__)

#: Frozen activation threshold for ``auto`` (inclusive).
ACTIVATION_THRESHOLD_INPUT_TOKENS = 12000

#: The assembler's existing "unlimited" tool-round value.
UNLIMITED_TOOL_ROUNDS = 999_999_999

MODE_OFF = 'off'
MODE_AUTO = 'auto'
MODE_ON = 'on'
_VALID_MODES = (MODE_OFF, MODE_AUTO, MODE_ON)

STATE_INACTIVE = 'INACTIVE'
STATE_ACTIVE = 'ACTIVE'
STATE_DEGRADED = 'DEGRADED'

# CP-001B terminal-degradation reason codes (owned by checkpoint.py's
# apply path; frozen here with the state itself).
DEGRADED_ARCHIVE_FAILED = 'ARCHIVE_FAILED'
DEGRADED_SCOPE_MISMATCH = 'SCOPE_MISMATCH'
DEGRADED_SINGLE_WRITER_LOST = 'SINGLE_WRITER_LOST'
DEGRADED_CAS_EXHAUSTED = 'CAS_EXHAUSTED'
DEGRADED_APPLY_ERROR = 'APPLY_ERROR'
DEGRADED_REHYDRATE_INVARIANT = 'REHYDRATE_INVARIANT'

# Frozen reason codes.
REASON_MODE_OFF = 'MODE_OFF'
REASON_TASK_NOT_RUNNING = 'TASK_NOT_RUNNING'
REASON_PARALLEL_ENTRY = 'PARALLEL_ENTRY'
REASON_SWARM_ENTRY = 'SWARM_ENTRY'
REASON_NOT_LATEST_TASK = 'NOT_LATEST_TASK'
REASON_LIVE_SIBLING = 'LIVE_SIBLING'
REASON_UNCLOSED_TOOL_PAIR = 'UNCLOSED_TOOL_PAIR'
REASON_BELOW_THRESHOLD = 'BELOW_THRESHOLD'
REASON_RESERVED_NAME_CONFLICT = 'RESERVED_NAME_CONFLICT'
REASON_ACTIVATED_AUTO = 'ACTIVATED_AUTO'
REASON_ACTIVATED_ON = 'ACTIVATED_ON'
REASON_SAFETY_CHECK_ERROR = 'SAFETY_CHECK_ERROR'


def resolve_mode(cfg) -> str:
    """Resolve ``agenticContextMode``; fail closed to ``off`` on any doubt."""
    value = cfg.get('agenticContextMode') if isinstance(cfg, dict) else None
    if not isinstance(value, str) or value not in _VALID_MODES:
        return MODE_OFF
    return value


def _set_state(task: dict, state: str, reason: str, estimated) -> None:
    task['_agenticContextState'] = state
    task['_agenticContextActivationReason'] = reason
    task['_agenticContextEstimatedInputTokens'] = estimated


def _context_tool_name(tool) -> str:
    if not isinstance(tool, dict):
        return ''
    function = tool.get('function') or {}
    return function.get('name') if isinstance(function, dict) else ''


def _without_context_tools(tool_list):
    """Return the original list when no Context schema is present.

    A removal creates only a new outer list.  The caller-owned tool objects
    themselves remain untouched and retain their order and identity.
    """
    source = tool_list or []
    filtered = [tool for tool in source
                if _context_tool_name(tool) not in RESERVED_TOOL_NAMES]
    return tool_list if len(filtered) == len(source) else filtered


def _degraded_tool_triple(task: dict, tool_list, max_tool_rounds: int):
    """Synchronize terminal Context-tool removal with the current assembly."""
    stripped = _without_context_tools(tool_list)
    task['_tool_schema'] = stripped
    return stripped, bool(stripped), max_tool_rounds


def mark_degraded(task: dict, reason: str) -> None:
    """Enter the terminal DEGRADED state (CP-001B).

    Drops any pending candidate and freezes the feature for the rest of
    the task: the activation short-circuit never re-activates, and the
    checkpoint handler rejects new calls with REJECTED(STATE_DEGRADED).
    """
    task['_agenticContextState'] = STATE_DEGRADED
    task['_agenticContextDegradedReason'] = reason
    task['_agenticContextCandidate'] = None
    if '_tool_schema' in task:
        task['_tool_schema'] = _without_context_tools(task['_tool_schema'])
    logger.warning('[AgenticContext] task=%s DEGRADED (%s) — checkpoint '
                   'feature disabled for the rest of this task',
                   (task.get('id') or '')[:8], reason)


def _has_unclosed_tool_pair(messages) -> bool:
    """Structural round-boundary check: walk the timeline in order.

    Unsafe (returns True) when any assistant tool_call id is empty or
    duplicated while pending, when a tool result has no matching pending
    call, or when the tail still has pending calls. A global id-set
    comparison is NOT sufficient: a re-used id after a closed pair would
    look balanced while the tail call is actually unclosed.
    """
    pending: set = set()
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get('role')
        if role == 'assistant':
            for call in message.get('tool_calls') or []:
                call_id = call.get('id') if isinstance(call, dict) else None
                if not call_id or call_id in pending:
                    return True
                pending.add(call_id)
        elif role == 'tool':
            call_id = message.get('tool_call_id')
            if not call_id or call_id not in pending:
                return True
            pending.discard(call_id)
    return bool(pending)


def _check_single_writer(task: dict, cfg) -> str | None:
    """Return the blocking reason code, or None when activation is safe."""
    from lib.tasks_pkg.manager._state import (
        _latest_task_for_conv,
        tasks,
        tasks_lock,
    )
    from lib.tasks_pkg.manager._registry import is_carrier_task

    if task.get('status') != 'running' or task.get('aborted'):
        return REASON_TASK_NOT_RUNNING
    if task.get('_agenticContextParallelEntry'):
        return REASON_PARALLEL_ENTRY
    if (isinstance(cfg, dict)
            and (cfg.get('swarmEnabled') or cfg.get('_swarmAutoContinue'))):
        return REASON_SWARM_ENTRY
    # Strict swarm probe: compose the same checks has_live_or_pending_swarm
    # performs, but WITHOUT its internal exception swallowing — a lookup
    # error must stay observable so activation can fail closed (INACTIVE).
    try:
        from lib import agent_inbox
        from lib.swarm.integration import swarm_key_for
        from lib.swarm.integration import _state as swarm_state
        swarm_key = swarm_key_for(task)
        if swarm_key and (swarm_state._get_session(swarm_key) is not None
                          or agent_inbox.has_pending(swarm_key)):
            return REASON_SWARM_ENTRY
    except Exception as e:
        logger.warning('[AgenticContext] swarm probe failed, staying INACTIVE: %s', e)
        return REASON_SWARM_ENTRY
    conv_id = task.get('convId') or ''
    if _latest_task_for_conv(conv_id) != task.get('id'):
        return REASON_NOT_LATEST_TASK
    with tasks_lock:
        for other_id, other in tasks.items():
            if other_id == task.get('id') or other.get('convId') != conv_id:
                continue
            if other.get('status') not in ('pending', 'running'):
                continue
            if other.get('aborted') or is_carrier_task(other):
                continue
            return REASON_LIVE_SIBLING
    return None


def _estimate_input_tokens(messages, *, model: str, conv_id: str, tools) -> int:
    """Zero-network estimate via the usage-cache counter (heuristic on miss).

    ``tools`` is passed through so the cache-miss heuristic fallback counts
    the tool schema just like the real next request does; on a usage-cache
    hit the cached gateway count already included the schema.
    """
    from lib.token_counter.api import count_tokens
    result = count_tokens(messages, model=model, conv_id=conv_id, tools=tools,
                          mode='usage_cache')
    return int(result['tokens'])


def _reattach_context_tools(task: dict, tool_list, max_tool_rounds: int):
    """Reconcile an ACTIVE task whose tool list was rebuilt without the
    Context tools (e.g. a whole-turn retry re-assembled the base list and
    overwrote ``task['_tool_schema']``). Re-append in the frozen order on a
    NEW list; caller objects stay untouched."""
    existing_names = {
        (t.get('function') or {}).get('name')
        for t in (tool_list or []) if isinstance(t, dict)
    }
    missing = [schema for schema in context_tool_schemas()
               if (schema.get('function') or {}).get('name') not in existing_names]
    if not missing:
        return tool_list, max_tool_rounds
    new_tool_list = list(tool_list or []) + missing
    new_max_tool_rounds = max_tool_rounds or UNLIMITED_TOOL_ROUNDS
    conv_id = task.get('convId') or ''
    if conv_id:
        from lib.token_counter.usage_cache import invalidate
        invalidate(conv_id)
    task['_tool_schema'] = new_tool_list
    logger.info('[AgenticContext] task=%s re-attached %d Context tool(s) after rebuild',
                (task.get('id') or '')[:8], len(missing))
    return new_tool_list, new_max_tool_rounds


def maybe_activate_context_tools(*, task: dict, cfg, tool_list,
                                 has_real_tools: bool, max_tool_rounds: int,
                                 model: str, messages):
    """Attempt CP-001A activation at a clean round boundary.

    Returns the (possibly unchanged) ``(tool_list, has_real_tools,
    max_tool_rounds)`` triple. Never raises; never mutates ``tool_list``
    or any caller-supplied tool object.
    """
    if task.get('_agenticContextState') == STATE_DEGRADED:
        # Terminal: Context tools are removed from both the return value and
        # the task schema, while caller tools (and L2/L3 paths) stay intact.
        return _degraded_tool_triple(task, tool_list, max_tool_rounds)

    if task.get('_agenticContextState') == STATE_ACTIVE:
        # Every safe assembly boundary must re-prove the single-writer state;
        # activation evidence becomes stale once a later round is assembled.
        try:
            blocking = _check_single_writer(task, cfg)
            if blocking is not None or _has_unclosed_tool_pair(messages):
                mark_degraded(task, DEGRADED_SINGLE_WRITER_LOST)
                return _degraded_tool_triple(task, tool_list, max_tool_rounds)

            # A whole-turn retry may have rebuilt the base tool list (and
            # task['_tool_schema']) without the Context tools while the task
            # remains ACTIVE. Reattach only after the fresh proof succeeds.
            new_tool_list, new_max_tool_rounds = _reattach_context_tools(
                task, tool_list, max_tool_rounds)
            return new_tool_list, True, new_max_tool_rounds
        except Exception as e:
            logger.warning('[AgenticContext] active assembly failed closed: %s',
                           e, exc_info=True)
            mark_degraded(task, DEGRADED_APPLY_ERROR)
            return _degraded_tool_triple(task, tool_list, max_tool_rounds)

    mode = resolve_mode(cfg)
    if mode == MODE_OFF:
        _set_state(task, STATE_INACTIVE, REASON_MODE_OFF, None)
        return tool_list, has_real_tools, max_tool_rounds

    try:
        blocking = _check_single_writer(task, cfg)
        if blocking is not None:
            _set_state(task, STATE_INACTIVE, blocking, None)
            return tool_list, has_real_tools, max_tool_rounds

        if _has_unclosed_tool_pair(messages):
            _set_state(task, STATE_INACTIVE, REASON_UNCLOSED_TOOL_PAIR, None)
            return tool_list, has_real_tools, max_tool_rounds

        estimated = None
        if mode == MODE_AUTO:
            estimated = _estimate_input_tokens(
                messages, model=model, conv_id=task.get('convId') or '',
                tools=tool_list)
            if estimated < ACTIVATION_THRESHOLD_INPUT_TOKENS:
                _set_state(task, STATE_INACTIVE, REASON_BELOW_THRESHOLD, estimated)
                return tool_list, has_real_tools, max_tool_rounds

        existing_names = {
            (t.get('function') or {}).get('name')
            for t in (tool_list or []) if isinstance(t, dict)
        }
        if any(name in existing_names for name in RESERVED_TOOL_NAMES):
            _set_state(task, STATE_INACTIVE, REASON_RESERVED_NAME_CONFLICT, estimated)
            return tool_list, has_real_tools, max_tool_rounds

        # ── Activate: append on a NEW list; caller objects stay untouched.
        #   Mutation order is fail-safe: the usage cache is invalidated
        #   BEFORE task['_tool_schema'] and the state fields are swapped, so
        #   an exception anywhere leaves no half-activated task behind.
        new_tool_list = list(tool_list or []) + context_tool_schemas()
        new_max_tool_rounds = max_tool_rounds or UNLIMITED_TOOL_ROUNDS
        conv_id = task.get('convId') or ''
        if conv_id:
            from lib.token_counter.usage_cache import invalidate
            invalidate(conv_id)
        task['_tool_schema'] = new_tool_list
        _set_state(task, STATE_ACTIVE,
                   REASON_ACTIVATED_AUTO if mode == MODE_AUTO else REASON_ACTIVATED_ON,
                   estimated)
        logger.info('[AgenticContext] task=%s conv=%s ACTIVATED mode=%s est=%s',
                    (task.get('id') or '')[:8], conv_id[:8], mode, estimated)
        return new_tool_list, True, new_max_tool_rounds
    except Exception as e:
        # Fail closed: any safety-check or assembly error leaves the task
        # INACTIVE and the tool list exactly as the caller supplied it.
        logger.warning('[AgenticContext] activation failed closed: %s', e, exc_info=True)
        _set_state(task, STATE_INACTIVE, REASON_SAFETY_CHECK_ERROR, None)
        return tool_list, has_real_tools, max_tool_rounds


__all__ = [
    'ACTIVATION_THRESHOLD_INPUT_TOKENS',
    'UNLIMITED_TOOL_ROUNDS',
    'MODE_OFF', 'MODE_AUTO', 'MODE_ON',
    'STATE_INACTIVE', 'STATE_ACTIVE', 'STATE_DEGRADED',
    'DEGRADED_APPLY_ERROR',
    'DEGRADED_ARCHIVE_FAILED',
    'DEGRADED_CAS_EXHAUSTED',
    'DEGRADED_REHYDRATE_INVARIANT',
    'DEGRADED_SCOPE_MISMATCH',
    'DEGRADED_SINGLE_WRITER_LOST',
    'mark_degraded',
    'maybe_activate_context_tools',
    'resolve_mode',
]
