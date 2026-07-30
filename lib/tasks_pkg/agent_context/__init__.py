"""Agentic context (TASK-001 CP-001A): mode resolution, task-local state and
dynamic Context-tool assembly at clean round boundaries.

This package only covers CP-001A: ``off/auto/on`` activation, the
INACTIVE -> ACTIVE state transition and isolated tool assembly. It does NOT
implement checkpoint candidates, history rewrite, archive, CAS, APPLIED
receipts, rehydrate execution, DEGRADED or Langfuse.
"""

from lib.tasks_pkg.agent_context.activation import (
    ACTIVATION_THRESHOLD_INPUT_TOKENS,
    UNLIMITED_TOOL_ROUNDS,
    maybe_activate_context_tools,
    resolve_mode,
)
from lib.tasks_pkg.agent_context.tool_defs import (
    RESERVED_TOOL_NAMES,
    context_tool_schemas,
)

__all__ = [
    'ACTIVATION_THRESHOLD_INPUT_TOKENS',
    'RESERVED_TOOL_NAMES',
    'UNLIMITED_TOOL_ROUNDS',
    'context_tool_schemas',
    'maybe_activate_context_tools',
    'resolve_mode',
]
