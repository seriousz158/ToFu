"""Frozen OpenAI function schemas for the two agentic Context tools.

CP-001A assembles ONLY the schemas — no handler is implemented here.
Every accessor returns fresh objects so a caller can never mutate the
canonical definition (and repeated activation never shares state).
"""

from __future__ import annotations

import copy

CONTEXT_CHECKPOINT_NAME = 'context_checkpoint'
CONTEXT_REHYDRATE_NAME = 'context_rehydrate'

#: Names reserved by the agentic-context feature. If a caller-supplied tool
#: already occupies either name, activation must fail closed (stay INACTIVE).
RESERVED_TOOL_NAMES = (CONTEXT_CHECKPOINT_NAME, CONTEXT_REHYDRATE_NAME)

#: Reserved upper bound (bytes) for the serialized context_checkpoint
#: arguments. Enforced by the handler in a later checkpoint; CP-001A only
#: freezes the constant.
MAX_CHECKPOINT_PARAMS_BYTES = 65536

#: Frozen per-call budget range for context_rehydrate ``max_tokens``.
MIN_REHYDRATE_TOKENS = 1
MAX_REHYDRATE_TOKENS = 8000

_CONTEXT_CHECKPOINT_TOOL = {
    'type': 'function',
    'function': {
        'name': CONTEXT_CHECKPOINT_NAME,
        'description': (
            'Propose a structured checkpoint of the current task state. The '
            'framework — never the agent — selects the archivable message '
            'range. ACCEPTED only means the candidate is valid; history is '
            'rewritten later at a clean round boundary.'
        ),
        'parameters': {
            'type': 'object',
            'additionalProperties': False,
            'required': ['reason', 'checkpoint'],
            'properties': {
                'reason': {
                    'type': 'string',
                    'enum': ['phase_complete', 'context_pressure',
                             'before_risky_step', 'handoff'],
                },
                'checkpoint': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['goal', 'stable_facts', 'decisions',
                                 'completed', 'open_items', 'next_action'],
                    'properties': {
                        'goal': {'type': 'string'},
                        'stable_facts': {'type': 'array', 'items': {'type': 'string'}},
                        'decisions': {'type': 'array', 'items': {'type': 'string'}},
                        'completed': {'type': 'array', 'items': {'type': 'string'}},
                        'open_items': {'type': 'array', 'items': {'type': 'string'}},
                        'next_action': {'type': 'string'},
                    },
                },
            },
        },
    },
}

_CONTEXT_REHYDRATE_TOOL = {
    'type': 'function',
    'function': {
        'name': CONTEXT_REHYDRATE_NAME,
        'description': (
            'Restore a bounded page of an APPLIED checkpoint archive within '
            'the current conversation scope. Pages are returned in original '
            'order; an expired cursor must restart from the first page.'
        ),
        'parameters': {
            'type': 'object',
            'additionalProperties': False,
            'required': ['checkpoint_id', 'max_tokens', 'reason'],
            'properties': {
                'checkpoint_id': {'type': 'string'},
                'cursor': {'type': 'string'},
                'max_tokens': {
                    'type': 'integer',
                    'minimum': MIN_REHYDRATE_TOKENS,
                    'maximum': MAX_REHYDRATE_TOKENS,
                },
                'reason': {'type': 'string'},
            },
        },
    },
}


def context_checkpoint_tool() -> dict:
    """Fresh copy of the context_checkpoint function schema."""
    return copy.deepcopy(_CONTEXT_CHECKPOINT_TOOL)


def context_rehydrate_tool() -> dict:
    """Fresh copy of the context_rehydrate function schema."""
    return copy.deepcopy(_CONTEXT_REHYDRATE_TOOL)


def context_tool_schemas() -> list[dict]:
    """Fresh [checkpoint, rehydrate] schemas, in the frozen append order."""
    return [context_checkpoint_tool(), context_rehydrate_tool()]


__all__ = [
    'CONTEXT_CHECKPOINT_NAME',
    'CONTEXT_REHYDRATE_NAME',
    'MAX_CHECKPOINT_PARAMS_BYTES',
    'MAX_REHYDRATE_TOKENS',
    'MIN_REHYDRATE_TOKENS',
    'RESERVED_TOOL_NAMES',
    'context_checkpoint_tool',
    'context_rehydrate_tool',
    'context_tool_schemas',
]
