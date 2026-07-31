"""Agentic context (TASK-001): mode resolution, task-local state, dynamic
Context-tool assembly at clean round boundaries (CP-001A), and the
checkpoint candidate + archive/rev-CAS apply path (CP-001B).

CP-001A covers ``off/auto/on`` activation, the INACTIVE -> ACTIVE state
transition and isolated tool assembly. CP-001B adds: validated task-local
candidates (context_checkpoint), the framework-side segment selection and
prompt/raw two-form mapping, the archive-before-CAS raw rewrite with the
atomic APPLIED marker, the terminal DEGRADED state, and the fail-closed
context_rehydrate stub. It does NOT implement rehydrate execution or the
full DEGRADED matrix (CP-001C), and never touches Langfuse.
"""

from lib.tasks_pkg.agent_context.activation import (
    ACTIVATION_THRESHOLD_INPUT_TOKENS,
    STATE_DEGRADED,
    UNLIMITED_TOOL_ROUNDS,
    mark_degraded,
    maybe_activate_context_tools,
    resolve_mode,
)
from lib.tasks_pkg.agent_context.checkpoint import (
    maybe_apply_context_checkpoint,
)
from lib.tasks_pkg.agent_context.tool_defs import (
    RESERVED_TOOL_NAMES,
    context_tool_schemas,
)

__all__ = [
    'ACTIVATION_THRESHOLD_INPUT_TOKENS',
    'RESERVED_TOOL_NAMES',
    'STATE_DEGRADED',
    'UNLIMITED_TOOL_ROUNDS',
    'context_tool_schemas',
    'mark_degraded',
    'maybe_activate_context_tools',
    'maybe_apply_context_checkpoint',
    'resolve_mode',
]
