"""Agentic context (TASK-001): mode resolution, task-local state, dynamic
Context-tool assembly at clean round boundaries (CP-001A), checkpoint
candidate + archive/rev-CAS apply (CP-001B), and verified rehydrate plus
terminal DEGRADED handling (CP-001C).

CP-001A covers ``off/auto/on`` activation, the INACTIVE -> ACTIVE state
transition and isolated tool assembly. CP-001B adds validated task-local
candidates (context_checkpoint), framework-side segment selection,
prompt/raw two-form mapping, and the archive-before-CAS raw rewrite with an
atomic APPLIED marker. CP-001C restores only verified APPLIED receipts from
the same conversation and scope in bounded pages; cursor, receipt, or archive
invariant failures enter terminal DEGRADED, and the full DEGRADED matrix is
covered. CP-001D adds the Langfuse thin adapter
(``langfuse_adapter.emit_task_trace``): one task-local, fail-open, bounded,
idempotent telemetry emission wired into the terminal persist hook, exporting
only PRD §12.2 allowlisted fields.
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
