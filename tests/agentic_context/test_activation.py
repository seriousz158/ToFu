"""TASK-001 CP-001A: activation mode & single-writer matrix (TEST-001-02).

Drives the production ``maybe_activate_context_tools`` seam through every
case of ``fixtures/activation-matrix-v1.json`` and proves:

- off/missing/empty/wrong-type/invalid mode all fail closed to ``off``;
- auto activates exactly at ``estimated_next_request_input_tokens >= 12000``
  (inclusive boundary), on skips only the threshold;
- single-writer proof: latest-task, pending/running sibling, aborted/carrier
  sibling, parallel entry (branch), swarm (flag / auto-continue / live) and
  unclosed assistant tool_call/tool_result boundaries;
- caller-supplied tools keep object identity, order and deep content; the
  two Context tools are appended once, in fixed order, on a NEW list;
- the zero-tools round cap is lifted to the unlimited value on activation;
- external Provider/model network calls stay at 0 across the whole matrix.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest

FIXTURE_PATH = Path(__file__).parent / 'fixtures' / 'activation-matrix-v1.json'

_TOOL_LIBRARY = {
    'read_files': {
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
    },
    'bash': {
        'type': 'function',
        'function': {
            'name': 'bash',
            'description': 'Run a shell command.',
            'parameters': {
                'type': 'object',
                'properties': {'command': {'type': 'string'}},
                'required': ['command'],
                'additionalProperties': False,
            },
        },
    },
    # Minimal caller-owned squat on a reserved Context tool name.
    'context_checkpoint': {
        'type': 'function',
        'function': {
            'name': 'context_checkpoint',
            'description': 'Caller-owned tool squatted on the reserved name.',
            'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        },
    },
    # Tool-heavy caller schema: its JSON size alone crosses the 12k estimate
    # when (and only when) count_tokens receives tools= (finding F1).
    'big_schema': {
        'type': 'function',
        'function': {
            'name': 'big_schema',
            'description': 'D' * 50000,
            'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        },
    },
}

_CHECKPOINT_REASON_ENUM = ['phase_complete', 'context_pressure', 'before_risky_step', 'handoff']
_CHECKPOINT_FIELDS = ['goal', 'stable_facts', 'decisions', 'completed', 'open_items', 'next_action']


def _load_matrix() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding='utf-8'))


def _closed_messages() -> list[dict]:
    return [
        {'role': 'user', 'content': 'Please analyze this file.'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_matrix_0001', 'type': 'function',
            'function': {'name': 'read_files', 'arguments': '{"paths":["a.py"]}'},
        }]},
        {'role': 'tool', 'tool_call_id': 'call_matrix_0001', 'name': 'read_files',
         'content': 'def a():\n    return 1\n'},
        {'role': 'assistant', 'content': 'Analysis complete.'},
    ]


def _unclosed_messages() -> list[dict]:
    return [
        {'role': 'user', 'content': 'Please analyze this file.'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_matrix_0001', 'type': 'function',
            'function': {'name': 'read_files', 'arguments': '{"paths":["a.py"]}'},
        }]},
    ]


def _duplicate_id_messages() -> list[dict]:
    """A closed pair followed by a re-used call id with NO result.

    Set-wise the ids look balanced; structurally the tail call is unclosed
    (finding F5)."""
    return [
        {'role': 'user', 'content': 'Please analyze this file.'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_matrix_0001', 'type': 'function',
            'function': {'name': 'read_files', 'arguments': '{"paths":["a.py"]}'},
        }]},
        {'role': 'tool', 'tool_call_id': 'call_matrix_0001', 'name': 'read_files',
         'content': 'def a():\n    return 1\n'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_matrix_0001', 'type': 'function',
            'function': {'name': 'read_files', 'arguments': '{"paths":["b.py"]}'},
        }]},
    ]


def _orphan_result_messages() -> list[dict]:
    """A tool result that no earlier assistant tool_call issued (finding F5)."""
    return [
        {'role': 'user', 'content': 'Please analyze this file.'},
        {'role': 'tool', 'tool_call_id': 'call_matrix_0001', 'name': 'read_files',
         'content': 'def a():\n    return 1\n'},
        {'role': 'assistant', 'content': 'Done.'},
    ]


_MESSAGES = {
    'closed': _closed_messages,
    'unclosed': _unclosed_messages,
    'duplicate_id': _duplicate_id_messages,
    'result_first': _orphan_result_messages,
}


def _build_caller_tools(names: list[str]) -> list[dict]:
    return [copy.deepcopy(_TOOL_LIBRARY[name]) for name in names]


def _tool_name(tool: dict) -> str:
    return (tool.get('function') or {}).get('name') or ''


def _assert_appended_tool_schemas(appended_tools: list[dict]) -> None:
    """Lock the frozen OpenAI function schemas of the two Context tools."""
    assert len(appended_tools) == 2
    checkpoint, rehydrate = appended_tools
    for tool in appended_tools:
        assert tool['type'] == 'function'
        assert tool['function']['parameters']['additionalProperties'] is False
    assert _tool_name(checkpoint) == 'context_checkpoint'
    cp_params = checkpoint['function']['parameters']
    assert cp_params['properties']['reason']['enum'] == _CHECKPOINT_REASON_ENUM
    cp_obj = cp_params['properties']['checkpoint']
    assert cp_obj['additionalProperties'] is False
    assert sorted(cp_obj['required']) == sorted(_CHECKPOINT_FIELDS)
    assert _tool_name(rehydrate) == 'context_rehydrate'
    rh_params = rehydrate['function']['parameters']
    # Frozen IFG contract: only cursor is optional (finding F6).
    assert rh_params['required'] == ['checkpoint_id', 'max_tokens', 'reason']
    assert rh_params['properties']['max_tokens']['minimum'] == 1
    assert rh_params['properties']['max_tokens']['maximum'] == 8000


def _run_case(case: dict, matrix: dict) -> None:
    from lib.tasks_pkg.agent_context.activation import maybe_activate_context_tools
    from lib.tasks_pkg.manager import _state as mstate
    from lib.token_counter import usage_cache
    from lib.token_counter.usage_cache import tool_schema_signature

    defaults = matrix['defaults']
    model = matrix['model']
    reserved = matrix['reserved_tool_names']

    def base(key):
        return case.get(key, defaults[key])

    conv_id = f"conv_ac_{case['name']}"
    task_id = f"task_ac_{case['name']}"
    cfg = dict(base('cfg_extra'))
    mode = case['mode']
    if mode != '__ABSENT__':
        cfg['agenticContextMode'] = mode

    siblings = base('siblings')
    caller_names = base('caller_tools')
    registered_ids: list[str] = []
    swarm_registered = False
    task = {
        'id': task_id,
        'convId': conv_id,
        'status': base('status'),
        'aborted': base('aborted'),
        'config': cfg,
        'messages': [],
    }
    if base('parallel_entry'):
        task['_agenticContextParallelEntry'] = True
    try:
        with mstate.tasks_lock:
            mstate.tasks[task_id] = task
            registered_ids.append(task_id)
            for index, sibling in enumerate(siblings):
                sibling_id = f'{task_id}_sib{index}'
                sibling_task = {
                    'id': sibling_id,
                    'convId': conv_id,
                    'status': sibling.get('status', 'running'),
                    'aborted': sibling.get('aborted', False),
                }
                if sibling.get('carrier'):
                    sibling_task['_inline_messages'] = [{'role': 'user', 'content': 'x'}]
                mstate.tasks[sibling_id] = sibling_task
                registered_ids.append(sibling_id)
        latest = base('latest')
        mstate._record_latest_task(
            conv_id, task_id if latest == 'self' else f'{task_id}_sib0')
        if base('live_swarm'):
            from lib.swarm.integration import _state as swarm_state
            swarm_state._set_session(conv_id, object())
            swarm_registered = True

        caller_tools = _build_caller_tools(caller_names)
        caller_snapshot = copy.deepcopy(caller_tools)
        task['_tool_schema'] = caller_tools
        current_tools = caller_tools
        current_has_real = bool(caller_names)
        current_cap = base('max_tool_rounds')

        # Finding F3/F4 fault injection seams.
        probe_patcher = patch(
            'lib.swarm.integration._state._get_session',
            side_effect=RuntimeError('injected swarm probe failure'),
        ) if case.get('swarm_probe_error') else None
        invalidate_patcher = patch(
            'lib.token_counter.usage_cache.invalidate',
            side_effect=RuntimeError('injected invalidate failure'),
        ) if case.get('invalidate_error') else None
        for patcher in (probe_patcher, invalidate_patcher):
            if patcher is not None:
                patcher.start()

        try:
            for step in case['steps']:
                if step.get('rebuilt_base_tools'):
                    # Finding F2: a whole-turn retry re-assembles the base tool
                    # list and overwrites task['_tool_schema'] while the
                    # task-local state stays ACTIVE.
                    current_tools = _build_caller_tools(caller_names)
                    current_has_real = bool(caller_names)
                    current_cap = base('max_tool_rounds')
                    task['_tool_schema'] = current_tools
                messages_kind = step.get('messages', defaults['messages'])
                messages = _MESSAGES[messages_kind]()
                task['messages'] = messages
                usage_tokens = step.get('usage_tokens', base('usage_tokens'))
                if usage_tokens is not None:
                    # FINDING-001-09: record the signature of the tool list
                    # the hook will be called with, so the usage-cache hit
                    # prices THIS step's schema (a signature-less record
                    # would now be refused).
                    usage_cache.record_usage(
                        conv_id, prompt_tokens=usage_tokens, model=model,
                        message_count=len(messages), messages=messages,
                        tool_schema_sig=tool_schema_signature(current_tools))

                new_tools, new_has_real, new_cap = maybe_activate_context_tools(
                    task=task, cfg=cfg, tool_list=current_tools,
                    has_real_tools=current_has_real, max_tool_rounds=current_cap,
                    model=model, messages=messages)

                expect = step['expect']
                prefix = f"case={case['name']} step={case['steps'].index(step)}"
                assert task['_agenticContextState'] == expect['state'], prefix
                assert task['_agenticContextActivationReason'] == expect['reason'], prefix
                if 'estimated_tokens_min' in expect:
                    estimated = task['_agenticContextEstimatedInputTokens']
                    assert isinstance(estimated, int), prefix
                    assert estimated >= expect['estimated_tokens_min'], prefix
                else:
                    assert task['_agenticContextEstimatedInputTokens'] == expect['estimated_tokens'], prefix
                assert new_has_real == expect['has_real_tools'], prefix
                assert new_cap == expect['max_tool_rounds'], prefix

                if new_tools is current_tools:
                    appended = []  # nothing newly appended by THIS call
                else:
                    appended = [t for t in (new_tools or [])[len(current_tools):]
                                if _tool_name(t) in reserved]
                assert [_tool_name(t) for t in appended] == expect['appended'], prefix

                # Caller-supplied tools: the input list and every original object
                # must survive untouched (identity + deep content + order).
                assert caller_tools == caller_snapshot, prefix
                if expect['appended']:
                    assert new_tools is not current_tools, prefix
                    assert len(new_tools) == len(current_tools) + len(expect['appended']), prefix
                    for index, original in enumerate(current_tools):
                        assert new_tools[index] is original, prefix
                    _assert_appended_tool_schemas(appended)
                    assert task['_tool_schema'] is new_tools, prefix
                    assert usage_cache._lookup(conv_id) is None, prefix
                else:
                    assert new_tools is current_tools, prefix
                if expect.get('schema_untouched'):
                    # Finding F4: a failed activation must leave the task's
                    # schema exactly as the caller supplied it.
                    assert task['_tool_schema'] is caller_tools, prefix

                current_tools, current_has_real, current_cap = new_tools, new_has_real, new_cap
        finally:
            for patcher in (invalidate_patcher, probe_patcher):
                if patcher is not None:
                    patcher.stop()
    finally:
        with mstate.tasks_lock:
            for registered_id in registered_ids:
                mstate.tasks.pop(registered_id, None)
        with mstate._conv_latest_task_lock:
            mstate._conv_latest_task.pop(conv_id, None)
        usage_cache.invalidate(conv_id)
        if swarm_registered:
            from lib.swarm.integration import _state as swarm_state
            with swarm_state._sessions_lock:
                swarm_state._active_sessions.pop(conv_id, None)
                swarm_state._session_timestamps.pop(conv_id, None)


@pytest.mark.unit
def test_activation_mode_and_single_writer_matrix():
    """TEST-001-02: off/auto/on, 12k boundary, single-writer and tool isolation."""
    matrix = _load_matrix()
    network_calls = {
        'httpx_client_send': 0,
        'httpx_async_client_send': 0,
        'requests_session_send': 0,
    }

    def _blocked(counter_key: str):
        def _send(*args, **kwargs):
            network_calls[counter_key] += 1
            raise AssertionError(f'external network transport reached: {counter_key}')
        return _send

    with patch('httpx.Client.send', _blocked('httpx_client_send')), \
         patch('httpx.AsyncClient.send', _blocked('httpx_async_client_send')), \
         patch('requests.Session.send', _blocked('requests_session_send')):
        for case in matrix['cases']:
            _run_case(case, matrix)

    assert all(count == matrix['expected_external_network_calls']
               for count in network_calls.values()), network_calls


@pytest.mark.unit
def test_active_reverification_loses_single_writer_matrix():
    """TEST-001-06/CP-001C: every single-writer condition lost while ACTIVE.

    The ACTIVE short-circuit re-proves the full single-writer state at each
    safe assembly boundary. Losing ANY condition — latest-task, parallel
    (branch) entry, swarm flag, swarm auto-continue, a live swarm session,
    a pending swarm inbox, or an unclosed tool pair — is terminal:
    DEGRADED(SINGLE_WRITER_LOST), only the two Context schemas are removed,
    caller tools keep object identity, order and content.
    """
    from lib import agent_inbox
    from lib.tasks_pkg.agent_context.activation import (
        maybe_activate_context_tools)
    from lib.tasks_pkg.agent_context.tool_defs import context_tool_schemas
    from lib.tasks_pkg.manager import _state as mstate

    model = 'gpt-4o-mini'
    network_calls = {
        'httpx_client_send': 0,
        'httpx_async_client_send': 0,
        'requests_session_send': 0,
    }

    def _blocked(counter_key: str):
        def _send(*args, **kwargs):
            network_calls[counter_key] += 1
            raise AssertionError(
                f'external network transport reached: {counter_key}')
        return _send

    cases = [
        'latest_task_lost',
        'parallel_entry',
        'swarm_flag',
        'swarm_auto_continue',
        'live_swarm_session',
        'pending_swarm_inbox',
        'unclosed_tool_pair',
    ]

    with patch('httpx.Client.send', _blocked('httpx_client_send')), \
         patch('httpx.AsyncClient.send', _blocked('httpx_async_client_send')), \
         patch('requests.Session.send', _blocked('requests_session_send')):
        for case in cases:
            conv_id = f'conv_ac_reverify_{case}'
            task_id = f'task_ac_reverify_{case}'
            cfg = {'agenticContextMode': 'on'}
            caller_tools = _build_caller_tools(['read_files', 'bash'])
            caller_snapshot = copy.deepcopy(caller_tools)
            active_tools = caller_tools + context_tool_schemas()
            task = {
                'id': task_id, 'convId': conv_id, 'status': 'running',
                'aborted': False, 'config': cfg, 'messages': [],
                '_agenticContextState': 'ACTIVE',
                '_agenticContextActivationReason': 'ACTIVATED_ON',
                '_agenticContextEstimatedInputTokens': None,
                '_tool_schema': active_tools,
            }
            messages = _closed_messages()
            swarm_registered = False
            inbox_armed = False
            try:
                with mstate.tasks_lock:
                    mstate.tasks[task_id] = task
                mstate._record_latest_task(conv_id, task_id)

                if case == 'latest_task_lost':
                    mstate._record_latest_task(conv_id, f'{task_id}_other')
                elif case == 'parallel_entry':
                    task['_agenticContextParallelEntry'] = True
                elif case == 'swarm_flag':
                    cfg['swarmEnabled'] = True
                elif case == 'swarm_auto_continue':
                    cfg['_swarmAutoContinue'] = True
                elif case == 'live_swarm_session':
                    from lib.swarm.integration import _state as swarm_state
                    swarm_state._set_session(conv_id, object())
                    swarm_registered = True
                elif case == 'pending_swarm_inbox':
                    agent_inbox.enqueue(
                        conv_id, '<swarm-update>wave done</swarm-update>')
                    inbox_armed = True
                elif case == 'unclosed_tool_pair':
                    messages = _unclosed_messages()

                returned, has_real, cap = maybe_activate_context_tools(
                    task=task, cfg=cfg, tool_list=active_tools,
                    has_real_tools=True, max_tool_rounds=50,
                    model=model, messages=messages)

                prefix = f'case={case}'
                assert task['_agenticContextState'] == 'DEGRADED', prefix
                assert (task['_agenticContextDegradedReason']
                        == 'SINGLE_WRITER_LOST'), prefix
                # Only the two Context schemas are stripped; the caller
                # objects, their order and their content are untouched.
                assert returned == caller_tools == caller_snapshot, prefix
                assert [_tool_name(t) for t in returned] == [
                    'read_files', 'bash'], prefix
                assert returned[0] is caller_tools[0], prefix
                assert returned[1] is caller_tools[1], prefix
                assert task['_tool_schema'] == caller_tools, prefix
                assert has_real is True and cap == 50, prefix
            finally:
                with mstate.tasks_lock:
                    mstate.tasks.pop(task_id, None)
                with mstate._conv_latest_task_lock:
                    mstate._conv_latest_task.pop(conv_id, None)
                if swarm_registered:
                    from lib.swarm.integration import _state as swarm_state
                    with swarm_state._sessions_lock:
                        swarm_state._active_sessions.pop(conv_id, None)
                        swarm_state._session_timestamps.pop(conv_id, None)
                if inbox_armed:
                    agent_inbox.clear(conv_id)

    assert all(count == 0 for count in network_calls.values()), network_calls


@pytest.mark.unit
def test_active_reattach_invalidate_failure_fails_closed():
    """F8: ACTIVE + rebuilt base tools + usage-cache invalidate failure.

    A whole-turn retry rebuilds the base tool list (and overwrites
    ``task['_tool_schema']``) while the task-local state stays ACTIVE. If
    the usage-cache invalidate then fails, the re-attach path must fail
    closed into terminal DEGRADED(APPLY_ERROR), return the caller's original
    ``(tool_list, has_real_tools, max_tool_rounds)`` triple, and keep the
    rebuilt non-Context schema. A task must never retreat to INACTIVE after
    it has become ACTIVE.
    """
    from lib.tasks_pkg.agent_context.activation import maybe_activate_context_tools
    from lib.tasks_pkg.manager import _state as mstate
    from lib.token_counter import usage_cache
    from lib.token_counter.usage_cache import tool_schema_signature

    model = 'gpt-4o-mini'
    conv_id = 'conv_ac_reattach_invalidate'
    task_id = 'task_ac_reattach_invalidate'
    cfg = {'agenticContextMode': 'auto'}
    task = {
        'id': task_id, 'convId': conv_id, 'status': 'running',
        'aborted': False, 'config': cfg, 'messages': [],
    }
    try:
        with mstate.tasks_lock:
            mstate.tasks[task_id] = task
        mstate._record_latest_task(conv_id, task_id)

        messages = _closed_messages()
        task['messages'] = messages
        # Step 1: clean activation (12,001 >= the 12,000 inclusive threshold).
        caller_tools = _build_caller_tools(['read_files', 'bash'])
        task['_tool_schema'] = caller_tools
        usage_cache.record_usage(conv_id, prompt_tokens=12001, model=model,
                                 message_count=len(messages), messages=messages,
                                 tool_schema_sig=tool_schema_signature(caller_tools))
        active_tools, _, _ = maybe_activate_context_tools(
            task=task, cfg=cfg, tool_list=caller_tools,
            has_real_tools=True, max_tool_rounds=50,
            model=model, messages=messages)
        assert task['_agenticContextState'] == 'ACTIVE'
        assert task['_agenticContextActivationReason'] == 'ACTIVATED_AUTO'
        assert task['_tool_schema'] is active_tools

        # Step 2: a whole-turn retry rebuilds the base list without the
        # Context tools; the usage-cache invalidate now fails.
        rebuilt_tools = _build_caller_tools(['read_files', 'bash'])
        task['_tool_schema'] = rebuilt_tools
        with patch('lib.token_counter.usage_cache.invalidate',
                   side_effect=RuntimeError('injected invalidate failure')):
            new_tools, new_has_real, new_cap = maybe_activate_context_tools(
                task=task, cfg=cfg, tool_list=rebuilt_tools,
                has_real_tools=True, max_tool_rounds=50,
                model=model, messages=messages)

        # The caller's rebuilt non-Context triple comes back, but terminal
        # DEGRADED replaces the former INACTIVE safety fallback.
        assert new_tools is rebuilt_tools
        assert new_has_real is True
        assert new_cap == 50
        assert task['_tool_schema'] is rebuilt_tools
        assert task['_agenticContextState'] == 'DEGRADED'
        assert task['_agenticContextDegradedReason'] == 'APPLY_ERROR'
    finally:
        with mstate.tasks_lock:
            mstate.tasks.pop(task_id, None)
        with mstate._conv_latest_task_lock:
            mstate._conv_latest_task.pop(conv_id, None)
        usage_cache.invalidate(conv_id)
