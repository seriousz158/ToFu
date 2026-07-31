"""Agentic-context tool handlers (TASK-001 CP-001B).

Registers ``context_checkpoint`` / ``context_rehydrate`` on the executor
registry. The two tools only ever enter a task's schema through CP-001A
activation, and the hallucination gate classifies against
``task['_tool_schema']`` — so bare registration is fully inert in off
mode (an unactivated task's model never sees the names, and a
hallucinated call is still rejected before dispatch).
"""

from __future__ import annotations

from lib.log import get_logger
from lib.tasks_pkg.executor import tool_registry
from lib.tasks_pkg.handlers._adapter import simple_call

logger = get_logger(__name__)


@tool_registry.handler('context_checkpoint', category='agentic-context',
                       description='Propose a structured checkpoint of the '
                                   'current task state (candidate only)')
def _handle_context_checkpoint(task, tc, fn_name, tc_id, fn_args, rn,
                               round_entry, cfg, project_path,
                               project_enabled, all_tools=None):
    from lib.tasks_pkg.agent_context.checkpoint import checkpoint_tool_result
    return simple_call(
        task, fn_name, fn_args, rn, round_entry, tc_id,
        executor=lambda _fn, _args: checkpoint_tool_result(
            task=task, tool_call_id=tc_id, fn_args=fn_args, round_num=rn),
        source='AgenticContext', icon='🧷', badge='checkpoint',
        title='Context checkpoint')


@tool_registry.handler('context_rehydrate', category='agentic-context',
                       description='Restore one verified, bounded page from '
                                   'an applied checkpoint archive')
def _handle_context_rehydrate(task, tc, fn_name, tc_id, fn_args, rn,
                              round_entry, cfg, project_path,
                              project_enabled, all_tools=None):
    from lib.tasks_pkg.agent_context.checkpoint import rehydrate_tool_result
    llm_round = round_entry.get('llmRound') if isinstance(round_entry, dict) else None
    rehydrate_round = llm_round if type(llm_round) is int else rn
    return simple_call(
        task, fn_name, fn_args, rn, round_entry, tc_id,
        executor=lambda _fn, _args: rehydrate_tool_result(
            task=task, tool_call_id=tc_id, fn_args=fn_args,
            round_num=rehydrate_round),
        source='AgenticContext', icon='🧷', badge='rehydrate',
        title='Context rehydrate')
