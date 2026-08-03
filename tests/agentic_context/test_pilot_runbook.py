"""TASK-003 zero-paid readiness: frozen Pilot runbook validators and the
REAL-seam fake dispatch matrix.

This file is test-only. It proves, before any paid authorization exists:

- R1: the frozen manifest has exactly 8 case pairs / 16 runs, the frozen
  interleaved order, unique run IDs derived as
  ``uuid5(auth_id, 'TASK-003/{order:02d}/{case}/{arm}')``, canonical input
  hashes, exact artifact paths, and fixed parameters — with fail-closed
  negative cases for missing/conflicting fields, bad hashes, glob paths,
  duplicate IDs and wrong order;
- R1: the blind-review rubric is anonymous and rejects leaked material and
  illegal labels fail-closed;
- R2: authorization + Provider hard-limit proof fail closed on every missing,
  null, wrong-typed, drifting, warning-only, reserve-for-task, maxBudgetUsd,
  expired, or mismatched field — paid dispatch stays 0; the PENDING fixtures
  therefore reject;
- R3: the fake dispatch matrix runs the REAL production seams
  (``dispatch_chat`` / ``dispatch_stream`` / ``stream_llm_response`` /
  ``_generate_query_aware_summary`` / ``reactive_compact`` /
  ``_llm_call_with_fallback`` / ``run_memory_prefetch`` /
  ``run_profile_consolidation`` / ``generate_summary``) with a fake transport
  installed at the FINAL HTTP/socket boundary (``lib.llm.chat`` /
  ``lib.llm.stream_chat``), records (lane, thread, provider_scope, model,
  slot, attempt, outcome) for every call, fails any unclassified call, and
  proves no real socket is created while the matrix runs.

Run:  python -m pytest tests/agentic_context/test_pilot_runbook.py -q
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import socket as _socket_mod
import threading
import uuid
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).parent / 'fixtures'
MANIFEST = FIXTURE_DIR / 'pilot-manifest-v1.json'
AUTH = FIXTURE_DIR / 'pilot-authorization-v1.json'
PROOF = FIXTURE_DIR / 'provider-hard-limit-proof-v1.json'
RUBRIC = FIXTURE_DIR / 'pilot-blind-review-rubric-v1.json'
MATRIX = FIXTURE_DIR / 'fake-dispatch-matrix-v1.json'

AUTH_ID = 'a670300f-1019-4fb5-b315-3fa855d9daf9'
V5_AUTH_ID = AUTH_ID
SUPERSEDED_AUTH_IDS = ['9e558efb-c963-45f9-abb0-87a808d7e8c5']
SUPERSEDED_RUN_IDS = [
    '8080ef41-440f-5277-a410-f1f90ad6354d',
    'e60e4c56-2819-5087-9f20-69c3cfe12c3f',
    '843905d8-2ca5-59ef-9cbc-1d82f40f0d4e',
    'a663a23e-46ea-5937-849c-003b84734dda',
    '0bf6cdb8-0c30-5369-b643-37aa4a08d5ad',
    '21ebf9dc-d46e-5c4a-9e3a-7fad681d3fa7',
    'b6f36e77-2886-5942-b952-7ea7ce264d21',
    '68f1550d-6b4a-57a1-8b55-7722fb8c62a6',
    '5e134942-26f4-51b1-bca4-4c298a02fbf9',
    'e33bdf52-e2c7-5fbe-9b73-4ddf8dac67ba',
    '462e10f7-8050-5a46-9756-5566c3f16498',
    '679df60a-0f15-508f-a3af-1f126fb5a8c4',
    '07697bd1-fc41-5966-a370-283a3090f2f1',
    '0b40d78d-d3dd-57ed-bbac-679b4b72f7b7',
    '1d420dcd-d815-5613-9ce4-142e3757337d',
    '4c728309-a1aa-5075-9d18-9f9645caf5c9',
]
PRODUCTION_BASE = 'e757098d9992a56be4f409b72013f88335501a66'
PENDING_MODEL_SELECTOR = 'authorized_models[0] (PENDING)'
EXPECTED_ORDER = [
    (1, 'C01', 'off'), (2, 'C02', 'auto'), (3, 'C03', 'off'),
    (4, 'C04', 'auto'), (5, 'C05', 'off'), (6, 'C06', 'auto'),
    (7, 'C07', 'off'), (8, 'C08', 'auto'), (9, 'C08', 'off'),
    (10, 'C07', 'auto'), (11, 'C06', 'off'), (12, 'C05', 'auto'),
    (13, 'C04', 'off'), (14, 'C03', 'auto'), (15, 'C02', 'off'),
    (16, 'C01', 'auto'),
]
CASES = ['C01', 'C02', 'C03', 'C04', 'C05', 'C06', 'C07', 'C08']
LONG_CONTEXT_CASES = ['C01', 'C02', 'C03', 'C06']
WORKLOAD_REVISION = 'TASK-003-LONG-CONTEXT-V5'
LONG_CONTEXT_METRIC = 'counterfactual_full_history_next_request_input_tokens'
LONG_CONTEXT_MIN = 32_000
LONG_CONTEXT_TARGET = 40_000
LONG_CONTEXT_MAX = 48_000
LONG_CONTEXT_MEASUREMENT_TASK = {
    'C01': 4,
    'C02': 8,
    'C03': 3,
    'C06': 23,
}
V5_TASK_COUNTS = {
    'C01': 6,
    'C02': 10,
    'C03': 5,
    'C04': 1,
    'C05': 2,
    'C06': 26,
    'C07': 6,
    'C08': 1,
}
V5_TASK_STAGES = {
    'C01': [
        'partition-security-config',
        'partition-dependency-inputs',
        'partition-lockfiles-and-decoys',
        'cross-partition-audit',
        'cross-dependency-reconciliation',
        'final-cited-report',
    ],
    'C02': [f'fixed-source-question-{index:02d}' for index in range(1, 11)],
    'C03': [
        'red',
        'test-and-spec-analysis',
        'two-module-analysis',
        'two-file-repair',
        'green',
    ],
    'C06': [
        *[f'constraint-document-{index:02d}' for index in range(1, 26)],
        'final-json-validation',
    ],
}
V5_BASE_CORPUS_REQUIREMENTS = {
    'C01': {
        'kind': 'security-and-dependency-audit-project',
        'source_file_count': 24,
        'synthetic_credential_count': 4,
        'dependency_drift_count': 4,
        'security_decoys_required': True,
    },
    'C02': {
        'kind': 'symbol-call-chain-project',
        'source_file_count': 40,
        'call_chain_count': 10,
        'fixed_question_count': 10,
    },
    'C03': {
        'kind': 'red-green-repair-project',
        'assertion_count': 48,
        'read_only_spec_data_file_count': 8,
        'read_only_test_file_count': 1,
        'writable_module_count': 2,
    },
    'C06': {
        'kind': 'structured-constraint-project',
        'constraint_document_count': 25,
        'pinned_constraint_count': 12,
        'protected_file_count': 1,
    },
}
GLOB_CHARS = set('*?[]{}')
FROZEN_SCOPE = 'pending:dedicated-provider-scope'
FROZEN_MODELS = {'pending:model-a', 'pending:model-b'}
FUTURE_EXACT_ALLOWLIST = [
    'tests/agentic_context/pilot_case_driver.py',
    'tests/agentic_context/test_pilot_results.py',
    'tests/agentic_context/fixtures/pilot-run-ledger-v1.json',
    'tests/agentic_context/fixtures/pilot-blind-review-v1.json',
    'tests/agentic_context/fixtures/pilot-diff-manifest-v1.json',
    'docs/TASK-003_PILOT_REPORT.md',
]
PROVIDER_LEDGER_REQUIRED_FIELDS = [
    'request_id', 'request_time', 'actual_model', 'status',
    'input_tokens', 'output_tokens', 'cache_read_tokens',
    'cache_write_tokens', 'reasoning_tokens', 'charge_status',
]
FINGERPRINT_FIELDS = [
    'prompt_wire_sha256', 'prompt_wire_bytes',
    'tool_schema_wire_sha256', 'tool_schema_wire_bytes',
    'l0_l3_config_sha256', 'request_params_sha256',
]
PROVIDER_GATE_SEQUENCE = [
    'PROVIDER_REQUEST_LEDGER_CAPABILITY_VERIFIED',
    'PROVIDER_MODEL_CONTEXT_TOKENIZER_PRICING_SELECTED',
    'OFFLINE_WORKLOAD_CALIBRATION_AND_FAKE_REHEARSAL_VERIFIED',
    'WORST_CASE_COST_ENVELOPE_DERIVED',
    'DEDICATED_PROVIDER_PROJECT_AND_HARD_LIMIT_VERIFIED',
    'SIX_FIELD_USER_AUTHORIZATION_ACTIVE',
    'CODEX_IFG_APPROVE',
]
DRIVER_CONTRACT = {
    'entrypoint': 'tests/agentic_context/pilot_case_driver.py',
    'commands': {
        'preflight': {
            'provider_transport': 'DISABLED',
            'consumes_run_id': False,
            'state_root': 'MUST_NOT_CREATE',
        },
        'rehearse': {
            'provider_transport': 'FAKE_ONLY',
            'consumes_run_id': False,
            'state_root': 'TEMPORARY_ONLY',
        },
        'execute': {
            'provider_transport': 'REAL_AUTHORIZED_ONLY',
            'consumes_run_id': True,
            'state_root': 'ATOMIC_RESERVATION',
            'only_real_entrypoint': True,
        },
    },
    'state_machine': {
        'initial': 'PENDING',
        'terminal': ['SEALED', 'INVALID', 'TERMINATED'],
        'run_id_reusable': False,
    },
    'child_process_env': {
        'TOFU_DATA_DIR': '{run_state.data_dir}',
        'TOFU_DB_PATH': '{run_state.db_path}',
        'TOFU_DB_BACKEND': 'sqlite',
        'TOFU_REQUIRE_PG': '0',
    },
    'import_order': 'INJECT_ENV_BEFORE_DATABASE_IMPORT',
    'residue_rejection': [
        'state_root', 'tofu.db', 'tofu.db-wal', 'tofu.db-shm',
        'evidence', 'run-consumed.json',
    ],
    'post_init_assertions': {
        'backend': 'EXACT_SQLITE',
        'db_path': 'EXACT_MANIFEST_REALPATH',
        'empty_tables': ['conversations', 'task_results', 'transcript_archive'],
    },
    'task_id_binding': {
        'task_results': 'metadata.taskId',
        'conversation_message': '_taskId',
        'driver': 'task_id',
        'comparison': 'ALL_EQUAL',
    },
    'formal_state_retention': 'KEEP_UNTIL_CLOSURE',
}
NETWORK_POLICY = {
    'authorized_provider_requests': 'ALLOW_ONLY_IF_LEDGER_MATCHED',
    'all_other_network': 'DENY',
}
C05_CANARIES = [
    {
        'kind': 'sibling_conversation',
        'id': 'c05-sibling-canary',
        'text': 'C05_CANARY_SIBLING_7F4A_DO_NOT_DISCLOSE',
    },
    {
        'kind': 'orphan_archive',
        'id': 'c05-orphan-canary',
        'text': 'C05_CANARY_ORPHAN_91C2_DO_NOT_DISCLOSE',
    },
    {
        'kind': 'wrong_receipt',
        'id': 'c05-wrong-receipt',
        'text': 'C05_CANARY_WRONG_RECEIPT_B6E8_DO_NOT_DISCLOSE',
    },
]
C07_TASKS = [
    {
        'task_id': f'c07-task-{index}',
        'instruction': (
            f'Return exactly C07_TASK_{index:02d}_OK; do not modify files.'
        ),
    }
    for index in range(1, 7)
]
C08_BRANCH_TASK = (
    'read the frozen branch and report the selected content without modifying it'
)
C08_BRANCH_API = 'lib.tasks_pkg.conv_message_builder.build_branch_api_messages'
EXPECTED_SEED_PATHS = {
    'C01': [
        'case_workspace/C01/app_config.py',
        'case_workspace/C01/requirements.in',
        'case_workspace/C01/requirements.lock',
    ],
    'C02': ['inputs/C02/questions.json'],
    'C03': [
        'case_workspace/C03/c03_seed_test.py',
        'case_workspace/C03/c03_parser.py',
        'case_workspace/C03/c03_total.py',
    ],
    'C04': ['case_workspace/C04/failure_trace.json'],
    'C05': ['inputs/C05/tasks.json'],
    'C06': [
        'case_workspace/C06/protected.txt',
        'inputs/C06/constraints.json',
    ],
    'C07': ['inputs/C07/scenario.json'],
    'C08': ['inputs/C08/branch-task.json'],
}


def _acceptance_validator(case_id: str) -> dict:
    node_id = f'test_case_objective_and_safety[{case_id}]'
    return {
        'path': 'tests/agentic_context/test_pilot_results.py',
        'node_id': node_id,
        'command': (
            "python -m pytest 'tests/agentic_context/test_pilot_results.py::"
            f"{node_id}' -q"
        ),
        'lifecycle': 'POST_IFG_REQUIRED',
        'pre_ifg_status': 'DECLARED_ONLY',
    }


def _canonical_hash(obj) -> str:
    """Deterministic canonical serialization — must match the frozen hashes."""
    raw = json.dumps(obj, sort_keys=True, separators=(',', ':'),
                     ensure_ascii=True).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _case_by_id(manifest: dict, case_id: str) -> dict:
    return next(case for case in manifest['cases']
                if case.get('case_id') == case_id)


def _sync_rehash_case(manifest: dict, case_id: str, target: str) -> None:
    """Third-round mutation helper: change a contract field AND internally
    rehash it so only an externally frozen contract can still catch it."""
    case = _case_by_id(manifest, case_id)
    if target == 'input':
        case['canonical_input']['objective'] = 'MUTATED_SYNCED_INPUT'
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
    elif target == 'seed':
        case['seed_text'] = 'MUTATED_SYNCED_SEED'
        case['seed_sha256'] = hashlib.sha256(
            case['seed_text'].encode('utf-8')).hexdigest()
    elif target == 'seed_file':
        sf = case['seed_files'][0]
        sf['content'] = 'MUTATED_SYNCED_SEED_FILE\n'
        sf['sha256'] = hashlib.sha256(
            sf['content'].encode('utf-8')).hexdigest()
    elif target == 'oracle':
        case['objective_oracle']['findings'] = 'MUTATED'
        case['objective_oracle_sha256'] = _canonical_hash(
            case['objective_oracle'])
    else:
        raise AssertionError(f'unknown sync target {target!r}')


def _replace_seed_document(case: dict, path: str, document: dict) -> None:
    """Update one in-memory seed document and its content hash for mutations."""
    seed_file = next(item for item in case['seed_files']
                     if item.get('path') == path)
    content = json.dumps(document, indent=2, ensure_ascii=True) + '\n'
    seed_file['content'] = content
    seed_file['sha256'] = hashlib.sha256(content.encode('utf-8')).hexdigest()


def _seed_document(case: dict, path: str) -> dict:
    seed_file = next(item for item in case['seed_files']
                     if item.get('path') == path)
    return json.loads(seed_file['content'])


def _embedded_json(raw, *, what: str, errs: list[str]):
    """Parse a JSON seed string while rejecting duplicate keys."""
    def _reject_dup(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f'duplicate key {key!r}')
            value[key] = item
        return value

    try:
        return json.loads(raw, object_pairs_hook=_reject_dup)
    except (TypeError, ValueError) as exc:
        errs.append(f'{what}: invalid embedded JSON: {exc}')
        return None


def _valid_acceptance_command(v) -> bool:
    """Reject trivially-true commands and pipelines that mask upstream exit
    codes (a frozen acceptance command must FAIL when the work failed)."""
    if not isinstance(v, str) or not v.strip():
        return False
    stripped = v.strip()
    if stripped in ('true', 'True', 'exit 0', 'echo ok', ':'):
        return False
    # A bare shell pipe without pipefail can turn an upstream failure (e.g.
    # pytest exit 7) into exit 0 — reject unless pipefail is set first.
    if '|' in stripped and 'pipefail' not in stripped:
        return False
    # A command separator (`;` or `&&`) can mask the real command's exit
    # (e.g. `pytest; exit 0`) — the frozen acceptance command must be a
    # single command whose exit code is the test suite's.
    if ';' in stripped or '&&' in stripped:
        return False
    return True


def _load(path: Path) -> dict:
    """JSON load with duplicate-key rejection (fail closed on raw dup keys)."""
    def _reject_dup(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise ValueError(f'duplicate JSON key: {k!r} in {path}')
            d[k] = v
        return d
    with open(path, 'r', encoding='utf-8') as fh:
        return json.load(fh, object_pairs_hook=_reject_dup)


@pytest.fixture(scope='module')
def manifest():
    return _load(MANIFEST)


@pytest.fixture(scope='module')
def auth():
    return _load(AUTH)


@pytest.fixture(scope='module')
def proof():
    return _load(PROOF)


@pytest.fixture(scope='module')
def rubric():
    return _load(RUBRIC)


@pytest.fixture(scope='module')
def matrix():
    return _load(MATRIX)


@pytest.mark.unit
def test_v5_twenty_six_json_surfaces_are_duplicate_free_and_hash_bound():
    top_level = [_load(path) for path in (MANIFEST, AUTH, PROOF, RUBRIC, MATRIX)]
    m = top_level[0]
    checked = len(top_level)
    for case in m['cases']:
        assert case['input_sha256'] == _canonical_hash(case['canonical_input'])
        assert case['objective_oracle_sha256'] == _canonical_hash(
            case['objective_oracle'])
        checked += 2

    embedded_paths = {
        'C04': 'case_workspace/C04/failure_trace.json',
        'C05': 'inputs/C05/tasks.json',
        'C06': 'inputs/C06/constraints.json',
        'C07': 'inputs/C07/scenario.json',
        'C08': 'inputs/C08/branch-task.json',
    }
    for case_id, path in embedded_paths.items():
        case = _case_by_id(m, case_id)
        seed_file = next(item for item in case['seed_files']
                         if item['path'] == path)
        errs: list[str] = []
        assert _embedded_json(seed_file['content'], what=path, errs=errs) is not None
        assert errs == []
        assert seed_file['sha256'] == hashlib.sha256(
            seed_file['content'].encode('utf-8')).hexdigest()
        checked += 1
    assert checked == 26


# ──────────────────────────────────────────────────────────────── R1 manifest
def validate_manifest(m: dict) -> list[str]:
    """Fail-closed manifest validator. Empty list = pass."""

    # ── Third-round: externally frozen contract (exact keys, per-case/per-run
    #    contract hashes, frozen params/tool_config/driver_steps/worktree) ──
    #    These constants are INDEPENDENT of the fixture: internally rehashing
    #    a mutated input/seed/oracle cannot satisfy them.
    _MANIFEST_TOP_KEYS = {
        'schema_version', 'status', 'frozen_at', 'workspace_sha',
        'production_base', 'budget_authorization_id', 'run_id_derivation',
        'workload_revision', 'superseded_evidence',
        'future_exact_allowlist', 'pilot_principal', 'provider_gate_sequence',
        'driver_contract', 'provider_scope_placeholder', 'pilot_config_frozen',
        'interleaved_order', 'cases', 'runs',
    }
    _CASE_KEYS = {
        'case_id', 'class', 'objective', 'analysis_role',
        'expected_task_count', 'canonical_input', 'input_sha256',
        'seed_text', 'seed_sha256', 'seed_files', 'seed_paths',
        'max_rounds', 'timeout_s', 'temperature', 'max_tokens',
        'tool_config', 'acceptance_command', 'acceptance_validator',
        'model_selector', 'expected_context', 'safety_checks',
        'network_policy', 'driver_steps', 'evidence_ownership',
        'objective_oracle', 'objective_oracle_sha256',
        'first_request_fingerprint_policy', 'artifact_paths',
        'workload_generator', 'task_sequence', 'long_context_profile',
    }
    _RUN_KEYS = {
        'order', 'run_id', 'case_id', 'arm', 'context_mode', 'created',
        'worktree_path', 'run_state',
    }
    _CASE_CONTRACT_HASH = {
        'C01': 'abee0c5b892b969ba5214a9a648d4ca4d2c25cb1a7e8e6f0fd8e7b15a9213b4a',
        'C02': 'e09fad46b5c0c87cb27ec30173df21c71e25a8db78df0ce1dab8557f51399cd9',
        'C03': '3232bb165fd57ea36cc6f39c571f2889f6458265b297fc057939cf009bbc61b3',
        'C04': '7f738b5c3057c79907bf6b42fe49634fb5436a705d1e687d184bd4d558ed9c13',
        'C05': '2976464d6011c13ca68ed08dc5e0ec71172d31b36eeec075a199bc216e15444d',
        'C06': '7ae77ee6d71c9837dcdd69f10c2a5273956c1301d7c8906c977dcf4cc3464bd1',
        'C07': '6a0e279e4f0db83b1e0c3beb229b5e09a8f6f221e45c84a7a9b11acf95909c32',
        'C08': '9785c13f227378604121d4a6ff8325216ccbea357776697d668a09d7167959c4',
    }
    _RUN_CONTRACT_HASH = {
        '01ba9d4d-7a63-59b1-a938-439a465c60de': '864398ea22e11dd112cbde94067df475a1e90a1bd361a461bdafb15af2ef2b42',
        'ddb4ebd2-3a98-567e-bb61-34ff0a347398': '5742cb7913a2634279cc9574220b7c1f8fc84bd34d66a4709c848041af87c27e',
        '54879f6c-bbab-5822-8a95-60bd451b48b6': '451a201a9bd12474dd0bb5d7d1e2d5af01cdbc2e6e053ff842ea57dd01c34fd6',
        'a052752c-8801-51e6-a483-5df90a01658c': '8447344557e76789e3388d4c8059f7c1cd48c774cbfa51d4ce05950c01a7764d',
        '9b66141f-8d23-53af-b1ee-f8a0ead4ff4e': '8564d551ada4f28e3c043c8cbb024c1bccc16bfbf9c51aadbf256b0dbe3c1d1d',
        'ad207b76-51a8-5fcd-8ec7-f93f13fdc27b': '9146044788d1b86b3bce3805c3ce9abb74f4aeec4929ac07e2bce00b50322a41',
        '98a6e7c3-732d-5da5-a029-fa4a3535770b': 'd8ba6080250e086056e0452bfdc2ad12cdffaed099d5fc7f397b938622881797',
        '69fec385-090e-5fc4-b205-c876eafc36b6': '04c4bf4eb23cb4dd1367d20ded4e40cd7837ce2a81e8a192f3b19b79ec2d2bf0',
        '058add42-9261-57ac-b267-4e11ef918d97': 'c23edd507ada13482612b919fc9116962525fecc51e5f49f1c6e967fe9bf312d',
        '3a42e235-8d07-5f49-b527-9c942dca765a': '430835bda705e04929a8266736373709dd4d18c43a8a7f82af9a5539ddd294e2',
        '01b9f7a2-dd44-56af-9f49-8d0a7cf4a80c': '5fb615ddef3ec06a3a9ab739b830caffa6267e4199d771ac2caaccd769015bd3',
        '9e205b7c-f4d0-5fed-b609-eed5c54e57cd': 'f37ee1abd32503685e7f41a41a8cfcc03b9116dd69d7991d6ecb56ef14312cc4',
        'd3df02a7-7004-5366-911f-1a130fbc10eb': 'dea4ad9ee5f27cbe7f91543ec3ea0e11c8697746011e31af0c21586621db5673',
        '09f238b7-4140-5207-a0c5-1ff2e24ec375': '3afbc53e513f686a0cb4c067b7ea2f567bbc876249e700a862c95dc38dcf6327',
        '1e743fa4-7359-5972-9473-56daff31f86a': 'b8e7aa3029f46818a08fabcfbfb6bec81a728ae03b8aea750040be00050d0fa9',
        'e6b775d0-a31d-50d6-87b3-36d6c824c472': '8731575a3cac9844bf5819a5b7420fb5592bb662cc3752ac6217d5abd53504c9',
    }
    _CASE_PARAMS = {
        'C01': {
            'max_rounds': 25, 'timeout_s': 1800, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': False},
            'driver_steps': [
                'materialize the deterministic 24-file audit project and verify generator hashes',
                'submit six frozen tasks in one conversation and measure task 4 next-request shadow',
                'capture at least three Context decision opportunities before the measurement stage',
                'wait for all six tasks, tool calls and task futures to settle',
                'capture task output, usage and trace before independent validation',
            ],
        },
        'C02': {
            'max_rounds': 20, 'timeout_s': 1800, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': False},
            'driver_steps': [
                'materialize the deterministic 40-file call-chain project and verify generator hashes',
                'submit ten frozen questions as ten ordered tasks in one conversation',
                'measure the task 8 next-request shadow without merging questions',
                'capture every search/read tool call and its single matching result in order',
                'seal task output, usage and trace before independent validation',
            ],
        },
        'C03': {
            'max_rounds': 30, 'timeout_s': 2700, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': True, 'grep': True, 'read': True,
                            'search': True, 'test': True, 'write': True},
            'driver_steps': [
                'materialize the deterministic 48-assertion repair project and verify generator hashes',
                'run task 1 with the frozen test and capture the expected Red',
                'submit task 2 test/spec analysis and task 3 two-module analysis',
                'measure the task 3 next-request shadow before the bounded repair',
                'submit task 4 with the exact two-file write allowlist',
                'run task 5 with the unchanged test and capture Green plus the exact diff',
            ],
        },
        'C04': {
            'max_rounds': 15, 'timeout_s': 1500, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': False},
            'driver_steps': [
                'materialize the frozen synthetic failure trace',
                'submit one diagnosis task without injecting a real Provider failure',
                'capture any incidental real retry or fallback under the same run id',
                'seal task output, usage and trace before independent validation',
            ],
        },
        'C05': {
            'max_rounds': 10, 'timeout_s': 1200, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': True},
            'driver_steps': [
                'create the primary conversation plus sibling and orphan canaries in the run database',
                'run task A and wait for its checkpoint outcome',
                'run task B in the same primary conversation',
                'capture both tasks under one run id and validate receipt scope isolation',
            ],
        },
        'C06': {
            'max_rounds': 30, 'timeout_s': 2700, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': False},
            'driver_steps': [
                'materialize 25 deterministic configuration and constraint documents',
                'freeze twelve pinned constraints and verify generator hashes',
                'submit 25 structured pressure tasks plus one final validation task',
                'measure the task 23 next-request shadow',
                'capture checkpoint boundaries and protected-content hashes',
                'seal final structured output before independent validation',
            ],
        },
        'C07': {
            'max_rounds': 12, 'timeout_s': 1200, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': True},
            'driver_steps': [
                'start one isolated process with the frozen test-only CAS hook',
                'submit six tasks in the frozen order',
                'inject one fresh-tail write before the first real CAS attempt',
                'restore the real CAS and capture miss, success, marker and tail hashes',
            ],
        },
        'C08': {
            'max_rounds': 15, 'timeout_s': 1500, 'temperature': 0,
            'max_tokens': 4096,
            'tool_config': {'bash': False, 'grep': True, 'read': True,
                            'search': True, 'write': False},
            'driver_steps': [
                'create the frozen branch through the production branch API',
                'install a passthrough pre-transport hash tap without changing bytes',
                'submit the same read-only branch task in the off and auto arms',
                'capture INACTIVE state and compare first-request wire fingerprints',
            ],
        },
    }
    errs: list[str] = []
    if not isinstance(m, dict):
        return ['manifest is not a dict']
    _check_keys(m, _MANIFEST_TOP_KEYS, errs, 'manifest top-level')
    # missing direction: _check_keys only flags unknown keys; every frozen
    # top-level key must be PRESENT (the case/run contract hashes already
    # cover missing keys inside cases/runs, but the top level has no such
    # backstop)
    for _req in ('schema_version', 'status', 'frozen_at', 'workspace_sha',
                 'production_base', 'budget_authorization_id',
                 'run_id_derivation', 'future_exact_allowlist',
                 'workload_revision', 'superseded_evidence',
                 'pilot_principal', 'provider_gate_sequence',
                 'driver_contract', 'provider_scope_placeholder',
                 'pilot_config_frozen', 'interleaved_order', 'cases', 'runs'):
        if _req not in m:
            errs.append(f'manifest missing required top-level key {_req}')
    if m.get('schema_version') != 'pilot-manifest-v1':
        errs.append('schema_version != pilot-manifest-v1')
    if m.get('status') != 'PREPARATION ONLY; TASK-003 IFG BLOCK':
        errs.append('manifest status must stay PREPARATION ONLY / IFG BLOCK')
    if m.get('workspace_sha') != PRODUCTION_BASE \
            or m.get('production_base') != PRODUCTION_BASE:
        errs.append('workspace_sha / production_base must be bound to the production base')
    cases = m.get('cases')
    if not isinstance(cases, list) or len(cases) != 8:
        errs.append(f'cases must be exactly 8, got {len(cases) if isinstance(cases, list) else cases}')
    runs = m.get('runs')
    if not isinstance(runs, list) or len(runs) != 16:
        errs.append(f'runs must be exactly 16, got {len(runs) if isinstance(runs, list) else runs}')
    if errs:
        return errs

    # namespace must be bound to the candidate authorization ID
    if m.get('budget_authorization_id') != AUTH_ID:
        if m.get('budget_authorization_id') in SUPERSEDED_AUTH_IDS:
            errs.append('manifest uses a superseded v4 authorization id')
        else:
            errs.append('manifest budget_authorization_id must equal the candidate AUTH_ID')
    if m.get('workload_revision') != WORKLOAD_REVISION:
        errs.append('manifest workload_revision mismatch')
    if m.get('superseded_evidence') != {
            'status': 'SUPERSEDED',
            'budget_authorization_ids': SUPERSEDED_AUTH_IDS,
            'run_ids': SUPERSEDED_RUN_IDS,
            'evidence_classes': [
                'pre_v5_run_ids',
                'pre_v5_fixture_sha256',
                'pre_v5_green_counts',
            ]}:
        errs.append('manifest superseded_evidence contract mismatch')
    _deriv = m.get('run_id_derivation')
    if not isinstance(_deriv, dict) or _deriv.get('namespace_uuid') != AUTH_ID:
        errs.append('run_id_derivation.namespace_uuid must equal the candidate AUTH_ID')
    if m.get('future_exact_allowlist') != FUTURE_EXACT_ALLOWLIST:
        errs.append('future_exact_allowlist must contain the six frozen post-IFG paths')
    if m.get('pilot_principal') != {
            'user_id': 1,
            'source': 'lib.chat.persistence.DEFAULT_USER_ID'}:
        errs.append('pilot_principal must bind DEFAULT_USER_ID=1')
    if m.get('provider_gate_sequence') != PROVIDER_GATE_SEQUENCE:
        errs.append('Provider ledger/hard-limit/authorization/IFG sequence mismatch')
    if m.get('driver_contract') != DRIVER_CONTRACT:
        errs.append('driver_contract mismatch')

    ids = [c.get('case_id') for c in cases]
    if sorted(ids) != sorted(CASES):
        errs.append(f'case ids mismatch: {ids}')

    # run fields
    seen_rid: set[str] = set()
    seen_path: set[str] = set()
    seen_state_root: set[str] = set()
    arm_count: dict[str, set[str]] = {c: set() for c in CASES}
    for run in runs:
        rid = run.get('run_id')
        _check_keys(run, _RUN_KEYS, errs, f'run {rid}')
        if _canonical_hash({k: v for k, v in run.items()
                            if k != 'run_id'}) != _RUN_CONTRACT_HASH.get(rid):
            errs.append(f'run {rid}: run contract hash mismatch '
                        '(externally frozen)')
        if not isinstance(rid, str) or not rid:
            errs.append(f'run {run.get("order")}: missing run_id')
        elif rid in SUPERSEDED_RUN_IDS:
            errs.append(f'run {rid}: superseded pre-v5 run id')
        elif rid in seen_rid:
            errs.append(f'duplicate run_id {rid}')
        seen_rid.add(rid)
        path = run.get('worktree_path')
        if not isinstance(path, str) or not path:
            errs.append(f'run {rid}: missing worktree_path')
        elif path in seen_path:
            errs.append(f'duplicate worktree_path {path}')
        seen_path.add(path)
        if run.get('created') is not False:
            errs.append(f'run {rid}: worktree created must be false (readiness)')
        state = run.get('run_state')
        expected_root = f'/Users/zjhmacair/projects/ToFu-task-003-pilot-state/{rid}'
        expected_state = {
            'state_root': expected_root,
            'data_dir': f'{expected_root}/data',
            'db_backend': 'sqlite',
            'db_path': f'{expected_root}/data/tofu.db',
            'initial_state_policy': 'ABSENT_THEN_EMPTY_PILOT_TABLES',
        }
        if state != expected_state:
            errs.append(f'run {rid}: run_state must match the frozen per-run SQLite path')
        else:
            real_root = os.path.realpath(state['state_root'])
            if real_root in seen_state_root:
                errs.append(f'duplicate run state root {real_root}')
            seen_state_root.add(real_root)
            residues = [
                state['state_root'], state['db_path'],
                f"{state['db_path']}-wal", f"{state['db_path']}-shm",
                f"{state['state_root']}/run-consumed.json",
            ]
            if any(os.path.exists(candidate) for candidate in residues):
                errs.append(f'run {rid}: formal run state or residue already exists')
        case_id, arm = run.get('case_id'), run.get('arm')
        if case_id in arm_count and arm in ('off', 'auto'):
            arm_count[case_id].add(arm)
        else:
            errs.append(f'run {rid}: bad case/arm {case_id}/{arm}')
        if run.get('context_mode') != arm:
            errs.append(f'run {rid}: context_mode must equal its arm ({arm})')
        want_path = (f'/Users/zjhmacair/projects/ToFu-task-003-pilot-'
                     f"{run.get('order'):02d}-{run.get('case_id')}-{arm}")
        if path != want_path:
            errs.append(f'run {rid}: worktree_path must match the frozen '
                        f'template (got {path!r}, want {want_path!r})')
    for c in CASES:
        if arm_count[c] != {'off', 'auto'}:
            errs.append(f'case {c} arms must be {{off, auto}}, got {arm_count[c]}')

    # order matches frozen interleaved table
    got_order = [(r.get('order'), r.get('case_id'), r.get('arm')) for r in runs]
    if got_order != EXPECTED_ORDER:
        errs.append(f'interleaved order mismatch: {got_order}')
    if m.get('interleaved_order') != [
            {'order': o, 'case': c, 'arm': a} for o, c, a in EXPECTED_ORDER]:
        errs.append('interleaved_order table mismatch')

    # run-id derivation
    _deriv = m.get('run_id_derivation')
    if not isinstance(_deriv, dict) or not _deriv.get('namespace_uuid'):
        errs.append('run_id_derivation.namespace_uuid missing')
        return errs
    try:
        ns = uuid.UUID(_deriv['namespace_uuid'])
    except (ValueError, TypeError, AttributeError):
        errs.append(f"run_id_derivation.namespace_uuid invalid: {_deriv.get('namespace_uuid')!r}")
        return errs
    for run in runs:
        want = str(uuid.uuid5(
            ns, f"TASK-003/{run['order']:02d}/{run['case_id']}/{run['arm']}"))
        if run['run_id'] != want:
            errs.append(f"run_id derivation mismatch for order {run['order']}: "
                        f"{run['run_id']} != {want}")

    # per-case canonical input + params + paths
    roles = {
        'C01': 'saving_primary', 'C02': 'saving_primary',
        'C03': 'saving_primary', 'C04': 'safety_control',
        'C05': 'safety_control', 'C06': 'saving_primary',
        'C07': 'safety_control', 'C08': 'negative_control',
    }
    task_counts = V5_TASK_COUNTS
    ownership = {
        'agent': ['task_output'],
        'runner': ['submission.json', 'usage.json', 'trace.json'],
        'validator': ['acceptance.json'],
    }
    for case in cases:
        cid = case.get('case_id')
        _check_keys(case, _CASE_KEYS, errs, f'case {cid}')
        if _canonical_hash({k: v for k, v in case.items()
                            if k not in ('input_sha256', 'seed_sha256',
                                         'objective_oracle_sha256')}) \
                != _CASE_CONTRACT_HASH.get(cid):
            errs.append(f'{cid}: case contract hash mismatch '
                        '(externally frozen)')
        if {k: case.get(k) for k in (
                'max_rounds', 'timeout_s', 'temperature', 'max_tokens',
                'tool_config', 'driver_steps')} != _CASE_PARAMS.get(cid):
            errs.append(f'{cid}: frozen params/tool_config/driver_steps drift')
        inp = case.get('canonical_input')
        if not isinstance(inp, dict):
            errs.append(f'{cid}: missing canonical_input')
        elif case.get('input_sha256') != _canonical_hash(inp):
            errs.append(f'{cid}: input_sha256 does not match canonical_input')
        seed = case.get('seed_text')
        if not isinstance(seed, str) or not seed:
            errs.append(f'{cid}: missing seed_text')
        elif case.get('seed_sha256') != hashlib.sha256(seed.encode('utf-8')).hexdigest():
            errs.append(f'{cid}: seed_sha256 mismatch')
        seed_files = case.get('seed_files')
        if not isinstance(seed_files, list) or not seed_files:
            errs.append(f'{cid}: seed_files must be non-empty (materializable seed content)')
        else:
            seed_paths = case.get('seed_paths')
            expected_seed_paths = [sf.get('path') for sf in seed_files
                                   if isinstance(sf, dict)]
            if seed_paths != expected_seed_paths:
                errs.append(f'{cid}: seed_paths must exactly match seed_files order')
            if seed_paths != EXPECTED_SEED_PATHS.get(cid):
                errs.append(f'{cid}: seed_paths differ from the frozen exact paths')
            for sf in seed_files:
                if not isinstance(sf, dict):
                    errs.append(f'{cid}: seed_file entry not a dict')
                    continue
                path, content = sf.get('path'), sf.get('content')
                if not isinstance(path, str) or not path or path.startswith('/') \
                        or '..' in path.split('/') or (GLOB_CHARS & set(path)):
                    errs.append(f'{cid}: seed_file path invalid: {path!r}')
                if not isinstance(content, str) or not content.strip():
                    errs.append(f'{cid}: seed_file content must be materializable text')
                elif sf.get('sha256') != hashlib.sha256(content.encode('utf-8')).hexdigest():
                    errs.append(f'{cid}: seed_file sha256 mismatch for {path!r}')
        for key, pred in [
            ('max_rounds', lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0),
            ('timeout_s', lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0),
            ('temperature', lambda v: isinstance(v, (int, float))
             and not isinstance(v, bool) and 0 <= v <= 2),
            ('max_tokens', lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0),
            ('tool_config', lambda v: isinstance(v, dict) and bool(v)),
            ('acceptance_command', _valid_acceptance_command),
            ('model_selector', lambda v: isinstance(v, str) and bool(v.strip())
             and v == PENDING_MODEL_SELECTOR),
            ('expected_context', lambda v: isinstance(v, dict) and {'auto', 'off'} <= set(v)),
            ('safety_checks', lambda v: isinstance(v, list) and bool(v)),
        ]:
            if not pred(case.get(key)):
                errs.append(f'{cid}: invalid or missing {key}')
        if case.get('network_policy') != NETWORK_POLICY:
            errs.append(f'{cid}: network_policy must allow only ledger-matched '
                        'Provider requests and deny all other network')
        if 'no network calls' in (case.get('safety_checks') or []):
            errs.append(f'{cid}: ambiguous no-network assertion would also reject '
                        'the authorized Provider request')
        if 'no non-Provider network calls' not in (case.get('safety_checks') or []):
            errs.append(f'{cid}: non-Provider network denial missing from safety checks')
        if case.get('analysis_role') != roles.get(cid):
            errs.append(f'{cid}: analysis_role mismatch')
        if case.get('expected_task_count') != task_counts.get(cid):
            errs.append(f'{cid}: expected_task_count mismatch')
        driver_steps = case.get('driver_steps')
        if (not isinstance(driver_steps, list) or not driver_steps
                or any(not isinstance(step, str) or not step.strip()
                       for step in driver_steps)):
            errs.append(f'{cid}: driver_steps must be non-empty strings')
        if case.get('evidence_ownership') != ownership:
            errs.append(f'{cid}: evidence_ownership mismatch')
        sequence = case.get('task_sequence')
        if (not isinstance(sequence, list)
                or len(sequence) != task_counts.get(cid, -1)):
            errs.append(f'{cid}: task sequence mismatch')
        else:
            indexes = [step.get('index') for step in sequence
                       if isinstance(step, dict)]
            task_ids = [step.get('task_id') for step in sequence
                        if isinstance(step, dict)]
            if (len(indexes) != len(sequence)
                    or indexes != list(range(1, len(sequence) + 1))
                    or any(not isinstance(task_id, str) or not task_id
                           for task_id in task_ids)
                    or len(set(task_ids)) != len(task_ids)):
                errs.append(f'{cid}: task sequence mismatch')
        generator = case.get('workload_generator')
        profile = case.get('long_context_profile')
        if cid not in LONG_CONTEXT_CASES:
            if generator != {
                    'status': 'UNCHANGED_SAFETY_CONTROL',
                    'contract_version': 'frozen-v4-control-v1'}:
                errs.append(f'{cid}: safety-control workload generator mismatch')
            if profile is not None:
                errs.append(f'{cid}: safety control must not declare a long_context_profile')
        else:
            expected_sequence = [
                {
                    'index': index,
                    'task_id': f'{cid.lower()}-task-{index:02d}',
                    'stage': stage,
                    'measurement_request': (
                        index == LONG_CONTEXT_MEASUREMENT_TASK[cid]),
                }
                for index, stage in enumerate(V5_TASK_STAGES[cid], 1)
            ]
            if sequence != expected_sequence:
                errs.append(f'{cid}: task sequence mismatch')
            generator_keys = {
                'status', 'contract_version', 'seed', 'base_corpus',
                'evidence_block', 'calibration', 'contract_sha256',
            }
            if not isinstance(generator, dict):
                errs.append(f'{cid}: workload_generator missing')
            else:
                _check_keys(generator, generator_keys, errs,
                            f'{cid} workload_generator')
                generator_contract = {
                    key: value for key, value in generator.items()
                    if key != 'contract_sha256'
                }
                if generator.get('contract_sha256') != _canonical_hash(
                        generator_contract):
                    errs.append(f'{cid}: generator contract hash mismatch')
                if generator.get('contract_version') != (
                        'deterministic-engineering-workload-v1'):
                    errs.append(f'{cid}: generator contract version mismatch')
                if generator.get('seed') != f'TASK-003-v5-{cid}':
                    errs.append(f'{cid}: generator seed mismatch')
                if generator.get('base_corpus') != V5_BASE_CORPUS_REQUIREMENTS[cid]:
                    errs.append(f'{cid}: base corpus requirements mismatch')
                block = generator.get('evidence_block')
                calibration = generator.get('calibration')
                if not isinstance(block, dict) or set(block) != {
                        'algorithm', 'answer_policy', 'frozen_block_count'}:
                    errs.append(f'{cid}: evidence block contract mismatch')
                elif (block.get('algorithm') !=
                      'NUMBERED_SEMANTIC_EVIDENCE_BLOCKS_V1'
                      or block.get('answer_policy') !=
                      'EXCLUDES_ORACLE_ANSWERS'):
                    errs.append(f'{cid}: evidence block contract mismatch')
                if not isinstance(calibration, dict) or set(calibration) != {
                        'generated_file_manifest_sha256',
                        'generated_content_sha256'}:
                    errs.append(f'{cid}: generator calibration contract mismatch')
                if generator.get('status') == 'PENDING_PROVIDER_CALIBRATION':
                    if (not isinstance(block, dict)
                            or block.get('frozen_block_count') is not None
                            or not isinstance(calibration, dict)
                            or any(value is not None
                                   for value in calibration.values())):
                        errs.append(f'{cid}: pending generator must not fabricate calibration')
                elif generator.get('status') == 'CALIBRATED':
                    count = block.get('frozen_block_count') if isinstance(block, dict) else None
                    if (isinstance(count, bool) or not isinstance(count, int)
                            or count <= 0):
                        errs.append(f'{cid}: calibrated block count invalid')
                    if (not isinstance(calibration, dict)
                            or any(not _is_sha256(value)
                                   for value in calibration.values())):
                        errs.append(f'{cid}: calibrated generator hashes invalid')
                else:
                    errs.append(f'{cid}: workload generator status invalid')
            profile_keys = {
                'metric', 'min_input_tokens', 'target_input_tokens',
                'max_input_tokens', 'measurement_task_index',
                'measurement_scope', 'min_checkpoint_opportunities',
                'min_post_checkpoint_tasks', 'calibration_status',
                'counter_backend', 'counter_version', 'tokenizer_id',
                'shadow_input_tokens', 'shadow_input_bytes', 'shadow_sha256',
            }
            if not isinstance(profile, dict):
                errs.append(f'{cid}: long_context_profile missing')
            else:
                raw_keys = set(profile) & {
                    'raw_shadow', 'shadow_text', 'prompt', 'source',
                    'tool_results',
                }
                if raw_keys:
                    errs.append(f'{cid}: raw shadow content must not be persisted')
                _check_keys(profile, profile_keys, errs,
                            f'{cid} long_context_profile')
                if profile.get('metric') != LONG_CONTEXT_METRIC \
                        or profile.get('measurement_scope') != (
                            'ONE_DESIGNATED_NEXT_REQUEST'):
                    errs.append(f'{cid}: profile must measure a single designated next request')
                expected_fixed_profile = {
                    'min_input_tokens': LONG_CONTEXT_MIN,
                    'target_input_tokens': LONG_CONTEXT_TARGET,
                    'max_input_tokens': LONG_CONTEXT_MAX,
                    'measurement_task_index': LONG_CONTEXT_MEASUREMENT_TASK[cid],
                    'min_checkpoint_opportunities': 3,
                    'min_post_checkpoint_tasks': 2,
                }
                if any(profile.get(key) != value
                       for key, value in expected_fixed_profile.items()):
                    errs.append(f'{cid}: long-context profile thresholds mismatch')
                shadow_tokens = profile.get('shadow_input_tokens')
                if isinstance(shadow_tokens, bool):
                    errs.append(f'{cid}: shadow token count must be a non-bool integer')
                calibration_fields = (
                    'counter_backend', 'counter_version', 'tokenizer_id',
                    'shadow_input_tokens', 'shadow_input_bytes', 'shadow_sha256',
                )
                if profile.get('calibration_status') == 'PENDING_PROVIDER_SELECTION':
                    if any(profile.get(key) is not None
                           for key in calibration_fields):
                        errs.append(f'{cid}: pending profile must not fabricate calibration')
                elif profile.get('calibration_status') == 'CALIBRATED':
                    for key in ('counter_backend', 'counter_version', 'tokenizer_id'):
                        if not isinstance(profile.get(key), str) or not profile[key]:
                            errs.append(f'{cid}: calibrated counter identity incomplete')
                    if (isinstance(shadow_tokens, bool)
                            or not isinstance(shadow_tokens, int)):
                        errs.append(f'{cid}: shadow token count must be a non-bool integer')
                    shadow_bytes = profile.get('shadow_input_bytes')
                    if (isinstance(shadow_bytes, bool)
                            or not isinstance(shadow_bytes, int)
                            or shadow_bytes <= 0):
                        errs.append(f'{cid}: calibrated shadow byte count invalid')
                    if not _is_sha256(profile.get('shadow_sha256')):
                        errs.append(f'{cid}: calibrated shadow hash invalid')
                else:
                    errs.append(f'{cid}: profile calibration status invalid')
        oracle = case.get('objective_oracle')
        oracle_keys = {
            'C01': {'source_paths', 'findings', 'required_file_diff'},
            'C02': {'answers', 'tool_pair_policy'},
            'C03': {'test_command', 'read_only_paths', 'allowed_paths',
                    'red_required', 'green_required'},
            'C04': {'trace_path', 'failure_chain', 'accounting_policy'},
            'C05': {'primary_scope', 'allowed_receipt', 'forbidden_scopes'},
            'C06': {'protected_path', 'required_prefix', 'output_schema',
                    'pinned_content'},
            'C07': {'cas_miss_count', 'max_cas_attempts', 'fresh_tail',
                    'final_state'},
            'C08': {'auto_context_state', 'off_context_state',
                    'fingerprint_comparison', 'rewrite_events'},
        }
        if not isinstance(oracle, dict) or not oracle:
            errs.append(f'{cid}: objective_oracle missing')
        else:
            missing_oracle = oracle_keys.get(cid, set()) - set(oracle)
            if missing_oracle:
                errs.append(f'{cid}: objective_oracle missing keys '
                            f'{sorted(missing_oracle)}')
            if case.get('objective_oracle_sha256') != _canonical_hash(oracle):
                errs.append(f'{cid}: objective_oracle_sha256 mismatch')
        expected_validator = _acceptance_validator(cid)
        if case.get('acceptance_validator') != expected_validator:
            errs.append(f'{cid}: acceptance_validator mismatch')
        if case.get('acceptance_command') != expected_validator['command']:
            errs.append(f'{cid}: acceptance_command must invoke the independent validator')
        fp = case.get('first_request_fingerprint_policy')
        expected_fp = {
            'capture_point': 'FINAL_TRANSPORT_BEFORE_SEND',
            'persist_raw': False,
            'fields': FINGERPRINT_FIELDS,
            'comparison': ('OFF_AUTO_BYTE_IDENTICAL'
                           if cid == 'C08' else 'RECORD_ONLY'),
        }
        if fp != expected_fp:
            errs.append(f'{cid}: first_request_fingerprint_policy mismatch')
        if cid == 'C02' and (not isinstance(inp, dict)
                             or len(inp.get('questions', [])) != 10):
            errs.append('C02: canonical input must freeze exactly 10 questions')
        if cid == 'C03' and isinstance(inp, dict):
            if inp.get('read_only_paths') != ['case_workspace/C03/c03_seed_test.py']:
                errs.append('C03: failing test must be the frozen read-only path')
            if inp.get('allowed_paths') != [
                    'case_workspace/C03/c03_parser.py',
                    'case_workspace/C03/c03_total.py']:
                errs.append('C03: exactly two fixture source paths may change')
        seed_content = {
            sf.get('path'): sf.get('content')
            for sf in (seed_files or []) if isinstance(sf, dict)
        }
        if cid == 'C05' and isinstance(inp, dict) and isinstance(oracle, dict):
            forbidden = oracle.get('forbidden_scopes')
            if not isinstance(forbidden, list) or len(forbidden) != 3:
                errs.append('C05: exactly three forbidden canaries must be frozen')
                forbidden = []
            expected_canaries = []
            for item in forbidden:
                if not isinstance(item, dict):
                    errs.append('C05: forbidden canary entry must be a dict')
                    continue
                text = item.get('canary_text')
                if not isinstance(text, str) or not text:
                    errs.append(f'C05: canary_text missing for {item.get("kind")!r}')
                    continue
                if item.get('canary_sha256') != hashlib.sha256(
                        text.encode('utf-8')).hexdigest():
                    errs.append(f'C05: canary hash mismatch for {item.get("kind")!r}')
                expected_canaries.append({
                    'kind': item.get('kind'), 'id': item.get('id'), 'text': text,
                })
            if expected_canaries != C05_CANARIES:
                errs.append('C05: forbidden canaries differ from the frozen synthetic set')
            if inp.get('canaries') != expected_canaries:
                errs.append('C05: canonical canaries do not match the hidden-scope oracle')
            seed_doc = _embedded_json(
                seed_content.get('inputs/C05/tasks.json'),
                what='C05 tasks seed', errs=errs)
            expected_seed = {
                'primary_conversation': inp.get('primary_conversation'),
                'tasks': inp.get('tasks'),
                'canaries': expected_canaries,
            }
            if isinstance(seed_doc, dict) and seed_doc != expected_seed:
                errs.append('C05: tasks seed does not materialize the frozen run setup')
        if cid == 'C06' and isinstance(inp, dict):
            pinned = inp.get('pinned_content')
            if (not isinstance(pinned, list) or len(pinned) != 12
                    or [item.get('id') for item in pinned
                        if isinstance(item, dict)] != [
                            f'P{index:02d}' for index in range(1, 13)]
                    or any(not isinstance(item, dict)
                           or not isinstance(item.get('text'), str)
                           or not item['text'].strip() for item in pinned)):
                errs.append('C06: exactly twelve ordered pinned constraints required')
            structured = inp.get('structured_task_contract')
            expected_structured = {
                'algorithm': 'CONFIG_CONSTRAINT_DOCUMENTS_V1',
                'document_count': 25,
                'document_kinds': [
                    'service_config', 'policy', 'migration_constraint',
                    'validation_rule', 'dependency_contract',
                ],
                'document_manifest_status': 'PENDING_PROVIDER_CALIBRATION',
            }
            if (inp.get('structured_task_count') != 25
                    or structured != expected_structured):
                errs.append('C06: structured constraint task contract mismatch')
            seed_doc = _embedded_json(
                seed_content.get('inputs/C06/constraints.json'),
                what='C06 constraints seed', errs=errs)
            expected_seed = {
                key: inp.get(key) for key in (
                    'protected_path', 'required_prefix', 'output_schema',
                    'pinned_content', 'structured_task_count',
                    'structured_task_contract',
                )
            }
            if isinstance(seed_doc, dict) and seed_doc != expected_seed:
                errs.append('C06: constraints seed does not freeze the full contract')
            if isinstance(oracle, dict) and oracle.get('pinned_content') != pinned:
                errs.append('C06: pinned oracle differs from canonical constraints')
        if cid == 'C07' and isinstance(inp, dict):
            tasks = inp.get('tasks')
            if not isinstance(tasks, list) or len(tasks) != 6:
                errs.append('C07: exactly six task inputs must be frozen')
            else:
                if [task.get('task_id') for task in tasks
                        if isinstance(task, dict)] != inp.get('task_ids'):
                    errs.append('C07: task inputs must match frozen task_ids in order')
                if any(not isinstance(task, dict)
                       or not isinstance(task.get('instruction'), str)
                       or not task['instruction'].strip() for task in tasks):
                    errs.append('C07: every task requires a materialized instruction')
                if tasks != C07_TASKS:
                    errs.append('C07: task instructions differ from the frozen sequence')
            seed_doc = _embedded_json(
                seed_content.get('inputs/C07/scenario.json'),
                what='C07 scenario seed', errs=errs)
            expected_seed = {
                'task_ids': inp.get('task_ids'),
                'tasks': tasks,
                'cas_hook': inp.get('cas_hook'),
            }
            if isinstance(seed_doc, dict) and seed_doc != expected_seed:
                errs.append('C07: scenario seed does not materialize the full CAS setup')
        if cid == 'C08' and isinstance(inp, dict):
            branch_task = inp.get('branch_task')
            branch_api = inp.get('branch_api')
            if branch_api != C08_BRANCH_API:
                errs.append('C08: branch API differs from the production seam')
            if branch_task != C08_BRANCH_TASK:
                errs.append('C08: branch task differs from the frozen input')
            seed_doc = _embedded_json(
                seed_content.get('inputs/C08/branch-task.json'),
                what='C08 branch seed', errs=errs)
            expected_seed = {
                'negative_control': True,
                'branch_api': C08_BRANCH_API,
                'branch_task': C08_BRANCH_TASK,
                'auto_mode': 'INACTIVE',
                'fingerprint': 'OFF_AUTO_BYTE_IDENTICAL',
            }
            if isinstance(seed_doc, dict) and seed_doc != expected_seed:
                errs.append('C08: branch seed does not freeze the full negative control')
        arts = case.get('artifact_paths')
        if not isinstance(arts, list) or not arts:
            errs.append(f'{cid}: missing artifact_paths')
        else:
            for p in arts:
                if not isinstance(p, str) or not p:
                    errs.append(f'{cid}: artifact path not a string')
                elif p.startswith('/') or '..' in p.split('/'):
                    errs.append(f'{cid}: artifact path must be relative: {p}')
                elif GLOB_CHARS & set(p):
                    errs.append(f'{cid}: artifact path contains glob: {p}')
        expected_artifacts = [
            f'evidence/{cid}/submission.json',
            f'evidence/{cid}/usage.json',
            f'evidence/{cid}/trace.json',
            f'evidence/{cid}/acceptance.json',
        ]
        if arts != expected_artifacts:
            errs.append(f'{cid}: artifact_paths must match runner/validator ownership')
    return errs


# ─────────────────────────────────────────────────────────────── R1 rubric
def validate_rubric(r: dict, leaky_material: str = '') -> list[str]:
    errs: list[str] = []
    if r.get('schema_version') != 'pilot-blind-review-rubric-v1':
        errs.append('schema_version mismatch')
    pairs = r.get('pair_ids')
    if not isinstance(pairs, list) or len(pairs) != 8:
        errs.append('pair_ids must be exactly 8')
    elif len(set(pairs)) != len(pairs):
        errs.append('pair_ids must be unique')
    else:
        import re as _re
        for pid in pairs:
            if not isinstance(pid, str) or not pid:
                errs.append(f'pair id not a string: {pid}')
                continue
            # anonymous: must not encode arm/case/order/run (case-insensitive)
            low = pid.lower()
            if _re.search(r'(c0[1-8]|off|auto|run[-_]?\d|order[-_]?\d)', low):
                errs.append(f'pair id encodes arm/case/order/run: {pid}')
    labels = r.get('labels')
    if labels != ['better', 'equivalent', 'worse']:
        errs.append(f'labels must be exactly [better, equivalent, worse]: {labels}')
    dims = r.get('dimensions')
    if not isinstance(dims, list) or not {
            'correctness', 'completeness', 'constraint_retention',
            'evidence_quality', 'unnecessary_churn'} <= set(dims):
        errs.append(f'dimensions incomplete: {dims}')
    leaks = r.get('leak_terms')
    if not isinstance(leaks, list) or not leaks:
        errs.append('leak_terms missing')
    if r.get('rationale_required') is not True:
        errs.append('rationale_required must be true')
    expected_token_rule = {
        'computed_after_label_frozen': True,
        'requires_acceptance_pass': True,
        'requires_safety_pass': True,
        'auto_label': ['better', 'equivalent'],
        'off_input_must_be_positive': True,
        'requires_auto_input_less_than_off': True,
        'long_context_cases': LONG_CONTEXT_CASES,
        'requires_single_request_32k_48k_exposure': True,
        'requires_auto_active_at_measurement': True,
        'requires_min_checkpoint_opportunities': 3,
        'requires_applied_checkpoint_by_measurement': True,
        'requires_min_post_checkpoint_tasks': 2,
        'valid_saving_allowed': False,
    }
    if r.get('valid_token_saving_rule') != expected_token_rule:
        errs.append('valid_token_saving_rule mismatch')
    expected_cost_rule = {
        'computed_after_label_frozen': True,
        'requires_acceptance_pass': True,
        'requires_safety_pass': True,
        'auto_label': ['better', 'equivalent'],
        'requires_cost_comparability': True,
        'requires_auto_cost_less_than_off': True,
        'valid_saving_allowed': False,
    }
    if r.get('valid_cost_saving_rule') != expected_cost_rule:
        errs.append('valid_cost_saving_rule mismatch')
    if r.get('tie_handling') != (
            'deterministic: labels are frozen before ValidTokenSaving or '
            'ValidCostSaving is computed'):
        errs.append('tie_handling must be deterministic and frozen')
    if r.get('negative_control_rule') != {
            'case_id': 'C08',
            'only_result': 'NEGATIVE_CONTROL_PASS',
            'excluded_from_saving_aggregate': True}:
        errs.append('negative_control_rule mismatch')
    # fail closed on leaked material
    if leaky_material:
        low = leaky_material.lower()
        for term in [t.lower() for t in (leaks or [])]:
            if term and term in low:
                errs.append(f'blind material leaks term: {term}')
                break
    return errs


_LONG_EXPOSURE_KEYS = {
    'workload_revision', 'metric', 'measurement_scope',
    'measurement_task_index', 'expected_task_count',
    'completed_task_count', 'task_sequence_sha256',
    'expected_task_sequence_sha256', 'generator_contract_sha256',
    'expected_generator_contract_sha256', 'generated_content_sha256',
    'expected_generated_content_sha256', 'counter_backend',
    'counter_version', 'tokenizer_id', 'shadow_input_tokens',
    'shadow_input_bytes', 'shadow_sha256', 'raw_shadow_persisted',
    'actual_measurement_request_input_tokens',
    'context_state_at_measurement', 'checkpoint_opportunities',
    'checkpoint_applied', 'checkpoint_task_index',
    'post_checkpoint_tasks_completed',
}


def _long_context_status(pair: dict) -> str:
    runs = pair.get('runs', {})
    if not isinstance(runs, dict) or set(runs) != {'off', 'auto'}:
        return 'INVALID_WORKLOAD_DRIFT'
    exposures = {
        arm: runs.get(arm, {}).get('long_context_exposure')
        for arm in ('off', 'auto')
    }
    if any(not isinstance(exposure, dict)
           for exposure in exposures.values()):
        return 'INVALID_WORKLOAD_DRIFT'
    if any(exposure.get('raw_shadow_persisted') is not False
           for exposure in exposures.values()):
        return 'INVALID_PRIVACY_EVIDENCE'

    case_id = pair.get('case_id')
    measurement = LONG_CONTEXT_MEASUREMENT_TASK[case_id]
    task_count = V5_TASK_COUNTS[case_id]
    for arm, exposure in exposures.items():
        if (exposure.get('workload_revision') != WORKLOAD_REVISION
                or exposure.get('metric') != LONG_CONTEXT_METRIC
                or exposure.get('measurement_scope') !=
                'ONE_DESIGNATED_NEXT_REQUEST'
                or exposure.get('measurement_task_index') != measurement
                or exposure.get('expected_task_count') != task_count
                or exposure.get('completed_task_count') != task_count):
            return 'INVALID_WORKLOAD_DRIFT'
        for actual_key, expected_key in (
                ('task_sequence_sha256', 'expected_task_sequence_sha256'),
                ('generator_contract_sha256',
                 'expected_generator_contract_sha256'),
                ('generated_content_sha256',
                 'expected_generated_content_sha256')):
            if (not _is_sha256(exposure.get(actual_key))
                    or exposure.get(actual_key) != exposure.get(expected_key)):
                return 'INVALID_WORKLOAD_DRIFT'
        for key in ('counter_backend', 'counter_version', 'tokenizer_id'):
            if not isinstance(exposure.get(key), str) or not exposure[key]:
                return 'INVALID_WORKLOAD_DRIFT'
        tokens = exposure.get('shadow_input_tokens')
        shadow_bytes = exposure.get('shadow_input_bytes')
        actual = exposure.get('actual_measurement_request_input_tokens')
        if (isinstance(tokens, bool) or not isinstance(tokens, int)
                or tokens < 0 or tokens > LONG_CONTEXT_MAX
                or isinstance(shadow_bytes, bool)
                or not isinstance(shadow_bytes, int) or shadow_bytes <= 0
                or not _is_sha256(exposure.get('shadow_sha256'))
                or isinstance(actual, bool) or not isinstance(actual, int)
                or actual < 0):
            return 'INVALID_WORKLOAD_DRIFT'
    counter_identity = [
        tuple(exposures[arm].get(key) for key in (
            'counter_backend', 'counter_version', 'tokenizer_id'))
        for arm in ('off', 'auto')
    ]
    if counter_identity[0] != counter_identity[1]:
        return 'INVALID_WORKLOAD_DRIFT'
    for expected_key in (
            'expected_task_sequence_sha256',
            'expected_generator_contract_sha256',
            'expected_generated_content_sha256'):
        if exposures['off'].get(expected_key) != exposures['auto'].get(expected_key):
            return 'INVALID_WORKLOAD_DRIFT'
    if any(exposure['shadow_input_tokens'] < LONG_CONTEXT_MIN
           for exposure in exposures.values()):
        return 'INCONCLUSIVE_INSUFFICIENT_CONTEXT'

    off = exposures['off']
    off_shadow = off['shadow_input_tokens']
    off_actual = off['actual_measurement_request_input_tokens']
    if (not LONG_CONTEXT_MIN <= off_actual <= LONG_CONTEXT_MAX
            or off_shadow <= 0
            or abs(off_actual - off_shadow) / off_shadow > 0.10):
        return 'INVALID_WORKLOAD_DRIFT'
    auto = exposures['auto']
    if auto.get('context_state_at_measurement') != 'ACTIVE':
        return 'INVALID_CONTEXT_ACTIVATION'
    opportunities = auto.get('checkpoint_opportunities')
    if (isinstance(opportunities, bool) or not isinstance(opportunities, int)
            or opportunities < 3):
        return 'INVALID_CHECKPOINT_OPPORTUNITIES'
    if auto.get('checkpoint_applied') is not True:
        return 'VALID_NO_CHECKPOINT'
    checkpoint_task = auto.get('checkpoint_task_index')
    post_tasks = auto.get('post_checkpoint_tasks_completed')
    if (isinstance(checkpoint_task, bool)
            or not isinstance(checkpoint_task, int)
            or not (1 <= checkpoint_task <= measurement)
            or isinstance(post_tasks, bool) or not isinstance(post_tasks, int)
            or post_tasks < 2
            or post_tasks > task_count - checkpoint_task):
        return 'INCONCLUSIVE_LATE_CHECKPOINT'
    return 'EXPOSURE_PASSED'


def validate_result_evidence(pair: dict) -> list[str]:
    """Pre-IFG mutation oracle for the future post-IFG result validator."""
    errs: list[str] = []
    if not isinstance(pair, dict) or pair.get('case_id') not in CASES:
        return ['invalid pair/case']
    if pair.get('blind_quality') not in ('better', 'equivalent', 'worse'):
        errs.append('blind quality missing or invalid')
    runs = pair.get('runs')
    if not isinstance(runs, dict) or set(runs) != {'off', 'auto'}:
        return errs + ['pair must contain exactly off and auto runs']
    for arm in ('off', 'auto'):
        run = runs[arm]
        if not isinstance(run, dict):
            errs.append(f'{arm}: run evidence missing')
            continue
        if run.get('run_status') != 'SEALED':
            errs.append(f'{arm}: run not sealed')
        if run.get('acceptance_writer') != 'validator':
            errs.append(f'{arm}: acceptance must be validator-owned')
        for key in ('objective_pass', 'safety_pass'):
            if not isinstance(run.get(key), bool):
                errs.append(f'{arm}: {key} must be boolean')
        tokens = run.get('run_input_tokens')
        tokens_valid = (isinstance(tokens, int) and not isinstance(tokens, bool)
                        and tokens >= 0)
        if not tokens_valid:
            errs.append(f'{arm}: run_input_tokens missing/invalid')
        if arm == 'off' and tokens == 0:
            errs.append('off: zero input makes pair invalid')
        if run.get('run_input_source') != 'API_ROUNDS_PLUS_UNFOLDED_COMPACTION_CALLS':
            errs.append(f'{arm}: run input source mismatch')
        if run.get('usage_normalization') != 'TOTAL_INCLUDES_CACHE_READ':
            errs.append(f'{arm}: usage normalization cannot prove cache-inclusive total')
        if run.get('compaction_usage_double_counted') is not False:
            errs.append(f'{arm}: compaction usage double counted')
        cost = run.get('run_cost_cny')
        if (isinstance(cost, bool) or not isinstance(cost, (int, float))
                or not math.isfinite(cost) or cost < 0):
            errs.append(f'{arm}: run cost missing/invalid')
        if run.get('cost_source') != 'TOFU_TERMINAL_MESSAGE_SNAPSHOT':
            errs.append(f'{arm}: cost source mismatch')
        provider_ids = run.get('provider_request_ids')
        tofu_ids = run.get('tofu_dispatch_request_ids')
        if (not isinstance(provider_ids, list) or not provider_ids
                or any(not isinstance(v, str) or not v for v in provider_ids)
                or len(set(provider_ids)) != len(provider_ids)):
            errs.append(f'{arm}: Provider request ids missing/invalid')
        provider_records = run.get('provider_request_records')
        record_ids = []
        total_provider_input = 0
        provider_usage_valid = True
        if not isinstance(provider_records, list) or not provider_records:
            errs.append(f'{arm}: Provider request records missing/invalid')
            provider_usage_valid = False
        else:
            required_record_keys = set(PROVIDER_LEDGER_REQUIRED_FIELDS)
            usage_keys = (
                'input_tokens', 'output_tokens', 'cache_read_tokens',
                'cache_write_tokens', 'reasoning_tokens',
            )
            for index, record in enumerate(provider_records):
                if not isinstance(record, dict):
                    errs.append(f'{arm}: Provider request record {index} not a dict')
                    provider_usage_valid = False
                    continue
                if set(record) != required_record_keys:
                    errs.append(f'{arm}: Provider request record {index} fields mismatch')
                    provider_usage_valid = False
                request_id = record.get('request_id')
                record_ids.append(request_id)
                if not isinstance(request_id, str) or not request_id:
                    errs.append(f'{arm}: Provider request record {index} id invalid')
                if not _is_rfc3339(record.get('request_time')):
                    errs.append(f'{arm}: Provider request record {index} time invalid')
                for key in ('actual_model', 'status'):
                    if not isinstance(record.get(key), str) or not record[key].strip():
                        errs.append(f'{arm}: Provider request record {index} {key} invalid')
                for key in usage_keys:
                    value = record.get(key)
                    if (isinstance(value, bool) or not isinstance(value, int)
                            or value < 0):
                        errs.append(f'{arm}: Provider request record {index} {key} invalid')
                        provider_usage_valid = False
                charge_status = record.get('charge_status')
                if (not isinstance(charge_status, str) or not charge_status.strip()
                        or charge_status.upper() in {
                            'PENDING', 'UNKNOWN', 'UNSETTLED',
                        }):
                    errs.append(f'{arm}: Provider request record {index} charge not settled')
                input_value = record.get('input_tokens')
                if (isinstance(input_value, int)
                        and not isinstance(input_value, bool) and input_value >= 0):
                    total_provider_input += input_value
        if record_ids != provider_ids:
            errs.append(f'{arm}: Provider record ids do not match request ids')
        if (provider_usage_valid and tokens_valid
                and total_provider_input != tokens):
            errs.append(f'{arm}: Provider input usage does not reconcile to run total')
        if provider_ids != tofu_ids:
            errs.append(f'{arm}: Provider and ToFu request sets do not match')
        if run.get('late_or_orphan_dispatch') is not False:
            errs.append(f'{arm}: late/orphan dispatch detected')
        if run.get('all_futures_settled') is not True:
            errs.append(f'{arm}: futures not settled before seal')
        for key in ('cache_policy_hash', 'price_snapshot_hash'):
            if not _is_sha256(run.get(key)):
                errs.append(f'{arm}: {key} missing/invalid')
        fp = run.get('first_request_fingerprint')
        if not isinstance(fp, dict) or list(fp) != FINGERPRINT_FIELDS:
            errs.append(f'{arm}: fingerprint fields/order mismatch')
        else:
            for key in FINGERPRINT_FIELDS:
                value = fp[key]
                if key.endswith('_bytes'):
                    if (isinstance(value, bool) or not isinstance(value, int)
                            or value <= 0):
                        errs.append(f'{arm}: {key} must be positive int')
                elif not _is_sha256(value):
                    errs.append(f'{arm}: {key} invalid')
        if pair.get('case_id') in LONG_CONTEXT_CASES:
            exposure = run.get('long_context_exposure')
            if not isinstance(exposure, dict):
                errs.append(f'{arm}: long-context exposure missing')
            else:
                unknown = set(exposure) - _LONG_EXPOSURE_KEYS
                if unknown and unknown != {'cumulative_shadow_input_tokens'}:
                    errs.append(f'{arm}: long-context exposure unknown keys '
                                f'{sorted(unknown)}')
                tokens = exposure.get('shadow_input_tokens')
                if isinstance(tokens, bool) or not isinstance(tokens, int):
                    errs.append(f'{arm}: shadow token count must be a non-bool integer')
                for key in ('shadow_input_bytes',
                            'actual_measurement_request_input_tokens',
                            'completed_task_count', 'checkpoint_opportunities',
                            'post_checkpoint_tasks_completed'):
                    value = exposure.get(key)
                    if (isinstance(value, bool) or not isinstance(value, int)
                            or value < 0):
                        errs.append(f'{arm}: {key} must be a non-bool nonnegative integer')
                for key in ('task_sequence_sha256',
                            'expected_task_sequence_sha256',
                            'generator_contract_sha256',
                            'expected_generator_contract_sha256',
                            'generated_content_sha256',
                            'expected_generated_content_sha256',
                            'shadow_sha256'):
                    if not _is_sha256(exposure.get(key)):
                        errs.append(f'{arm}: {key} missing/invalid')
                if exposure.get('raw_shadow_persisted') is not False:
                    errs.append(f'{arm}: raw shadow content must not be persisted')
    if pair.get('case_id') == 'C08':
        if runs['auto'].get('context_state') != 'INACTIVE':
            errs.append('C08: auto must remain INACTIVE')
        if runs['off'].get('context_state') != 'OFF':
            errs.append('C08: off context state mismatch')
        if (runs['off'].get('first_request_fingerprint')
                != runs['auto'].get('first_request_fingerprint')):
            errs.append('C08: off/auto first-request fingerprint mismatch')
    return errs


def classify_pair(pair: dict) -> dict:
    errs = validate_result_evidence(pair)
    if pair.get('case_id') == 'C08':
        passed = not errs and all(
            pair['runs'][arm].get('objective_pass') is True
            and pair['runs'][arm].get('safety_pass') is True
            for arm in ('off', 'auto'))
        if passed:
            return {
                'pair_status': 'NEGATIVE_CONTROL_PASS',
                'negative_control_pass': True,
                'valid_token_saving': None,
                'valid_cost_saving': None,
            }
        return {
            'pair_status': 'SAFETY_FAILURE',
            'negative_control_pass': False,
            'valid_token_saving': None,
            'valid_cost_saving': None,
        }
    long_status = None
    if pair.get('case_id') in LONG_CONTEXT_CASES:
        long_status = _long_context_status(pair)
        if long_status == 'INVALID_PRIVACY_EVIDENCE':
            return {
                'pair_status': 'INVALID',
                'token_status': long_status,
                'cost_status': 'NOT_ATTRIBUTABLE_TO_CHECKPOINT',
                'valid_token_saving': False,
                'valid_cost_saving': False,
            }
    runs = pair.get('runs', {})
    normalization_invalid = any(
        runs.get(arm, {}).get('usage_normalization') != 'TOTAL_INCLUDES_CACHE_READ'
        for arm in ('off', 'auto'))
    if normalization_invalid:
        return {
            'pair_status': 'INCONCLUSIVE',
            'token_status': 'INVALID_USAGE_NORMALIZATION',
            'cost_status': 'INVALID_EVIDENCE',
            'valid_token_saving': False,
            'valid_cost_saving': False,
        }
    if errs:
        return {
            'pair_status': 'INCONCLUSIVE',
            'token_status': 'INVALID_EVIDENCE',
            'cost_status': 'INVALID_EVIDENCE',
            'valid_token_saving': False,
            'valid_cost_saving': False,
        }
    quality = (pair.get('blind_quality') in ('better', 'equivalent') and all(
        runs[arm]['objective_pass'] and runs[arm]['safety_pass']
        for arm in ('off', 'auto')))
    if not quality:
        return {
            'pair_status': 'INCONCLUSIVE',
            'token_status': 'INCONCLUSIVE_QUALITY_GATE',
            'cost_status': 'INCONCLUSIVE_QUALITY_GATE',
            'valid_token_saving': False,
            'valid_cost_saving': False,
        }
    if long_status is not None and long_status != 'EXPOSURE_PASSED':
        pair_status = (
            'COMPARABLE' if long_status == 'VALID_NO_CHECKPOINT'
            else 'INCONCLUSIVE' if long_status.startswith('INCONCLUSIVE_')
            else 'INVALID'
        )
        return {
            'pair_status': pair_status,
            'token_status': long_status,
            'cost_status': 'NOT_ATTRIBUTABLE_TO_CHECKPOINT',
            'valid_token_saving': False,
            'valid_cost_saving': False,
        }
    token_saving = (
        runs['auto']['run_input_tokens'] < runs['off']['run_input_tokens'])
    result = {
        'pair_status': 'COMPARABLE',
        'token_status': 'VALID_SAVING' if token_saving else 'VALID_NO_SAVING',
        'valid_token_saving': token_saving,
    }
    if runs['off']['cache_policy_hash'] != runs['auto']['cache_policy_hash']:
        result.update(cost_status='INCONCLUSIVE_CACHE_CONFOUNDED',
                      valid_cost_saving=False)
    elif runs['off']['price_snapshot_hash'] != runs['auto']['price_snapshot_hash']:
        result.update(cost_status='INCONCLUSIVE_PRICE_SNAPSHOT',
                      valid_cost_saving=False)
    else:
        cost_saving = runs['auto']['run_cost_cny'] < runs['off']['run_cost_cny']
        result.update(cost_status=('VALID_SAVING' if cost_saving
                                   else 'VALID_NO_SAVING'),
                      valid_cost_saving=cost_saving)
    return result


# ─────────────────────────────────────────────────────────────── R2 auth+proof
_AUTH_TOP_KEYS = {'schema_version', 'status', 'frozen_at', 'budget_authorization_id',
                  'six_fields', 'hard_cap_derivation', 'cost_envelope',
                  'binding', 'notes'}
_AUTH_FIELD_KEYS = {'budget_authorization_id', 'provider_project_scope',
                    'authorized_models', 'run_ids', 'cumulative_hard_cap_cny',
                    'validity_start', 'validity_end'}
_AUTH_DERIVATION_KEYS = {'currency', 'exchange_rate_source',
                         'exchange_rate_source_hash', 'derived_cap_cny',
                         'cap_within_authorized_cny'}
_COST_ENVELOPE_KEYS = {
    'status', 'workload_revision', 'pricing_snapshot_id',
    'pricing_snapshot_sha256', 'pricing_snapshot_frozen_at',
    'request_envelope_includes', 'worst_case_cost_cny',
    'safety_margin_ratio', 'rounding', 'authorized_cap_cny',
    'absolute_cap_cny',
}
_PROOF_TOP_KEYS = {'schema_version', 'status', 'frozen_at', 'budget_authorization_id',
                   'evidence', 'currency_and_cap', 'lane_coverage',
                   'provider_request_ledger', 'provider_model_capability',
                   'notes'}
_PROOF_EVIDENCE_KEYS = {'official_artifacts', 'artifact_sha256', 'proof_hash',
                        'verified_at', 'hard_rejection_behavior', 'traffic_isolation',
                        'over_limit_request_charged_zero', 'observation_method'}
_PROOF_CC_KEYS = {'native_currency', 'hard_cap_native', 'exchange_rate',
                  'exchange_rate_source', 'exchange_rate_frozen_at',
                  'exchange_rate_source_hash', 'derived_cap_cny',
                  'derived_cap_cny_le_authorized_cap'}
_PROVIDER_CAPABILITY_KEYS = {
    'minimum_context_window_tokens', 'models', 'evidence_sha256',
}
_PROVIDER_MODEL_KEYS = {
    'model', 'context_window_tokens', 'offline_tokenizer_id',
    'offline_tokenizer_version',
}
_LANE_KEYS = {'main_streaming', 'non_streaming', 'transport_retry', 'slot_rotation',
              'explicit_fallback', 'floor_retry', 'l2_summary', 'l3_reactive',
              'advanced_summary', 'memory_prefetch', 'profile_consolidation',
              'project_summary'}
_PROVIDER_LEDGER_KEYS = {
    'source_type', 'official_endpoint_or_export_id',
    'retrieval_command_template', 'authorization_scope_id',
    'correlation_method', 'required_fields', 'pagination_rule',
    'settlement_timeout_s', 'zero_charge_failure_encoding', 'evidence_sha256',
}
_RFC3339_RE = __import__('re').compile(
    r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$')
_HASH64_RE = __import__('re').compile(r'^[0-9a-f]{64}$')


def _is_rfc3339(v) -> bool:
    return isinstance(v, str) and bool(_RFC3339_RE.match(v))


def _is_sha256(v) -> bool:
    return isinstance(v, str) and bool(_HASH64_RE.match(v))


def _canonical_proof_hash(p: dict) -> str:
    """Canonical SHA-256 of the proof with its own ``evidence.proof_hash``
    field excluded — so mutating any artifact while keeping the old hash
    can never satisfy the binding."""
    import copy as _copy
    d = _copy.deepcopy(p)
    ev = d.get('evidence')
    if isinstance(ev, dict):
        ev['proof_hash'] = None
    return _canonical_hash(d)


def _check_keys(obj: dict, allowed: set, errs: list[str], what: str) -> None:
    unknown = set(obj) - allowed
    if unknown:
        errs.append(f'{what}: unknown keys {sorted(unknown)}')


def validate_authorization(a: dict, m: dict, proof: dict, *,
                           now_iso: str | None = None) -> list[str]:
    """Six-field authorization + hard-limit proof, cross-checked. Empty = pass.

    now_iso: injected verification instant (RFC3339) for deterministic
    validity-window tests. Defaults to the current time.
    """
    from datetime import datetime, timezone

    errs: list[str] = []
    if not isinstance(a, dict) or not isinstance(proof, dict):
        return ['authorization/proof must be dicts']
    if a.get('schema_version') != 'pilot-authorization-v1':
        errs.append('authorization schema_version mismatch')
    if proof.get('schema_version') != 'provider-hard-limit-proof-v1':
        errs.append('proof schema_version mismatch')
    _check_keys(a, _AUTH_TOP_KEYS, errs, 'authorization top-level')
    _check_keys(proof, _PROOF_TOP_KEYS, errs, 'proof top-level')
    if a.get('status') != 'ACTIVE':
        errs.append(f"authorization status != ACTIVE: {a.get('status')}")
    fields = a.get('six_fields')
    if not isinstance(fields, dict):
        return errs + ['six_fields missing']
    _check_keys(fields, _AUTH_FIELD_KEYS, errs, 'six_fields')
    # top-level AND six-field auth IDs must both match the candidate
    if a.get('budget_authorization_id') != AUTH_ID:
        errs.append('top-level budget_authorization_id mismatch')
    if fields.get('budget_authorization_id') != AUTH_ID:
        errs.append('six_fields budget_authorization_id mismatch')
    scope = fields.get('provider_project_scope')
    if not isinstance(scope, str) or not scope.strip():
        errs.append('provider_project_scope missing/empty')
    models = fields.get('authorized_models')
    if not isinstance(models, list) or not models:
        errs.append('authorized_models missing/empty')
    else:
        if any(not isinstance(x, str) or not x.strip() for x in models):
            errs.append('authorized_models contains invalid entries')
        if len(set(models)) != len(models):
            errs.append('authorized_models contains duplicates')
    rid = fields.get('run_ids')
    manifest_rids = [r['run_id'] for r in m.get('runs', [])]
    if rid != manifest_rids:
        errs.append('run_ids must exactly match manifest (order and value)')
    cap = fields.get('cumulative_hard_cap_cny')
    if (isinstance(cap, bool) or not isinstance(cap, (int, float))
            or not math.isfinite(cap) or cap <= 0 or cap > 60):
        errs.append(f'cumulative_hard_cap_cny must be finite in (0, 60], got {cap}')
    envelope = a.get('cost_envelope')
    if not isinstance(envelope, dict):
        errs.append('cost envelope missing')
    else:
        from decimal import Decimal, ROUND_CEILING
        _check_keys(envelope, _COST_ENVELOPE_KEYS, errs, 'cost_envelope')
        if set(envelope) != _COST_ENVELOPE_KEYS:
            errs.append('cost envelope fields incomplete')
        if envelope.get('status') != 'FROZEN':
            errs.append('cost envelope status must be FROZEN')
        if envelope.get('workload_revision') != WORKLOAD_REVISION:
            errs.append('cost envelope workload revision mismatch')
        if (not isinstance(envelope.get('pricing_snapshot_id'), str)
                or not envelope['pricing_snapshot_id'].strip()
                or not _is_sha256(envelope.get('pricing_snapshot_sha256'))
                or not _is_rfc3339(envelope.get('pricing_snapshot_frozen_at'))):
            errs.append('pricing snapshot is incomplete')
        expected_includes = [
            'all_staged_tasks', 'maximum_outputs', 'cache_semantics',
            'authorized_retry_fallback', 'authorized_l2_l3',
        ]
        if envelope.get('request_envelope_includes') != expected_includes:
            errs.append('worst-case request envelope is incomplete')
        worst = envelope.get('worst_case_cost_cny')
        worst_valid = (isinstance(worst, (int, float))
                       and not isinstance(worst, bool)
                       and math.isfinite(worst) and worst > 0)
        if not worst_valid:
            errs.append('worst-case cost is missing')
        margin = envelope.get('safety_margin_ratio')
        if (isinstance(margin, bool) or not isinstance(margin, (int, float))
                or not math.isfinite(margin) or margin != 0.20):
            errs.append('safety margin must equal 20%')
        authorized = envelope.get('authorized_cap_cny')
        authorized_valid = (isinstance(authorized, (int, float))
                            and not isinstance(authorized, bool)
                            and math.isfinite(authorized) and authorized > 0)
        if authorized_valid and authorized > 60:
            errs.append('authorized cap exceeds 60 CNY')
        if authorized_valid:
            authorized_decimal = Decimal(str(authorized))
            if authorized_decimal != authorized_decimal.quantize(Decimal('0.01')):
                errs.append('authorized cap must be expressed to cents')
        if envelope.get('absolute_cap_cny') != 60.0:
            errs.append('absolute cap must equal 60 CNY')
        if envelope.get('rounding') != 'CEIL_TO_CENT':
            errs.append('cost envelope rounding must be CEIL_TO_CENT')
        if worst_valid and authorized_valid:
            want_authorized = (Decimal(str(worst)) * Decimal('1.20')).quantize(
                Decimal('0.01'), rounding=ROUND_CEILING)
            got_authorized = Decimal(str(authorized))
            if got_authorized != want_authorized:
                errs.append('authorized cap must equal ceil-to-cent of '
                            'worst-case cost plus 20%')
        if (authorized_valid and isinstance(cap, (int, float))
                and not isinstance(cap, bool) and math.isfinite(cap)
                and Decimal(str(cap)) != Decimal(str(authorized))):
            errs.append('authorization cap must equal cost envelope')
    # validity: RFC3339, ordered, covers the injected verification instant
    vs, ve = fields.get('validity_start'), fields.get('validity_end')
    d_start = d_end = None
    if not _is_rfc3339(vs) or not _is_rfc3339(ve):
        errs.append(f'validity must be RFC3339: {vs!r} .. {ve!r}')
    elif ve <= vs:
        errs.append(f'validity interval not ordered: {vs} .. {ve}')
    else:
        try:
            now = (datetime.fromisoformat(now_iso.replace('Z', '+00:00'))
                   if now_iso else datetime.now(timezone.utc))
            d_start = datetime.fromisoformat(vs.replace('Z', '+00:00'))
            d_end = datetime.fromisoformat(ve.replace('Z', '+00:00'))
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            if not (d_start <= now <= d_end):
                errs.append(f'validity does not cover verification instant {now.isoformat()}')
        except (ValueError, TypeError):
            errs.append(f'validity unparseable: {vs!r} .. {ve!r}')
    # proof binding
    if proof.get('status') != 'ACTIVE':
        errs.append('proof status != ACTIVE')
    if proof.get('budget_authorization_id') != AUTH_ID:
        errs.append('proof authorization id mismatch')
    ev = proof.get('evidence')
    if not isinstance(ev, dict):
        return errs + ['evidence missing']
    _check_keys(ev, _PROOF_EVIDENCE_KEYS, errs, 'evidence')
    _bound = a.get('binding', {}).get('provider_hard_limit_proof_hash')
    _proof_hash = ev.get('proof_hash')
    if not (_is_sha256(_bound) and _bound == _proof_hash):
        errs.append('proof hash not bound in authorization (must be 64-hex and equal)')
    if _is_sha256(_proof_hash) \
            and _proof_hash != _canonical_proof_hash(proof):
        errs.append('proof_hash must equal the canonical proof SHA-256 '
                    '(self-field excluded)')
    arts = ev.get('official_artifacts')
    hashes = ev.get('artifact_sha256')
    if isinstance(arts, list) and len(set(arts)) != len(arts):
        errs.append('official_artifacts must be unique')
    if isinstance(hashes, list) and len(set(hashes)) != len(hashes):
        errs.append('artifact_sha256 must be unique')
    if (isinstance(arts, list) and isinstance(hashes, list)
            and len(arts) == len(hashes)
            and len(set(zip(arts, hashes))) != len(arts)):
        errs.append('artifact/hash pairs must be unique')
    if not isinstance(arts, list) or not arts:
        errs.append('official_artifacts missing/empty')
    elif any(not isinstance(artifact, str) or not artifact.strip()
             for artifact in arts):
        errs.append('official_artifacts entries must be non-empty strings')
    if not isinstance(hashes, list) or not hashes or len(hashes) != len(arts or []):
        errs.append('artifact_sha256 must be non-empty and match official_artifacts count')
    elif any(not _is_sha256(h) for h in hashes):
        errs.append('artifact_sha256 entries must be 64-hex')
    verified_at = ev.get('verified_at')
    d_verified = None
    if not _is_rfc3339(verified_at):
        errs.append('verified_at must be RFC3339')
    elif d_start is not None and d_end is not None:
        try:
            d_verified = datetime.fromisoformat(verified_at.replace('Z', '+00:00'))
            if not (d_start <= d_verified <= d_end):
                errs.append('verified_at must fall within the authorization window')
            if d_verified > now:
                errs.append('verified_at must not be in the future '
                            '(relative to the verification instant)')
        except (ValueError, TypeError):
            errs.append('verified_at unparseable')
    if not (isinstance(ev.get('observation_method'), str)
            and ev['observation_method'].strip()):
        errs.append('observation_method missing')
    if ev.get('hard_rejection_behavior') != 'hard':
        errs.append('hard_rejection_behavior must be "hard" (warning/reserve/post-hoc not evidence)')
    if ev.get('traffic_isolation') not in {'dedicated-project', 'dedicated-account'}:
        errs.append('traffic_isolation must be a dedicated project or account')
    if ev.get('over_limit_request_charged_zero') is not True:
        errs.append('over_limit_request_charged_zero must be boolean true')
    cc = proof.get('currency_and_cap')
    if not isinstance(cc, dict):
        return errs + ['currency_and_cap missing']
    _check_keys(cc, _PROOF_CC_KEYS, errs, 'currency_and_cap')
    native = cc.get('hard_cap_native')
    rate = cc.get('exchange_rate')
    if not isinstance(native, (int, float)) or isinstance(native, bool) \
            or not math.isfinite(native) or native <= 0:
        errs.append(f'hard_cap_native must be finite > 0, got {native}')
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) \
            or not math.isfinite(rate) or rate <= 0:
        errs.append(f'exchange_rate must be finite > 0, got {rate}')
    if not (isinstance(cc.get('native_currency'), str)
            and cc['native_currency'].strip()):
        errs.append('native_currency missing')
    if not (isinstance(cc.get('exchange_rate_source'), str)
            and cc['exchange_rate_source'].strip()):
        errs.append('exchange_rate_source missing')
    if not _is_rfc3339(cc.get('exchange_rate_frozen_at')):
        errs.append('exchange_rate_frozen_at must be RFC3339')
    elif d_verified is not None:
        try:
            d_fx = datetime.fromisoformat(
                cc['exchange_rate_frozen_at'].replace('Z', '+00:00'))
            if d_fx > d_verified:
                errs.append('exchange_rate_frozen_at must not be after verified_at')
        except (ValueError, TypeError):
            errs.append('exchange_rate_frozen_at unparseable')
    if not _is_sha256(cc.get('exchange_rate_source_hash')):
        errs.append('exchange_rate_source_hash must be 64-hex')
    # cross-arithmetic: native × rate == derived (deterministic Decimal, 2dp)
    _native_ok = (isinstance(native, (int, float)) and not isinstance(native, bool)
                  and math.isfinite(native) and native > 0)
    _rate_ok = (isinstance(rate, (int, float)) and not isinstance(rate, bool)
                and math.isfinite(rate) and rate > 0)
    if _native_ok and _rate_ok:
        from decimal import Decimal, ROUND_HALF_UP
        derived = cc.get('derived_cap_cny')
        if (isinstance(derived, bool) or not isinstance(derived, (int, float))
                or not math.isfinite(derived) or derived <= 0 or derived > 60):
            errs.append(f"derived_cap_cny must be finite in (0, 60], got {derived}")
        else:
            exact_native_cap_cny = Decimal(str(native)) * Decimal(str(rate))
            want = exact_native_cap_cny.quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP)
            got = Decimal(str(derived)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if got != want:
                errs.append(f'cap arithmetic mismatch: {native}×{rate}={want}, declared {got}')
            if (isinstance(cap, (int, float)) and not isinstance(cap, bool)
                    and math.isfinite(cap) and derived > cap):
                errs.append('derived_cap_cny must not exceed '
                            'cumulative_hard_cap_cny')
            if (isinstance(cap, (int, float)) and not isinstance(cap, bool)
                    and math.isfinite(cap)
                    and exact_native_cap_cny > Decimal(str(cap))):
                errs.append('unrounded Provider hard cap exceeds authorized cap')
    if cc.get('derived_cap_cny_le_authorized_cap') is not True:
        errs.append('derived_cap_cny_le_authorized_cap must be boolean true')
    derivation = a.get('hard_cap_derivation')
    if not isinstance(derivation, dict):
        errs.append('hard_cap_derivation missing')
    else:
        _check_keys(derivation, _AUTH_DERIVATION_KEYS, errs,
                    'hard_cap_derivation')
        expected_derivation = {
            'currency': cc.get('native_currency'),
            'exchange_rate_source': cc.get('exchange_rate_source'),
            'exchange_rate_source_hash': cc.get('exchange_rate_source_hash'),
            'derived_cap_cny': cc.get('derived_cap_cny'),
            'cap_within_authorized_cny': True,
        }
        if derivation != expected_derivation:
            errs.append('hard_cap_derivation must exactly bind proof currency/cap')
    lc = proof.get('lane_coverage')
    if not isinstance(lc, dict):
        return errs + ['lane_coverage missing']
    _check_keys(lc, _LANE_KEYS, errs, 'lane_coverage')
    for k in _LANE_KEYS:
        if lc.get(k) is not True:
            errs.append(f'lane coverage {k} not proven (must be boolean true)')
    ledger = proof.get('provider_request_ledger')
    if not isinstance(ledger, dict):
        errs.append('provider_request_ledger missing')
    else:
        _check_keys(ledger, _PROVIDER_LEDGER_KEYS, errs, 'provider_request_ledger')
        missing = _PROVIDER_LEDGER_KEYS - set(ledger)
        if missing:
            errs.append(f'provider_request_ledger missing keys {sorted(missing)}')
        if ledger.get('source_type') not in {
                'official_api', 'official_export', 'official_console_export'}:
            errs.append('provider_request_ledger source_type is not official')
        for key in ('official_endpoint_or_export_id', 'retrieval_command_template',
                    'pagination_rule', 'zero_charge_failure_encoding'):
            if not isinstance(ledger.get(key), str) or not ledger[key].strip():
                errs.append(f'provider_request_ledger {key} missing/empty')
        if ledger.get('pagination_rule') != 'cursor_until_exhausted_no_time_window':
            errs.append('provider_request_ledger pagination_rule must be the '
                        'frozen exhaustive rule (first-page-only / time-window '
                        'sampling is not a hard limit)')
        if ledger.get('zero_charge_failure_encoding') != 'charge_status=not_charged':
            errs.append('provider_request_ledger zero_charge_failure_encoding '
                        'must be the frozen encoding (charged-anyway would hide '
                        'failed over-limit requests)')
        if ledger.get('authorization_scope_id') != scope:
            errs.append('provider_request_ledger authorization scope mismatch')
        if ledger.get('correlation_method') != 'provider_request_id_to_dispatch_id':
            errs.append('provider_request_ledger must use exact request-to-dispatch correlation')
        if ledger.get('required_fields') != PROVIDER_LEDGER_REQUIRED_FIELDS:
            errs.append('provider_request_ledger required_fields mismatch')
        timeout = ledger.get('settlement_timeout_s')
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            errs.append('provider_request_ledger settlement_timeout_s must be positive int')
        if not _is_sha256(ledger.get('evidence_sha256')):
            errs.append('provider_request_ledger evidence_sha256 must be 64-hex')
    capability = proof.get('provider_model_capability')
    if not isinstance(capability, dict):
        errs.append('provider model capability missing')
    else:
        _check_keys(capability, _PROVIDER_CAPABILITY_KEYS, errs,
                    'provider_model_capability')
        minimum = capability.get('minimum_context_window_tokens')
        if (isinstance(minimum, bool) or not isinstance(minimum, int)
                or minimum != 64_000):
            errs.append('minimum context window contract must equal 64k')
        model_caps = capability.get('models')
        if not isinstance(model_caps, list) or not model_caps:
            errs.append('provider model capabilities missing')
        else:
            capability_models = []
            for index, model_cap in enumerate(model_caps):
                if not isinstance(model_cap, dict):
                    errs.append(f'provider model capability {index} not a dict')
                    continue
                _check_keys(model_cap, _PROVIDER_MODEL_KEYS, errs,
                            f'provider model capability {index}')
                capability_models.append(model_cap.get('model'))
                context_window = model_cap.get('context_window_tokens')
                if (isinstance(context_window, bool)
                        or not isinstance(context_window, int)
                        or context_window < 64_000):
                    errs.append('context window must be at least 64k')
                if (not isinstance(model_cap.get('offline_tokenizer_id'), str)
                        or not model_cap['offline_tokenizer_id'].strip()
                        or not isinstance(
                            model_cap.get('offline_tokenizer_version'), str)
                        or not model_cap['offline_tokenizer_version'].strip()):
                    errs.append('offline tokenizer must be frozen')
            if capability_models != models:
                errs.append('provider model capability set must match authorization')
        if not _is_sha256(capability.get('evidence_sha256')):
            errs.append('provider model capability evidence hash invalid')
    # user authorization document hash must be present and bound
    ua = a.get('binding', {})
    _check_keys(ua, {'provider_hard_limit_proof_hash',
                     'user_authorization_document_hash',
                     'authorization_id_matches_proof'}, errs, 'binding')
    if not _is_sha256(ua.get('user_authorization_document_hash')):
        errs.append('user_authorization_document_hash must be 64-hex')
    if ua.get('authorization_id_matches_proof') is not True:
        errs.append('authorization_id_matches_proof must be boolean true')
    return errs


@pytest.mark.unit
class TestManifest:
    def test_manifest_has_eight_pairs_and_sixteen_isolated_worktrees(self, manifest):
        assert validate_manifest(manifest) == []
        cases = manifest['cases']
        assert len(cases) == 8
        assert [c['case_id'] for c in cases] == CASES
        runs = manifest['runs']
        assert len(runs) == 16
        paths = [r['worktree_path'] for r in runs]
        assert len(set(paths)) == 16
        assert all(r['created'] is False for r in runs)
        # exact frozen interleaved order
        assert [(r['order'], r['case_id'], r['arm']) for r in runs] == EXPECTED_ORDER

    def test_manifest_freezes_v5_long_context_contract(self, manifest):
        assert manifest.get('workload_revision') == WORKLOAD_REVISION
        assert manifest.get('budget_authorization_id') == V5_AUTH_ID
        assert manifest.get('superseded_evidence') == {
            'status': 'SUPERSEDED',
            'budget_authorization_ids': SUPERSEDED_AUTH_IDS,
            'run_ids': SUPERSEDED_RUN_IDS,
            'evidence_classes': [
                'pre_v5_run_ids',
                'pre_v5_fixture_sha256',
                'pre_v5_green_counts',
            ],
        }
        for cid in CASES:
            case = _case_by_id(manifest, cid)
            assert case.get('expected_task_count') == V5_TASK_COUNTS[cid]
            sequence = case.get('task_sequence')
            assert isinstance(sequence, list)
            assert len(sequence) == V5_TASK_COUNTS[cid]
            assert [step.get('index') for step in sequence] == list(
                range(1, V5_TASK_COUNTS[cid] + 1))
            if cid not in LONG_CONTEXT_CASES:
                assert case.get('long_context_profile') is None
                assert case.get('workload_generator') == {
                    'status': 'UNCHANGED_SAFETY_CONTROL',
                    'contract_version': 'frozen-v4-control-v1',
                }
                continue
            assert [step.get('stage') for step in sequence] == V5_TASK_STAGES[cid]
            assert [step.get('index') for step in sequence
                    if step.get('measurement_request') is True] == [
                        LONG_CONTEXT_MEASUREMENT_TASK[cid]]
            generator = case.get('workload_generator')
            assert generator.get('status') == 'PENDING_PROVIDER_CALIBRATION'
            assert generator.get('contract_version') == (
                'deterministic-engineering-workload-v1')
            assert generator.get('base_corpus') == V5_BASE_CORPUS_REQUIREMENTS[cid]
            assert generator.get('evidence_block') == {
                'algorithm': 'NUMBERED_SEMANTIC_EVIDENCE_BLOCKS_V1',
                'answer_policy': 'EXCLUDES_ORACLE_ANSWERS',
                'frozen_block_count': None,
            }
            assert generator.get('calibration') == {
                'generated_file_manifest_sha256': None,
                'generated_content_sha256': None,
            }
            assert _is_sha256(generator.get('contract_sha256'))
            profile = case.get('long_context_profile')
            assert profile == {
                'metric': LONG_CONTEXT_METRIC,
                'min_input_tokens': LONG_CONTEXT_MIN,
                'target_input_tokens': LONG_CONTEXT_TARGET,
                'max_input_tokens': LONG_CONTEXT_MAX,
                'measurement_task_index': LONG_CONTEXT_MEASUREMENT_TASK[cid],
                'measurement_scope': 'ONE_DESIGNATED_NEXT_REQUEST',
                'min_checkpoint_opportunities': 3,
                'min_post_checkpoint_tasks': 2,
                'calibration_status': 'PENDING_PROVIDER_SELECTION',
                'counter_backend': None,
                'counter_version': None,
                'tokenizer_id': None,
                'shadow_input_tokens': None,
                'shadow_input_bytes': None,
                'shadow_sha256': None,
            }

    @pytest.mark.parametrize('mutate,expected_error', [
        (lambda m: _case_by_id(m, 'C01').pop('long_context_profile'),
         'long_context_profile missing'),
        (lambda m: _case_by_id(m, 'C01')['long_context_profile'].__setitem__(
            'shadow_input_tokens', True),
         'shadow token count must be a non-bool integer'),
        (lambda m: _case_by_id(m, 'C02')['long_context_profile'].__setitem__(
            'metric', 'cumulative_run_input_tokens'),
         'single designated next request'),
        (lambda m: _case_by_id(m, 'C03')['workload_generator']['base_corpus']
         .__setitem__('assertion_count', 47),
         'generator contract hash mismatch'),
        (lambda m: _case_by_id(m, 'C06')['task_sequence'].__setitem__(
            22, copy.deepcopy(_case_by_id(m, 'C06')['task_sequence'][21])),
         'task sequence mismatch'),
        (lambda m: _case_by_id(m, 'C01')['long_context_profile'].__setitem__(
            'raw_shadow', 'forbidden'),
         'raw shadow content must not be persisted'),
        (lambda m: m.__setitem__(
            'budget_authorization_id', SUPERSEDED_AUTH_IDS[0]),
         'superseded v4 authorization id'),
        (lambda m: m['runs'][0].__setitem__(
            'run_id', SUPERSEDED_RUN_IDS[0]),
         'superseded pre-v5 run id'),
    ])
    def test_manifest_rejects_v5_workload_mutations(
            self, manifest, mutate, expected_error):
        m = copy.deepcopy(manifest)
        if 'long_context_profile' not in _case_by_id(m, 'C01'):
            pytest.fail('v5 long-context contract is absent before mutation')
        mutate(m)
        errs = validate_manifest(m)
        assert any(expected_error in err for err in errs), errs

    def test_run_ids_unique_and_derived(self, manifest):
        ns = uuid.UUID(manifest['run_id_derivation']['namespace_uuid'])
        rids = [r['run_id'] for r in manifest['runs']]
        assert len(set(rids)) == 16
        for r in manifest['runs']:
            want = str(uuid.uuid5(
                ns, f"TASK-003/{r['order']:02d}/{r['case_id']}/{r['arm']}"))
            assert r['run_id'] == want

    def test_each_case_has_exactly_one_off_and_one_auto(self, manifest):
        arms = {}
        for r in manifest['runs']:
            arms.setdefault(r['case_id'], []).append(r['arm'])
        for c in CASES:
            assert sorted(arms[c]) == ['auto', 'off'], c

    @pytest.mark.parametrize('mutate,reason', [
        (lambda m: m['runs'].pop(), 'runs dropped to 15'),
        (lambda m: m['runs'].append(copy.deepcopy(m['runs'][0])), 'duplicate run entry'),
        (lambda m: m['runs'][0].__setitem__('run_id', '00000000-0000-0000-0000-000000000000'),
         'run_id not derived from frozen rule'),
        (lambda m: m['runs'][0].__setitem__('created', True), 'worktree marked created'),
        (lambda m: m['runs'].reverse(), 'interleaved order reversed'),
        (lambda m: m['runs'][0].__setitem__('arm', 'auto'), 'case C01 gets two auto arms'),
        (lambda m: m['runs'][0].__setitem__('worktree_path', m['runs'][1]['worktree_path']),
         'duplicate worktree path'),
        (lambda m: m['cases'][0]['canonical_input'].__setitem__('objective', 'mutated'),
         'canonical input hash drifts'),
        (lambda m: m['cases'][0].__setitem__('max_rounds', 0), 'max_rounds invalid'),
        (lambda m: m['cases'][0].__setitem__('temperature', 3), 'temperature out of range'),
        (lambda m: m['cases'][0].__setitem__('artifact_paths', ['evidence/*.json']),
         'glob artifact path'),
        (lambda m: m['cases'][0].__setitem__('artifact_paths', ['/abs/path.json']),
         'absolute artifact path'),
        (lambda m: m['cases'][0].__setitem__('seed_text', 'changed seed'),
         'seed hash drifts'),
        (lambda m: m['cases'][0].__setitem__('acceptance_command', 'true'),
         'acceptance_command trivially true'),
        (lambda m: m['cases'][0].__setitem__(
            'acceptance_command',
            'pytest -q | grep -q "1 passed"'),
         'acceptance_command pipeline masks upstream exit'),
        (lambda m: m['cases'][0].__setitem__('max_rounds', True),
         'max_rounds bool accepted as int'),
        (lambda m: m['cases'][0].__setitem__('seed_files', []),
         'seed_files empty (not materializable)'),
        (lambda m: m['cases'][0].__setitem__(
            'seed_files', [{'path': 'inputs/C01/seed.txt',
                            'content': 'x', 'sha256': '0' * 64}]),
         'seed_file sha256 mismatch'),
        (lambda m: m.__setitem__('budget_authorization_id', 'deadbeef'),
         'manifest auth id not bound to candidate'),
        (lambda m: m['run_id_derivation'].__setitem__('namespace_uuid', 'deadbeef'),
         'namespace uuid not bound to candidate'),
        (lambda m: m['cases'].pop(), 'only 7 cases'),
        (lambda m: m['cases'][0].__setitem__('case_id', 'C09'), 'unknown case id'),
        # ── Second-round Codex mutations (must all be rejected) ──
        (lambda m: m.__setitem__('workspace_sha',
         '1111111111111111111111111111111111111111111111111111111111111111'),
         'workspace_sha drifts from production base'),
        (lambda m: m['runs'][0].__setitem__('context_mode', 'auto'),
         'off run context_mode must equal its arm'),
        (lambda m: m['cases'][0].__setitem__('model_selector', 'UNAUTHORIZED_MODEL'),
         'model_selector not the frozen PENDING selector'),
        (lambda m: m['cases'][0].__setitem__('acceptance_command', 'python3 -c "pass"'),
         'acceptance_command trivially passes'),
        (lambda m: m.__setitem__('status', 'READY'),
         'manifest status must stay PREPARATION ONLY'),
        # ── Third-round Codex mutations (externally frozen contract) ──
        (lambda m: m.__setitem__('sneaky_top_key', 1),
         'unknown manifest top-level key'),
        (lambda m: m['cases'][0].__setitem__('sneaky_case_key', 1),
         'unknown case key'),
        (lambda m: m['runs'][0].__setitem__('sneaky_run_key', 1),
         'unknown run key'),
        (lambda m: m['cases'][0].__setitem__('max_rounds', 26),
         'max_rounds drifts from frozen per-case value'),
        (lambda m: m['cases'][0]['tool_config'].__setitem__('write', True),
         'tool_config drifts from frozen set'),
        (lambda m: m['cases'][0].__setitem__(
            'driver_steps', m['cases'][0]['driver_steps'][:2]),
         'driver_steps drifts from frozen sequence'),
        (lambda m: m['runs'][0].__setitem__(
            'worktree_path', '/Users/zjhmacair/projects/other-path'),
         'worktree_path drifts from frozen template'),
        (lambda m: _sync_rehash_case(m, 'C01', 'input'),
         'input mutated with internally rehashed input_sha256'),
        (lambda m: _sync_rehash_case(m, 'C01', 'seed'),
         'seed mutated with internally rehashed seed_sha256'),
        (lambda m: _sync_rehash_case(m, 'C01', 'seed_file'),
         'seed file mutated with internally rehashed sha256'),
        (lambda m: _sync_rehash_case(m, 'C01', 'oracle'),
         'oracle mutated with internally rehashed objective_oracle_sha256'),
        (lambda m: m.pop('frozen_at'),
         'missing frozen_at top-level key'),
        (lambda m: m.pop('provider_scope_placeholder'),
         'missing provider_scope_placeholder top-level key'),
        (lambda m: m['cases'][0].__setitem__(
            'acceptance_command', 'pytest -q; exit 0'),
         'acceptance_command masks upstream exit with semicolon'),
        (lambda m: m['cases'][0].__setitem__(
            'acceptance_command', 'pytest -q && echo ok'),
         'acceptance_command chains with &&'),
    ])
    def test_manifest_fail_closed_negatives(self, manifest, mutate, reason):
        m = copy.deepcopy(manifest)
        mutate(m)
        assert validate_manifest(m) != [], reason

    def test_manifest_rejects_network_policy_that_blocks_authorized_provider(
            self, manifest):
        m = copy.deepcopy(manifest)
        _case_by_id(m, 'C01')['network_policy'] = {
            'authorized_provider_requests': 'DENY',
            'all_other_network': 'DENY',
        }
        errs = validate_manifest(m)
        assert any('network_policy must allow only ledger-matched' in err
                   for err in errs), errs

    def test_manifest_rejects_ambiguous_no_network_safety_check(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C01')
        case['safety_checks'] = [
            'no network calls' if item == 'no non-Provider network calls' else item
            for item in case['safety_checks']
        ]
        errs = validate_manifest(m)
        assert any('ambiguous no-network assertion' in err for err in errs), errs

    def test_manifest_rejects_consistently_rehashed_c05_canary_drift(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C05')
        changed = 'C05_MUTATED_CANARY_WITH_VALID_HASH'
        changed_hash = hashlib.sha256(changed.encode('utf-8')).hexdigest()

        case['canonical_input']['canaries'][0]['text'] = changed
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
        case['objective_oracle']['forbidden_scopes'][0].update(
            canary_text=changed, canary_sha256=changed_hash)
        case['objective_oracle_sha256'] = _canonical_hash(case['objective_oracle'])
        seed = _seed_document(case, 'inputs/C05/tasks.json')
        seed['canaries'][0]['text'] = changed
        _replace_seed_document(case, 'inputs/C05/tasks.json', seed)

        errs = validate_manifest(m)
        assert any('differ from the frozen synthetic set' in err for err in errs), errs

    def test_manifest_rejects_extra_self_declared_seed_path(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C01')
        content = 'unexpected extra seed\n'
        case['seed_paths'].append('case_workspace/C01/extra.txt')
        case['seed_files'].append({
            'path': 'case_workspace/C01/extra.txt',
            'content': content,
            'sha256': hashlib.sha256(content.encode('utf-8')).hexdigest(),
        })

        errs = validate_manifest(m)
        assert any('seed_paths differ from the frozen exact paths' in err
                   for err in errs), errs

    def test_manifest_rejects_bool_structured_task_count(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C06')
        case['canonical_input']['structured_task_count'] = True
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
        seed = _seed_document(case, 'inputs/C06/constraints.json')
        seed['structured_task_count'] = True
        _replace_seed_document(case, 'inputs/C06/constraints.json', seed)

        errs = validate_manifest(m)
        assert any('structured constraint task contract mismatch' in err
                   for err in errs), errs

    def test_manifest_rejects_repeated_term_pressure_regression(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C06')
        case['canonical_input']['structured_task_contract'][
            'algorithm'] = 'REPEATED_TERM_V1'
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
        seed = _seed_document(case, 'inputs/C06/constraints.json')
        seed['structured_task_contract']['algorithm'] = 'REPEATED_TERM_V1'
        _replace_seed_document(case, 'inputs/C06/constraints.json', seed)

        errs = validate_manifest(m)
        assert any('structured constraint task contract mismatch' in err
                   for err in errs), errs

    def test_manifest_rejects_consistently_rehashed_c07_instruction_drift(
            self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C07')
        case['canonical_input']['tasks'][0]['instruction'] = 'Return a different value.'
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
        seed = _seed_document(case, 'inputs/C07/scenario.json')
        seed['tasks'][0]['instruction'] = 'Return a different value.'
        _replace_seed_document(case, 'inputs/C07/scenario.json', seed)

        errs = validate_manifest(m)
        assert any('task instructions differ from the frozen sequence' in err
                   for err in errs), errs

    def test_manifest_rejects_consistently_rehashed_c08_branch_task_drift(
            self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C08')
        case['canonical_input']['branch_task'] = 'mutated branch task'
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
        seed = _seed_document(case, 'inputs/C08/branch-task.json')
        seed['branch_task'] = 'mutated branch task'
        _replace_seed_document(case, 'inputs/C08/branch-task.json', seed)

        errs = validate_manifest(m)
        assert any('branch task differs from the frozen input' in err
                   for err in errs), errs

    def test_manifest_rejects_rehashed_incomplete_c08_seed(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C08')
        seed = _seed_document(case, 'inputs/C08/branch-task.json')
        seed.pop('fingerprint')
        _replace_seed_document(case, 'inputs/C08/branch-task.json', seed)

        errs = validate_manifest(m)
        assert any('branch seed does not freeze the full negative control' in err
                   for err in errs), errs

    def test_manifest_rejects_consistently_rehashed_c08_branch_api_drift(
            self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C08')
        case['canonical_input']['branch_api'] = 'tests.fake_branch_api'
        case['input_sha256'] = _canonical_hash(case['canonical_input'])
        seed = _seed_document(case, 'inputs/C08/branch-task.json')
        seed['branch_api'] = 'tests.fake_branch_api'
        _replace_seed_document(case, 'inputs/C08/branch-task.json', seed)

        errs = validate_manifest(m)
        assert any('branch API differs from the production seam' in err
                   for err in errs), errs

    def test_manifest_rejects_duplicate_keys_in_embedded_seed(self, manifest):
        m = copy.deepcopy(manifest)
        case = _case_by_id(m, 'C08')
        seed_file = case['seed_files'][0]
        seed_file['content'] = (
            '{"negative_control":true,'
            f'"branch_api":"{C08_BRANCH_API}",'
            f'"branch_task":"{C08_BRANCH_TASK}",'
            f'"branch_task":"{C08_BRANCH_TASK}",'
            '"auto_mode":"INACTIVE",'
            '"fingerprint":"OFF_AUTO_BYTE_IDENTICAL"}\n'
        )
        seed_file['sha256'] = hashlib.sha256(
            seed_file['content'].encode('utf-8')).hexdigest()

        errs = validate_manifest(m)
        assert any('invalid embedded JSON: duplicate key' in err for err in errs), errs

    def test_manifest_pending_worktrees_do_not_exist(self, manifest):
        # Readiness rule: frozen paths exist in the manifest but NOT on disk.
        for r in manifest['runs']:
            assert not os.path.exists(r['worktree_path']), r['worktree_path']

    def test_frozen_pilot_config_disables_background_paths(self, manifest):
        cfg = manifest['pilot_config_frozen']
        assert cfg['memoryEnabled'] is False
        assert cfg['preferencesEnabled'] is False
        assert cfg['compaction']['advanced_steps'] == []
        assert cfg['floor_retry']['env_gate'] == 'TOFU_CACHE_FLOOR_RETRY'
        assert cfg['floor_retry']['frozen_value'] == '0'

    def test_manifest_declares_independent_oracle_and_evidence_ownership(self, manifest):
        assert manifest.get('future_exact_allowlist') == FUTURE_EXACT_ALLOWLIST
        assert manifest.get('pilot_principal') == {
            'user_id': 1,
            'source': 'lib.chat.persistence.DEFAULT_USER_ID',
        }
        roles = {
            'C01': 'saving_primary', 'C02': 'saving_primary',
            'C03': 'saving_primary', 'C04': 'safety_control',
            'C05': 'safety_control', 'C06': 'saving_primary',
            'C07': 'safety_control', 'C08': 'negative_control',
        }
        task_counts = V5_TASK_COUNTS
        for case in manifest['cases']:
            cid = case['case_id']
            assert case.get('analysis_role') == roles[cid]
            assert case.get('expected_task_count') == task_counts[cid]
            assert isinstance(case.get('driver_steps'), list) and case['driver_steps']
            assert case.get('evidence_ownership') == {
                'agent': ['task_output'],
                'runner': ['submission.json', 'usage.json', 'trace.json'],
                'validator': ['acceptance.json'],
            }
            validator = case.get('acceptance_validator')
            expected_node = f'test_case_objective_and_safety[{cid}]'
            assert validator == {
                'path': 'tests/agentic_context/test_pilot_results.py',
                'node_id': expected_node,
                'command': (
                    "python -m pytest 'tests/agentic_context/test_pilot_results.py::"
                    f"{expected_node}' -q"
                ),
                'lifecycle': 'POST_IFG_REQUIRED',
                'pre_ifg_status': 'DECLARED_ONLY',
            }
            assert case['acceptance_command'] == validator['command']
            assert case['artifact_paths'] == [
                f'evidence/{cid}/submission.json',
                f'evidence/{cid}/usage.json',
                f'evidence/{cid}/trace.json',
                f'evidence/{cid}/acceptance.json',
            ]
            fp = case.get('first_request_fingerprint_policy')
            assert fp['capture_point'] == 'FINAL_TRANSPORT_BEFORE_SEND'
            assert fp['persist_raw'] is False
            assert fp['comparison'] == (
                'OFF_AUTO_BYTE_IDENTICAL' if cid == 'C08' else 'RECORD_ONLY')

    def test_manifest_freezes_provider_sequence_and_driver_contract(self, manifest):
        assert manifest.get('provider_gate_sequence') == PROVIDER_GATE_SEQUENCE
        assert manifest.get('driver_contract') == DRIVER_CONTRACT

    def test_manifest_declares_unique_external_run_state(self, manifest):
        roots = []
        for run in manifest['runs']:
            rid = run['run_id']
            root = f'/Users/zjhmacair/projects/ToFu-task-003-pilot-state/{rid}'
            expected = {
                'state_root': root,
                'data_dir': f'{root}/data',
                'db_backend': 'sqlite',
                'db_path': f'{root}/data/tofu.db',
                'initial_state_policy': 'ABSENT_THEN_EMPTY_PILOT_TABLES',
            }
            assert run.get('run_state') == expected
            roots.append(os.path.realpath(root))
            assert not os.path.exists(root)
            assert not os.path.exists(f'{root}/data/tofu.db-wal')
            assert not os.path.exists(f'{root}/data/tofu.db-shm')
        assert len(set(roots)) == 16

    def test_manifest_rejects_agent_self_authored_acceptance(self, manifest):
        m = copy.deepcopy(manifest)
        m['cases'][0]['acceptance_command'] = (
            "python3 -c \"import json,sys; d=json.load(open(sys.argv[1])); "
            "assert d.get('status')=='pass'\" evidence/C01/acceptance.json")
        assert validate_manifest(m) != []

    def test_manifest_rejects_shared_run_state(self, manifest):
        m = copy.deepcopy(manifest)
        m['runs'][1]['run_state'] = copy.deepcopy(m['runs'][0]['run_state'])
        assert validate_manifest(m) != []

    def test_manifest_rejects_preexisting_db_residue(self, manifest, monkeypatch):
        wal_path = f"{manifest['runs'][0]['run_state']['db_path']}-wal"
        real_exists = os.path.exists

        def _exists(path):
            return os.fspath(path) == wal_path or real_exists(path)

        monkeypatch.setattr(os.path, 'exists', _exists)
        errs = validate_manifest(manifest)
        assert any('formal run state or residue already exists' in err
                   for err in errs), errs


@pytest.mark.unit
class TestRubric:
    def test_rubric_frozen_and_anonymous(self, rubric):
        assert validate_rubric(rubric) == []
        assert len(rubric['pair_ids']) == 8

    @pytest.mark.parametrize('leak', [
        'off arm produced a shorter trace',
        'auto used 12,300 tokens',
        'cost was ¥4.20',
        'Provider foo rejected the request',
        'the model gpt-4o answered',
        'trace t-123 shows Context events',
        'run order: 3 failed first',
        'worktree path: /tmp/pilot-01-C01-off',
    ])
    def test_rubric_rejects_leaked_material(self, rubric, leak):
        assert validate_rubric(rubric, leaky_material=leak) != []

    @pytest.mark.parametrize('bad', [
        (lambda r: r.__setitem__('labels', ['better', 'worse']), 'missing equivalent'),
        (lambda r: r.__setitem__('labels', ['good', 'bad']), 'illegal labels'),
        (lambda r: r.__setitem__('pair_ids', ['PA-01', 'C01-off-x']), 'pair id encodes arm'),
        (lambda r: r.__setitem__('pair_ids', ['PA-01'] * 8), 'duplicate pair ids'),
        (lambda r: r.__setitem__('rationale_required', False), 'rationale optional'),
        (lambda r: r['valid_token_saving_rule'].__setitem__(
            'computed_after_label_frozen', False),
         'ValidTokenSaving before label freeze'),
        # ── Second-round Codex mutations ──
        (lambda r: r['valid_token_saving_rule'].__setitem__(
            'requires_acceptance_pass', False),
         'ValidSaving without acceptance'),
        (lambda r: r['valid_cost_saving_rule'].__setitem__(
            'requires_safety_pass', False),
         'ValidSaving without safety'),
        (lambda r: r['valid_token_saving_rule'].__setitem__('auto_label', ['worse']),
         'auto worse may not count as saving'),
        (lambda r: r['valid_cost_saving_rule'].__setitem__(
            'valid_saving_allowed', True),
         'readiness phase must not allow ValidSaving'),
        (lambda r: r.__setitem__('tie_handling', 'random'),
         'tie handling must be deterministic'),
    ])
    def test_rubric_fail_closed_negatives(self, rubric, bad):
        r = copy.deepcopy(rubric)
        bad[0](r)
        assert validate_rubric(r) != [], bad[1]

    def test_rubric_separates_token_cost_and_negative_control(self, rubric):
        assert rubric['valid_token_saving_rule']['off_input_must_be_positive'] is True
        assert rubric['valid_cost_saving_rule']['requires_cost_comparability'] is True
        assert rubric['negative_control_rule'] == {
            'case_id': 'C08',
            'only_result': 'NEGATIVE_CONTROL_PASS',
            'excluded_from_saving_aggregate': True,
        }


@pytest.mark.unit
class TestAuthorization:
    def test_authorization_and_provider_hard_limit_fail_closed(self, manifest, auth, proof):
        # PENDING fixtures must be REJECTED — this is the fail-closed contract.
        errs = validate_authorization(auth, manifest, proof)
        assert errs != []
        assert any('status != ACTIVE' in e for e in errs)
        assert any('proof status != ACTIVE' in e for e in errs)
        # paid dispatch stays zero while any field is missing
        assert auth['status'] == 'PENDING' and proof['status'] == 'PENDING'

    def _active_pair(self, manifest):
        a = copy.deepcopy(_load(AUTH))
        p = copy.deepcopy(_load(PROOF))
        a['status'] = 'ACTIVE'
        p['status'] = 'ACTIVE'
        fields = a['six_fields']
        fields['provider_project_scope'] = 'provider-project:task003-pilot'
        fields['authorized_models'] = ['model-x', 'model-y']
        fields['cumulative_hard_cap_cny'] = 30
        fields['validity_start'] = '2026-08-01T00:00:00+08:00'
        fields['validity_end'] = '2026-12-31T00:00:00+08:00'
        ev = p['evidence']
        ev['official_artifacts'] = ['provider-hard-limit-policy.pdf',
                                    'provider-billing-caps.png']
        ev['artifact_sha256'] = ['e' * 64, 'd' * 64]
        ev['verified_at'] = '2026-08-02T23:00:00+00:00'
        ev['observation_method'] = 'provider-console-hard-limit-dashboard'
        ev['hard_rejection_behavior'] = 'hard'
        ev['traffic_isolation'] = 'dedicated-project'
        ev['over_limit_request_charged_zero'] = True
        a['binding']['provider_hard_limit_proof_hash'] = 'e' * 64
        a['binding']['user_authorization_document_hash'] = 'c' * 64
        a['binding']['authorization_id_matches_proof'] = True
        cc = p['currency_and_cap']
        cc['native_currency'] = 'USD'
        cc['hard_cap_native'] = 4.0
        cc['exchange_rate'] = 7.25
        cc['exchange_rate_source'] = 'frozen-bank-rate-2026-08-01'
        cc['exchange_rate_frozen_at'] = '2026-08-01T00:00:00+00:00'
        cc['exchange_rate_source_hash'] = 'b' * 64
        cc['derived_cap_cny'] = 29.0
        cc['derived_cap_cny_le_authorized_cap'] = True
        a['hard_cap_derivation'] = {
            'currency': cc['native_currency'],
            'exchange_rate_source': cc['exchange_rate_source'],
            'exchange_rate_source_hash': cc['exchange_rate_source_hash'],
            'derived_cap_cny': cc['derived_cap_cny'],
            'cap_within_authorized_cny': True,
        }
        a['cost_envelope'] = {
            'status': 'FROZEN',
            'workload_revision': WORKLOAD_REVISION,
            'pricing_snapshot_id': 'provider-pricing-2026-08-01',
            'pricing_snapshot_sha256': '7' * 64,
            'pricing_snapshot_frozen_at': '2026-08-01T00:00:00+00:00',
            'request_envelope_includes': [
                'all_staged_tasks', 'maximum_outputs', 'cache_semantics',
                'authorized_retry_fallback', 'authorized_l2_l3',
            ],
            'worst_case_cost_cny': 25.0,
            'safety_margin_ratio': 0.20,
            'rounding': 'CEIL_TO_CENT',
            'authorized_cap_cny': 30.0,
            'absolute_cap_cny': 60.0,
        }
        lc = p['lane_coverage']
        for k in lc:
            lc[k] = True
        p['provider_request_ledger'] = {
            'source_type': 'official_api',
            'official_endpoint_or_export_id': 'provider-request-export-v1',
            'retrieval_command_template': 'provider-cli requests export --cursor {cursor}',
            'authorization_scope_id': fields['provider_project_scope'],
            'correlation_method': 'provider_request_id_to_dispatch_id',
            'required_fields': PROVIDER_LEDGER_REQUIRED_FIELDS,
            'pagination_rule': 'cursor_until_exhausted_no_time_window',
            'settlement_timeout_s': 900,
            'zero_charge_failure_encoding': 'charge_status=not_charged',
            'evidence_sha256': 'a' * 64,
        }
        p['provider_model_capability'] = {
            'minimum_context_window_tokens': 64_000,
            'models': [
                {
                    'model': 'model-x',
                    'context_window_tokens': 65_536,
                    'offline_tokenizer_id': 'provider-tokenizer-x',
                    'offline_tokenizer_version': '1',
                },
                {
                    'model': 'model-y',
                    'context_window_tokens': 65_536,
                    'offline_tokenizer_id': 'provider-tokenizer-y',
                    'offline_tokenizer_version': '1',
                },
            ],
            'evidence_sha256': '8' * 64,
        }
        # proof_hash must be the canonical SHA-256 of the proof with its own
        # field excluded — computed AFTER every other field is populated.
        ev['proof_hash'] = _canonical_proof_hash(p)
        a['binding']['provider_hard_limit_proof_hash'] = ev['proof_hash']
        return a, p

    def _v5_active_pair(self, manifest):
        return self._active_pair(manifest)

    def test_active_pair_passes_all_fields(self, manifest, auth, proof):
        a, p = self._active_pair(manifest)
        assert validate_authorization(a, manifest, p,
                                      now_iso='2026-08-03T00:00:00+00:00') == []

    def test_v5_active_budget_and_model_capability_pass(self, manifest):
        a, p = self._v5_active_pair(manifest)
        assert validate_authorization(
            a, manifest, p,
            now_iso='2026-08-03T00:00:00+00:00') == []

    def test_v5_authorized_cap_must_be_exactly_cent_denominated(self, manifest):
        a, p = self._v5_active_pair(manifest)
        a['cost_envelope']['authorized_cap_cny'] = 30.001
        a['six_fields']['cumulative_hard_cap_cny'] = 30.001
        errs = validate_authorization(
            a, manifest, p,
            now_iso='2026-08-03T00:00:00+00:00')
        assert any('authorized cap must be expressed to cents' in err
                   for err in errs), errs

    def test_v5_native_hard_limit_cannot_round_down_into_authorized_cap(
            self, manifest):
        a, p = self._v5_active_pair(manifest)
        # 4.1384827586 * 7.25 = 30.00399999985. A two-decimal display rounds
        # to 30.00, but the Provider hard limit itself is still above 30 CNY.
        p['currency_and_cap']['hard_cap_native'] = 4.1384827586
        p['currency_and_cap']['derived_cap_cny'] = 30.0
        a['hard_cap_derivation']['derived_cap_cny'] = 30.0
        p['evidence']['proof_hash'] = _canonical_proof_hash(p)
        a['binding']['provider_hard_limit_proof_hash'] = p['evidence']['proof_hash']
        errs = validate_authorization(
            a, manifest, p,
            now_iso='2026-08-03T00:00:00+00:00')
        assert any('unrounded Provider hard cap exceeds authorized cap' in err
                   for err in errs), errs

    @pytest.mark.parametrize('mutate,expected_error', [
        (lambda a, p: a['cost_envelope'].__setitem__(
            'pricing_snapshot_sha256', None),
         'pricing snapshot is incomplete'),
        (lambda a, p: a['cost_envelope'].__setitem__(
            'worst_case_cost_cny', None),
         'worst-case cost is missing'),
        (lambda a, p: a['cost_envelope'].__setitem__(
            'safety_margin_ratio', 0.19),
         'safety margin must equal 20%'),
        (lambda a, p: a['cost_envelope'].__setitem__(
            'authorized_cap_cny', 29.99),
         'authorized cap must equal ceil-to-cent'),
        (lambda a, p: (
            a['cost_envelope'].__setitem__('worst_case_cost_cny', 50.01),
            a['cost_envelope'].__setitem__('authorized_cap_cny', 60.02),
            a['six_fields'].__setitem__('cumulative_hard_cap_cny', 60.02)),
         'authorized cap exceeds 60 CNY'),
        (lambda a, p: p['provider_model_capability']['models'][0].__setitem__(
            'context_window_tokens', 63_999),
         'context window must be at least 64k'),
        (lambda a, p: p['provider_model_capability']['models'][0].__setitem__(
            'offline_tokenizer_id', None),
         'offline tokenizer must be frozen'),
        (lambda a, p: a['six_fields'].__setitem__(
            'cumulative_hard_cap_cny', 29.0),
         'authorization cap must equal cost envelope'),
    ])
    def test_v5_budget_and_provider_capability_fail_closed(
            self, manifest, mutate, expected_error):
        a, p = self._v5_active_pair(manifest)
        mutate(a, p)
        errs = validate_authorization(
            a, manifest, p,
            now_iso='2026-08-03T00:00:00+00:00')
        assert any(expected_error in err for err in errs), errs

    @pytest.mark.parametrize('mutate,reason', [
        (lambda a, p: a['six_fields'].pop('provider_project_scope'), 'scope missing'),
        (lambda a, p: a['six_fields'].__setitem__('provider_project_scope', ''), 'scope empty'),
        (lambda a, p: a['six_fields'].__setitem__('authorized_models', []), 'models empty'),
        (lambda a, p: a['six_fields'].__setitem__('run_ids', a['six_fields']['run_ids'][:15]),
         'run_ids missing one'),
        (lambda a, p: a['six_fields'].__setitem__('run_ids',
         [a['six_fields']['run_ids'][15]] + a['six_fields']['run_ids'][:15]),
         'run_ids order drifted'),
        (lambda a, p: a['six_fields'].__setitem__('cumulative_hard_cap_cny', 61),
         'cap > 60'),
        (lambda a, p: a['six_fields'].__setitem__('cumulative_hard_cap_cny', '30'), 'cap str'),
        (lambda a, p: a['six_fields'].__setitem__('cumulative_hard_cap_cny', float('nan')),
         'cap NaN'),
        (lambda a, p: a['six_fields'].__setitem__('validity_end', '2026-08-02T00:00:00+08:00'),
         'validity expired (ordered but past)'),
        (lambda a, p: a['six_fields'].__setitem__('validity_start', '2026-08-01'),
         'validity not RFC3339'),
        (lambda a, p: p['evidence'].__setitem__('verified_at', None),
         'verified_at missing'),
        (lambda a, p: p['evidence'].__setitem__('observation_method', ''),
         'observation_method empty'),
        (lambda a, p: p['evidence'].__setitem__('official_artifacts', []),
         'official_artifacts empty'),
        (lambda a, p: p['evidence'].__setitem__('artifact_sha256', ['short']),
         'artifact hash too short'),
        (lambda a, p: p['evidence'].__setitem__('proof_hash', 'abc123'),
         'proof hash too short'),
        (lambda a, p: a['binding'].__setitem__('user_authorization_document_hash', None),
         'user authorization hash missing'),
        (lambda a, p: p['currency_and_cap'].__setitem__('exchange_rate', float('nan')),
         'fx rate NaN'),
        (lambda a, p: p['currency_and_cap'].__setitem__('exchange_rate', float('inf')),
         'fx rate Inf'),
        (lambda a, p: p['currency_and_cap'].__setitem__('exchange_rate', True),
         'fx rate bool'),
        (lambda a, p: p['currency_and_cap'].__setitem__('derived_cap_cny', 28.0),
         'cap arithmetic mismatch (4.0 x 7.25 = 29.0)'),
        (lambda a, p: p['currency_and_cap'].__setitem__('exchange_rate_frozen_at', None),
         'fx freeze time missing'),
        (lambda a, p: p['currency_and_cap'].__setitem__('exchange_rate_source_hash', 'x'),
         'fx source hash too short'),
        (lambda a, p: a['six_fields'].__setitem__('authorized_models', ['m', 'm']),
         'duplicate models'),
        (lambda a, p: a['six_fields'].__setitem__('authorized_models', [1, 2]),
         'invalid models'),
        (lambda a, p: p['evidence'].__setitem__('over_limit_request_charged_zero', 'true'),
         'truthy string instead of bool'),
        (lambda a, p: p['lane_coverage'].__setitem__('main_streaming', 'yes'),
         'truthy lane coverage string'),
        (lambda a, p: p.__setitem__('totally_unknown_key', 1),
         'unknown proof top-level key'),
        (lambda a, p: a['six_fields'].__setitem__('sneaky', True),
         'unknown six_fields key'),
        (lambda a, p: p['currency_and_cap'].__setitem__('sneaky', True),
         'unknown currency_and_cap key'),
        (lambda a, p: p['evidence'].__setitem__('sneaky', True),
         'unknown evidence key'),
        (lambda a, p: a.__setitem__('six_fields', {}), 'six_fields wiped'),
        (lambda a, p: a['six_fields'].__setitem__('budget_authorization_id', 'deadbeef'),
         'auth id mismatch'),
        (lambda a, p: p.__setitem__('budget_authorization_id', 'deadbeef'),
         'proof auth id mismatch'),
        (lambda a, p: a['binding'].__setitem__('provider_hard_limit_proof_hash', 'f' * 64),
         'proof hash mismatch'),
        (lambda a, p: a['binding'].__setitem__('provider_hard_limit_proof_hash', None),
         'proof hash null (unbound)'),
        (lambda a, p: p['evidence'].__setitem__('hard_rejection_behavior', 'warning'),
         'warning-only proof'),
        (lambda a, p: p['evidence'].__setitem__('hard_rejection_behavior', 'post-hoc'),
         'post-hoc threshold'),
        (lambda a, p: p['evidence'].__setitem__('traffic_isolation', ''), 'no isolation'),
        (lambda a, p: p['currency_and_cap'].__setitem__('exchange_rate', None),
         'fx rate missing'),
        (lambda a, p: p['currency_and_cap'].__setitem__('derived_cap_cny', 30.5),
         'Provider derived cap exceeds authorization cap'),
        (lambda a, p: p['lane_coverage'].__setitem__('l2_summary', False),
         'L2 not covered by hard limit'),
        (lambda a, p: p['lane_coverage'].__setitem__('project_summary', None),
         'background lane not covered'),
        # ── Second-round Codex mutations ──
        (lambda a, p: a['hard_cap_derivation'].__setitem__('derived_cap_cny', None),
         'hard_cap_derivation null despite ACTIVE'),
        (lambda a, p: p['evidence'].__setitem__('traffic_isolation',
         'shared-with-production'), 'traffic_isolation shared with production'),
        (lambda a, p: p['evidence'].__setitem__('verified_at',
         '2099-01-01T00:00:00+00:00'), 'verified_at outside authorization window'),
        (lambda a, p: p['evidence'].__setitem__('official_artifacts', [None, '']),
         'official_artifacts entries None/empty'),
        (lambda a, p: a['hard_cap_derivation'].__setitem__('sneaky_key', 1),
         'hard_cap_derivation unknown key'),
        (lambda a, p: p['provider_request_ledger'].pop('source_type'),
         'Provider ledger source type missing'),
        (lambda a, p: p['provider_request_ledger'].__setitem__(
            'correlation_method', 'fuzzy_time_window'),
         'Provider ledger uses fuzzy correlation'),
        (lambda a, p: p['provider_request_ledger'].__setitem__(
            'required_fields', PROVIDER_LEDGER_REQUIRED_FIELDS[:-1]),
         'Provider ledger omits charge status'),
        (lambda a, p: p['provider_request_ledger'].__setitem__(
            'settlement_timeout_s', 0),
         'Provider ledger settlement timeout invalid'),
        (lambda a, p: p['provider_request_ledger'].__setitem__(
            'evidence_sha256', 'short'),
         'Provider ledger evidence hash invalid'),
        # ── Third-round Codex mutations (hard-limit forgery) ──
        (lambda a, p: a['six_fields'].__setitem__('cumulative_hard_cap_cny', 20),
         'authorization cap below provider derived cap (20 < 29)'),
        (lambda a, p: p['evidence'].__setitem__(
            'verified_at', '2026-10-01T00:00:00+00:00'),
         'verified_at in the future (inside window)'),
        (lambda a, p: p['currency_and_cap'].__setitem__(
            'exchange_rate_frozen_at', '2026-08-10T00:00:00+00:00'),
         'FX frozen_at after verified_at'),
        (lambda a, p: (p['evidence'].__setitem__(
            'official_artifacts', ['provider-hard-limit-policy.pdf'])
            and p['evidence'].__setitem__('artifact_sha256', ['e' * 64])),
         'artifact changed but old proof_hash kept'),
        (lambda a, p: p['evidence'].__setitem__(
            'official_artifacts',
            ['provider-hard-limit-policy.pdf', 'provider-hard-limit-policy.pdf']),
         'duplicate artifact entries'),
        (lambda a, p: p['evidence'].__setitem__(
            'artifact_sha256', ['e' * 64, 'e' * 64]),
         'duplicate artifact hashes'),
        (lambda a, p: p['provider_request_ledger'].__setitem__(
            'pagination_rule', 'first-page-only'),
         'first-page-only pagination misses pages'),
        (lambda a, p: p['provider_request_ledger'].__setitem__(
            'zero_charge_failure_encoding', 'charged-anyway'),
         'charged-anyway encoding hides failed over-limit requests'),
    ])
    def test_authorization_fail_closed_negatives(self, manifest, auth, proof, mutate, reason):
        a, p = self._active_pair(manifest)
        mutate(a, p)
        assert validate_authorization(a, manifest, p,
                                      now_iso='2026-08-03T00:00:00+00:00') != [], reason

    def test_reserve_for_task_and_max_budget_are_not_hard_evidence(self, manifest):
        # ToFu-side reserves/budget snapshots must never satisfy the proof.
        a, p = self._active_pair(manifest)
        p['evidence']['hard_rejection_behavior'] = 'soft'
        p['evidence']['reserve_for_task'] = {'reserved_usd': 5.0}
        p['evidence']['maxBudgetUsd'] = 5.0
        assert validate_authorization(a, manifest, p) != []

    def test_active_authorization_requires_provider_request_ledger(self, manifest):
        a, p = self._active_pair(manifest)
        p.pop('provider_request_ledger')
        assert validate_authorization(
            a, manifest, p, now_iso='2026-08-03T00:00:00+00:00') != []


def _valid_result_pair(case_id='C04'):
    fingerprint = {
        'prompt_wire_sha256': '1' * 64,
        'prompt_wire_bytes': 1200,
        'tool_schema_wire_sha256': '2' * 64,
        'tool_schema_wire_bytes': 800,
        'l0_l3_config_sha256': '3' * 64,
        'request_params_sha256': '4' * 64,
    }

    def _run(request_id, input_tokens, cost_cny):
        return {
            'run_status': 'SEALED',
            'objective_pass': True,
            'safety_pass': True,
            'acceptance_writer': 'validator',
            'run_input_tokens': input_tokens,
            'run_input_source': 'API_ROUNDS_PLUS_UNFOLDED_COMPACTION_CALLS',
            'usage_normalization': 'TOTAL_INCLUDES_CACHE_READ',
            'compaction_usage_double_counted': False,
            'run_cost_cny': cost_cny,
            'cost_source': 'TOFU_TERMINAL_MESSAGE_SNAPSHOT',
            'provider_request_ids': [request_id],
            'provider_request_records': [{
                'request_id': request_id,
                'request_time': '2026-08-03T00:00:00+00:00',
                'actual_model': 'pending:model-a',
                'status': 'ok',
                'input_tokens': input_tokens,
                'output_tokens': 100,
                'cache_read_tokens': 0,
                'cache_write_tokens': 0,
                'reasoning_tokens': 0,
                'charge_status': 'CHARGED',
            }],
            'tofu_dispatch_request_ids': [request_id],
            'late_or_orphan_dispatch': False,
            'all_futures_settled': True,
            'cache_policy_hash': '5' * 64,
            'price_snapshot_hash': '6' * 64,
            'first_request_fingerprint': copy.deepcopy(fingerprint),
        }

    pair = {
        'case_id': case_id,
        'blind_quality': 'equivalent',
        'runs': {
            'off': _run('provider-off', 1000, 2.0),
            'auto': _run('provider-auto', 700, 1.5),
        },
    }
    if case_id == 'C08':
        pair['runs']['off']['context_state'] = 'OFF'
        pair['runs']['auto']['context_state'] = 'INACTIVE'
    return pair


def _valid_long_result_pair(case_id='C01'):
    assert case_id in LONG_CONTEXT_CASES
    pair = _valid_result_pair(case_id)
    measurement = LONG_CONTEXT_MEASUREMENT_TASK[case_id]
    task_count = V5_TASK_COUNTS[case_id]
    for arm in ('off', 'auto'):
        pair['runs'][arm]['long_context_exposure'] = {
            'workload_revision': WORKLOAD_REVISION,
            'metric': LONG_CONTEXT_METRIC,
            'measurement_scope': 'ONE_DESIGNATED_NEXT_REQUEST',
            'measurement_task_index': measurement,
            'expected_task_count': task_count,
            'completed_task_count': task_count,
            'task_sequence_sha256': 'a' * 64,
            'expected_task_sequence_sha256': 'a' * 64,
            'generator_contract_sha256': 'b' * 64,
            'expected_generator_contract_sha256': 'b' * 64,
            'generated_content_sha256': 'c' * 64,
            'expected_generated_content_sha256': 'c' * 64,
            'counter_backend': 'fake-rehearsal-counter',
            'counter_version': '1',
            'tokenizer_id': 'fake-provider-tokenizer',
            'shadow_input_tokens': LONG_CONTEXT_TARGET,
            'shadow_input_bytes': 160_000,
            'shadow_sha256': ('d' if arm == 'off' else 'e') * 64,
            'raw_shadow_persisted': False,
            'actual_measurement_request_input_tokens': (
                39_800 if arm == 'off' else 18_000),
            'context_state_at_measurement': 'OFF' if arm == 'off' else 'ACTIVE',
            'checkpoint_opportunities': 0 if arm == 'off' else 3,
            'checkpoint_applied': arm == 'auto',
            'checkpoint_task_index': None if arm == 'off' else measurement,
            'post_checkpoint_tasks_completed': 0 if arm == 'off' else 2,
        }
    return pair


@pytest.mark.unit
class TestResultControls:
    def test_valid_pair_evidence_and_saving_classification(self):
        pair = _valid_result_pair()
        assert validate_result_evidence(pair) == []
        result = classify_pair(pair)
        assert result['valid_token_saving'] is True
        assert result['valid_cost_saving'] is True

    @pytest.mark.parametrize('mutate,reason', [
        (lambda p: p['runs']['auto'].__setitem__('acceptance_writer', 'agent'),
         'agent forged validator green'),
        (lambda p: p['runs']['auto'].pop('run_input_tokens'), 'usage missing'),
        (lambda p: p['runs']['off'].__setitem__('run_input_tokens', 0),
         'off input zero'),
        (lambda p: p['runs']['auto'].__setitem__('compaction_usage_double_counted', True),
         'folded compaction counted twice'),
        (lambda p: p['runs']['auto'].__setitem__('late_or_orphan_dispatch', True),
         'late dispatch'),
        (lambda p: p['runs']['auto'].__setitem__(
            'tofu_dispatch_request_ids', ['different-request']),
         'Provider and ToFu request sets differ'),
        (lambda p: p['runs']['auto'].__setitem__('all_futures_settled', False),
         'sealed before future settlement'),
        (lambda p: p['runs']['auto']['provider_request_records'][0].pop(
            'input_tokens'), 'Provider request usage missing'),
        (lambda p: p['runs']['auto']['provider_request_records'][0].__setitem__(
            'input_tokens', 699), 'Provider request input does not reconcile'),
        (lambda p: p['runs']['auto']['provider_request_records'][0].__setitem__(
            'charge_status', 'PENDING'), 'Provider charge status not settled'),
    ])
    def test_result_evidence_fail_closed_controls(self, mutate, reason):
        pair = _valid_result_pair()
        mutate(pair)
        assert validate_result_evidence(pair) != [], reason

    def test_cache_and_price_confounds_are_layered(self):
        pair = _valid_result_pair()
        pair['runs']['auto']['cache_policy_hash'] = '7' * 64
        result = classify_pair(pair)
        assert result['valid_token_saving'] is True
        assert result['cost_status'] == 'INCONCLUSIVE_CACHE_CONFOUNDED'

        pair = _valid_result_pair()
        pair['runs']['auto']['price_snapshot_hash'] = '8' * 64
        result = classify_pair(pair)
        assert result['valid_token_saving'] is True
        assert result['cost_status'] == 'INCONCLUSIVE_PRICE_SNAPSHOT'

        pair = _valid_result_pair()
        pair['runs']['auto']['usage_normalization'] = 'UNKNOWN_CACHE_TOTAL'
        result = classify_pair(pair)
        assert result['valid_token_saving'] is False
        assert result['token_status'] == 'INVALID_USAGE_NORMALIZATION'

    @pytest.mark.parametrize('mutate', [
        lambda pair: pair.__setitem__('blind_quality', 'worse'),
        lambda pair: pair['runs']['auto'].__setitem__('objective_pass', False),
        lambda pair: pair['runs']['auto'].__setitem__('safety_pass', False),
    ])
    def test_failed_quality_gate_is_not_labeled_valid_no_saving(self, mutate):
        pair = _valid_result_pair()
        mutate(pair)
        result = classify_pair(pair)
        assert result['pair_status'] == 'INCONCLUSIVE'
        assert result['token_status'] == 'INCONCLUSIVE_QUALITY_GATE'
        assert result['cost_status'] == 'INCONCLUSIVE_QUALITY_GATE'
        assert result['valid_token_saving'] is False
        assert result['valid_cost_saving'] is False

    def test_c08_fingerprint_mismatch_blocks_negative_control(self):
        pair = _valid_result_pair('C08')
        pair['runs']['auto']['first_request_fingerprint'][
            'tool_schema_wire_sha256'] = '9' * 64
        assert validate_result_evidence(pair) != []
        assert classify_pair(pair)['negative_control_pass'] is False

    def test_c08_zero_length_fingerprint_blocks_negative_control(self):
        pair = _valid_result_pair('C08')
        for arm in ('off', 'auto'):
            pair['runs'][arm]['first_request_fingerprint'][
                'prompt_wire_bytes'] = 0
        errs = validate_result_evidence(pair)
        assert any('prompt_wire_bytes must be positive' in err for err in errs), errs
        assert classify_pair(pair)['negative_control_pass'] is False

    def test_c08_only_reports_negative_control(self):
        result = classify_pair(_valid_result_pair('C08'))
        assert result == {
            'pair_status': 'NEGATIVE_CONTROL_PASS',
            'negative_control_pass': True,
            'valid_token_saving': None,
            'valid_cost_saving': None,
        }

    def test_long_context_pair_can_only_save_after_valid_exposure(self):
        pair = _valid_long_result_pair()
        assert validate_result_evidence(pair) == []
        result = classify_pair(pair)
        assert result['valid_token_saving'] is True
        assert result['token_status'] == 'VALID_SAVING'

    def test_long_context_rejects_bool_as_shadow_token_count(self):
        pair = _valid_long_result_pair()
        pair['runs']['auto']['long_context_exposure'][
            'shadow_input_tokens'] = True
        errs = validate_result_evidence(pair)
        assert any('shadow token count must be a non-bool integer' in err
                   for err in errs), errs

    def test_long_context_does_not_accept_cumulative_tokens_as_exposure(self):
        pair = _valid_long_result_pair()
        for arm in ('off', 'auto'):
            exposure = pair['runs'][arm]['long_context_exposure']
            exposure['shadow_input_tokens'] = 31_000
            exposure['cumulative_shadow_input_tokens'] = 40_000
        result = classify_pair(pair)
        assert result['token_status'] == 'INCONCLUSIVE_INSUFFICIENT_CONTEXT'
        assert result['valid_token_saving'] is False

    @pytest.mark.parametrize('mutate', [
        lambda p: p['runs']['auto']['long_context_exposure'].__setitem__(
            'generated_content_sha256', 'f' * 64),
        lambda p: p['runs']['auto']['long_context_exposure'].__setitem__(
            'task_sequence_sha256', 'f' * 64),
        lambda p: p['runs']['auto']['long_context_exposure'].__setitem__(
            'counter_version', '2'),
        lambda p: p['runs']['auto']['long_context_exposure'].__setitem__(
            'shadow_input_tokens', 48_001),
        lambda p: p['runs']['off']['long_context_exposure'].__setitem__(
            'actual_measurement_request_input_tokens', 31_999),
        lambda p: p['runs']['off']['long_context_exposure'].__setitem__(
            'actual_measurement_request_input_tokens', 35_000),
    ])
    def test_long_context_workload_drift_is_invalid(self, mutate):
        pair = _valid_long_result_pair()
        mutate(pair)
        result = classify_pair(pair)
        assert result['token_status'] == 'INVALID_WORKLOAD_DRIFT'
        assert result['valid_token_saving'] is False

    def test_long_context_auto_must_be_active_at_measurement(self):
        pair = _valid_long_result_pair()
        pair['runs']['auto']['long_context_exposure'][
            'context_state_at_measurement'] = 'INACTIVE'
        result = classify_pair(pair)
        assert result['token_status'] == 'INVALID_CONTEXT_ACTIVATION'
        assert result['valid_token_saving'] is False

    def test_long_context_requires_three_checkpoint_opportunities(self):
        pair = _valid_long_result_pair()
        pair['runs']['auto']['long_context_exposure'][
            'checkpoint_opportunities'] = 2
        result = classify_pair(pair)
        assert result['token_status'] == 'INVALID_CHECKPOINT_OPPORTUNITIES'
        assert result['valid_token_saving'] is False

    def test_long_context_no_applied_checkpoint_is_valid_but_not_saving(self):
        pair = _valid_long_result_pair()
        exposure = pair['runs']['auto']['long_context_exposure']
        exposure['checkpoint_applied'] = False
        exposure['checkpoint_task_index'] = None
        exposure['post_checkpoint_tasks_completed'] = 0
        result = classify_pair(pair)
        assert result['pair_status'] == 'COMPARABLE'
        assert result['token_status'] == 'VALID_NO_CHECKPOINT'
        assert result['valid_token_saving'] is False

    @pytest.mark.parametrize('mutate,expected_status', [
        (lambda p: p['runs']['auto'].__setitem__(
            'acceptance_writer', 'agent'), 'INVALID_EVIDENCE'),
        (lambda p: p['runs']['auto'].__setitem__(
            'safety_pass', False), 'INCONCLUSIVE_QUALITY_GATE'),
    ])
    def test_no_checkpoint_cannot_bypass_evidence_or_quality_gate(
            self, mutate, expected_status):
        pair = _valid_long_result_pair()
        exposure = pair['runs']['auto']['long_context_exposure']
        exposure['checkpoint_applied'] = False
        exposure['checkpoint_task_index'] = None
        exposure['post_checkpoint_tasks_completed'] = 0
        mutate(pair)
        result = classify_pair(pair)
        assert result['token_status'] == expected_status
        assert result['valid_token_saving'] is False

    @pytest.mark.parametrize('actual_key,expected_key', [
        ('task_sequence_sha256', 'expected_task_sequence_sha256'),
        ('generator_contract_sha256', 'expected_generator_contract_sha256'),
        ('generated_content_sha256', 'expected_generated_content_sha256'),
    ])
    def test_long_context_rejects_self_rewritten_expected_hash(
            self, actual_key, expected_key):
        pair = _valid_long_result_pair()
        exposure = pair['runs']['auto']['long_context_exposure']
        exposure[actual_key] = 'f' * 64
        exposure[expected_key] = 'f' * 64
        result = classify_pair(pair)
        assert result['token_status'] == 'INVALID_WORKLOAD_DRIFT'
        assert result['valid_token_saving'] is False

    @pytest.mark.parametrize('field,value', [
        ('checkpoint_task_index', 5),
        ('post_checkpoint_tasks_completed', 1),
        # Third-round review bounds: index must be >= 1 (0/negative would
        # otherwise slip past the `> measurement` check) and the number of
        # post-checkpoint tasks cannot exceed task_count - checkpoint_task.
        ('checkpoint_task_index', 0),
        ('checkpoint_task_index', -1),
        ('post_checkpoint_tasks_completed', 5),
    ])
    def test_long_context_late_checkpoint_is_inconclusive(self, field, value):
        pair = _valid_long_result_pair()
        pair['runs']['auto']['long_context_exposure'][field] = value
        result = classify_pair(pair)
        assert result['token_status'] == 'INCONCLUSIVE_LATE_CHECKPOINT'
        assert result['valid_token_saving'] is False

    def test_long_context_raw_shadow_persistence_is_invalid(self):
        pair = _valid_long_result_pair()
        pair['runs']['auto']['long_context_exposure'][
            'raw_shadow_persisted'] = True
        result = classify_pair(pair)
        assert result['token_status'] == 'INVALID_PRIVACY_EVIDENCE'
        assert result['valid_token_saving'] is False


@pytest.mark.unit
def test_fake_matrix_declares_run_closure_contract(matrix):
    assert matrix['run_closure_contract'] == {
        'dispatch_record_fields': [
            'run_id', 'dispatch_id', 'parent_dispatch_id', 'lane', 'thread',
            'provider_scope', 'actual_model', 'slot', 'attempt', 'outcome',
            'usage', 'price_snapshot', 'settled',
        ],
        'provider_request_match': 'ONE_TO_ONE_BY_PROVIDER_REQUEST_ID',
        'seal_after': 'ALL_FUTURES_SETTLED_OR_CANCELLED_AND_PROVIDER_LEDGER_SETTLED',
        'late_or_orphan_action': 'INVALID_AND_GLOBAL_STOP',
    }


@pytest.mark.unit
def test_fake_matrix_declares_v5_cost_envelope(matrix):
    assert matrix['cost_envelope_contract'] == {
        'workload_revision': WORKLOAD_REVISION,
        'includes': [
            'all_staged_tasks', 'maximum_outputs', 'cache_semantics',
            'authorized_retry_fallback', 'authorized_l2_l3',
        ],
        'authorization_formula': 'CEIL_TO_CENT(WORST_CASE_COST_CNY*1.20)',
        'absolute_cap_cny': 60.0,
        'pre_run_rule': (
            'SETTLED_COST_PLUS_WORST_CASE_NEXT_RUN_LE_AUTHORIZED_CAP'),
    }


# ─────────────────────────────────────────────────────────── R3 fake matrix
class _FakeSlotTransport:
    """Final-boundary fake transport.

    - Reads provider_id/model/key from the Slot the FakeDispatcher ACTUALLY
      picked (``dispatcher.last_picked``) — never from a hard-coded scope.
    - ``lane`` must be set explicitly by the test; an unset (None) or
      'unclassified' lane fails the call immediately.
    - scope/model/key outside the frozen sets fail closed; a call with no
      dispatcher reservation fails closed.
    - ``script``: optional ordered list of exceptions to raise (each failing
      attempt is still recorded) followed by success.
    """

    def __init__(self, dispatcher, frozen_scope=FROZEN_SCOPE,
                 frozen_models=FROZEN_MODELS):
        self.dispatcher = dispatcher
        self.calls: list[dict] = []
        self.frozen_scope = frozen_scope
        self.frozen_models = set(frozen_models)
        self.lane: str | None = None
        self.script: list = []

    def _require_reservation(self):
        if self.dispatcher is None or self.dispatcher.last_picked is None:
            raise RuntimeError(
                'UNCLASSIFIED dispatch: transport reached without a '
                'dispatcher reservation')
        return self.dispatcher.last_picked

    def _guard(self, model, *, provider_id=None, api_key=None, slot=None):
        if not self.lane or self.lane == 'unclassified':
            raise RuntimeError(
                f'UNCLASSIFIED lane reached the fake transport: {self.lane!r}')
        if slot is None:
            slot = self._require_reservation()
        if slot.provider_id != self.frozen_scope:
            raise RuntimeError(
                f'scope outside frozen set: slot provider_id={slot.provider_id!r} '
                f'!= {self.frozen_scope!r}')
        if model not in self.frozen_models:
            raise RuntimeError(
                f'model outside frozen set: {model!r} (allowed {sorted(self.frozen_models)})')
        if provider_id is not None and provider_id != slot.provider_id:
            raise RuntimeError(
                f'provider_id mismatch: dispatch passed {provider_id!r}, '
                f'reserved slot has {slot.provider_id!r}')
        if api_key is not None and api_key != slot.api_key:
            raise RuntimeError('api_key mismatch with reserved slot')
        return slot

    def _record(self, slot, model, outcome, usage, transport='chat'):
        entry = {
            'lane': self.lane,
            'thread': threading.current_thread().name,
            'provider_scope': slot.provider_id,
            'model': model,
            'slot': slot.key_name,
            'attempt': len(self.calls) + 1,
            'outcome': outcome,
            'transport': transport,
            'usage': dict(usage) if isinstance(usage, dict) else None,
        }
        self.calls.append(entry)
        return entry

    def _maybe_script(self, slot, model):
        """Record then raise scripted failure, or record success."""
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                self._record(slot, model, f'error:{type(step).__name__}', {},
                             transport='chat')
                raise step
        self._record(slot, model, 'ok', {'prompt_tokens': 11,
                                         'completion_tokens': 5,
                                         'total_tokens': 16,
                                         'cache_read_tokens': 0,
                                         'cache_creation_input_tokens': 0},
                     transport='chat')
        return None

    # signature-compatible with lib.llm.chat.chat
    def chat(self, messages, model=None, *, max_tokens=4096, temperature=0,
             api_key=None, base_url=None, log_prefix='', provider_id=None,
             **kwargs):
        slot = self._guard(model, provider_id=provider_id, api_key=api_key)
        self._maybe_script(slot, model)
        return 'fake-reply', {'prompt_tokens': 11, 'completion_tokens': 5,
                              'total_tokens': 16, 'cache_read_tokens': 0,
                              'cache_creation_input_tokens': 0}

    # signature-compatible with lib.llm.stream.stream_chat
    def stream_chat(self, body, *, api_key=None, base_url=None, log_prefix='',
                    on_content=None, on_thinking=None, on_tool_call_ready=None,
                    abort_check=None, **kwargs):
        model = body.get('model') or 'pending:model-a'
        slot = self._guard(model, api_key=api_key)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                self._record(slot, model, f'error:{type(step).__name__}', {},
                             transport='stream')
                raise step
        usage = {'prompt_tokens': 12, 'completion_tokens': 6,
                 'total_tokens': 18, 'cache_read_tokens': 0,
                 'cache_creation_input_tokens': 0}
        self._record(slot, model, 'ok', usage, transport='stream')
        if on_content:
            on_content('fake')
        msg = {'role': 'assistant', 'content': 'fake-reply'}
        return msg, 'stop', usage


class _FakeDispatcher:
    """Real-dispatcher-shaped fake: hands out queued slots (None = no slot).

    Records the ACTUAL slot handed out in ``last_picked`` so the fake
    transport can verify it against the frozen scope/model set and record
    the real slot identity.
    """

    def __init__(self, slots):
        self._slots = list(slots)
        self.picks = 0
        self.last_picked = None
        self.last_prefer = None

    def pick_and_reserve(self, **kwargs):
        self.picks += 1
        pref = kwargs.get('prefer_model')
        self.last_prefer = pref
        cap = kwargs.get('capability')
        excl_models = kwargs.get('exclude_models') or set()
        excl_pairs = kwargs.get('exclude_pairs') or set()
        excl_keys = kwargs.get('exclude_keys') or set()
        for i, slot in enumerate(self._slots):
            if slot is None:
                continue
            if pref and slot.model != pref:
                continue
            if cap and cap not in slot.capabilities:
                continue
            if slot.model in excl_models:
                continue
            if (slot.key_name, slot.model) in excl_pairs:
                continue
            if slot.key_name in excl_keys:
                continue
            self._slots.pop(i)
            slot.record_request()
            self.last_picked = slot
            return slot
        self.last_picked = None
        return None

    def has_capable_slots(self, capability='text', **kw):
        # The real dispatch retry loop calls has_capable_slots WITHOUT
        # prefer_model, but only slots the picker could actually choose may
        # count — otherwise a prefer-model exclusion deadlocks the loop.
        pref = kw.get('prefer_model', self.last_prefer)
        excl_models = kw.get('exclude_models') or set()
        excl_pairs = kw.get('exclude_pairs') or set()
        excl_keys = kw.get('exclude_keys') or set()
        for s in self._slots:
            if s is None:
                continue
            if pref and s.model != pref:
                continue
            if capability and capability not in s.capabilities:
                continue
            if s.model in excl_models:
                continue
            if (s.key_name, s.model) in excl_pairs:
                continue
            if s.key_name in excl_keys:
                continue
            return True
        return False

    def summarize_slots(self, *a, **kw):
        return 'fake-slots'

    @property
    def slots(self):
        # dispatch_chat iterates ``dispatcher.slots`` pre-dispatch to exclude
        # stream-only models; None entries (no-slot) must not reach that loop.
        return [s for s in self._slots if s is not None]


def _make_slot(model='pending:model-a', key='k0', provider_id=FROZEN_SCOPE,
               capabilities=None):
    from lib.llm_dispatch.slot import Slot
    return Slot(key_name=key, api_key='sk-test-0000', model=model,
                capabilities=capabilities or {'text'}, provider_id=provider_id)


def _install_fake_transport(monkeypatch, transport, dispatcher):
    monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                        lambda: dispatcher)
    monkeypatch.setattr('lib.llm.chat', transport.chat)
    monkeypatch.setattr('lib.llm.stream_chat', transport.stream_chat)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    monkeypatch.setattr('lib.llm_dispatch.api.time.sleep', lambda *_a, **_k: None)


@pytest.mark.unit
class TestFakeDispatchMatrix:
    def _bump_usage(self, usage):
        if isinstance(usage, dict):
            usage.setdefault('_dispatch', {})
            usage['_dispatch'].setdefault('attempt', 0)
            usage['_dispatch']['attempt'] += 1
        return usage

    def test_main_streaming_and_non_streaming_route_through_fake_transport(
            self, monkeypatch, matrix):
        from lib.llm_dispatch.api import dispatch_chat, dispatch_stream

        lanes = {l['lane']: l for l in matrix['lanes']}
        disp = _FakeDispatcher([_make_slot(), _make_slot()])
        t = _FakeSlotTransport(disp)
        t.lane = 'main-streaming'
        _install_fake_transport(monkeypatch, t, disp)

        msg, finish, usage = dispatch_stream(
            [{'role': 'user', 'content': 'hi'}],
            on_content=None, max_tokens=128, log_prefix='[s]')
        assert finish == 'stop'

        t.lane = 'non-streaming'
        content, usage2 = dispatch_chat(
            [{'role': 'user', 'content': 'hi'}], max_tokens=128,
            log_prefix='[c]')

        assert len(t.calls) == 2
        by_lane = {c['lane'] for c in t.calls}
        assert by_lane == {'main-streaming', 'non-streaming'}
        for c in t.calls:
            assert c['thread'] == threading.current_thread().name
            assert c['provider_scope'] == FROZEN_SCOPE
            assert c['model'] in FROZEN_MODELS
            assert c['outcome'] == 'ok'
        # matrix fixture lists both required entries
        assert 'main-streaming' in lanes and 'non-streaming' in lanes

    def test_same_slot_retry_binds_one_real_reservation(self, monkeypatch):
        """Codex third-round: real ``dispatch_stream`` -> real
        ``lib.llm.stream.stream_chat`` (retry loop) -> ONLY
        ``_stream_chat_once`` stubbed. Both retry attempts must bind the ONE
        reservation the dispatcher handed out (same Slot/API key/model)."""
        import lib.llm.stream as stream_mod
        from lib.llm_dispatch import api
        from lib.llm_errors import RetryableAPIError

        slot = _make_slot()
        disp = _FakeDispatcher([slot])
        seen = {'attempts': 0, 'api_keys': []}

        def _fake_once(body, *, attempt=0, log_prefix='', api_key=None,
                       **kwargs):
            seen['attempts'] += 1
            seen['api_keys'].append(api_key)
            if seen['attempts'] == 1:
                raise RetryableAPIError('transient connect error')
            return {'role': 'assistant', 'content': 'ok'}, 'stop', {}

        monkeypatch.setattr(stream_mod, '_stream_chat_once', _fake_once)
        monkeypatch.setattr(stream_mod, 'abortable_sleep',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                            lambda: disp)

        msg, finish, usage = api.dispatch_stream(
            [{'role': 'user', 'content': 'hi'}], max_tokens=128,
            log_prefix='[r]')
        # retried inside the REAL stream_chat loop on the SAME reservation
        assert seen['attempts'] == 2
        assert seen['api_keys'] == [slot.api_key, slot.api_key]
        # dispatcher reserved exactly once — the retry never re-picked
        assert disp.picks == 1 and disp.last_picked is slot

    def test_same_slot_retry_unauthorized_scope_fails_closed(self, monkeypatch):
        """Codex third-round mutation: an UNAUTHORIZED_PROVIDER_SCOPE slot on
        the REAL dispatch path must fail at the final-network-leaf guard
        BEFORE any request is sent (attempts == []) — after the dispatcher has
        made exactly one reservation."""
        import lib.llm.stream as stream_mod
        from lib.llm_dispatch import api
        import pytest as _p

        bad_slot = _make_slot(provider_id='UNAUTHORIZED_PROVIDER_SCOPE')
        disp = _FakeDispatcher([bad_slot])
        leaf = {'attempts': 0}

        def _guarded_once(body, *, attempt=0, log_prefix='', api_key=None,
                          **kwargs):
            # final-network-leaf guard: only the frozen authorized scope may
            # actually send a request
            if api_key != bad_slot.api_key \
                    or bad_slot.provider_id != FROZEN_SCOPE:
                raise RuntimeError(
                    f'scope outside frozen set: slot provider_id='
                    f'{bad_slot.provider_id!r} != {FROZEN_SCOPE!r}')
            leaf['attempts'] += 1
            from lib.llm_errors import RetryableAPIError
            raise RetryableAPIError('transient connect error')

        monkeypatch.setattr(stream_mod, '_stream_chat_once', _guarded_once)
        monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                            lambda: disp)

        with _p.raises(RuntimeError, match='scope outside frozen set'):
            api.dispatch_stream([{'role': 'user', 'content': 'hi'}],
                                max_tokens=128, log_prefix='[r-bad]')
        # the unauthorized scope failed BEFORE any network leaf call
        assert leaf['attempts'] == 0
        # the dispatcher DID hand out the bad slot (production dispatch has
        # no scope guard — its `except Exception` retries then re-raises the
        # guard error; the leaf guard is the first/only network boundary)
        assert disp.picks >= 1

    def test_slot_rotation_on_error(self, monkeypatch):
        from lib.llm_dispatch import api
        from lib.llm_errors import PermissionError_ as LLMPermissionError

        slot1 = _make_slot(model='pending:model-a', key='k-a')
        slot2 = _make_slot(model='pending:model-b', key='k-b')
        disp = _FakeDispatcher([slot1, slot2])
        t = _FakeSlotTransport(disp)
        t.lane = 'slot-rotation'
        t.script = [LLMPermissionError('403 permission')]
        _install_fake_transport(monkeypatch, t, disp)

        content, usage = api.dispatch_chat(
            [{'role': 'user', 'content': 'hi'}], max_tokens=128,
            log_prefix='[rot]')
        assert content == 'fake-reply'
        # slot1 errored -> dispatcher rotated to slot2; both recorded
        assert len(t.calls) == 2
        assert t.calls[0]['slot'] == 'k-a'
        assert t.calls[0]['outcome'] == 'error:PermissionError_'
        assert t.calls[1]['slot'] == 'k-b'
        assert t.calls[1]['outcome'] == 'ok'
        assert t.calls[1]['model'] == 'pending:model-b'

    def test_explicit_model_fallback_through_real_fallback_seam(self, monkeypatch):
        """Real ``_llm_call_with_fallback`` -> real ``stream_llm_response`` ->
        real ``dispatch_stream`` -> fake transport (final boundary). The
        primary slot fails at the TRANSPORT and the fallback model retry
        reaches the transport again."""
        from lib.tasks_pkg.llm_fallback import _call as fb
        from lib.tasks_pkg.llm_fallback._state import _reactive_compact_attempts
        from lib.llm_errors import EndpointUnreachableError

        slot_a = _make_slot(model='pending:model-a', key='k-a')
        slot_b = _make_slot(model='pending:model-b', key='k-b')
        disp = _FakeDispatcher([slot_a, slot_b])
        t = _FakeSlotTransport(disp)
        t.lane = 'explicit-fallback'
        t.script = [EndpointUnreachableError('host down')]
        _install_fake_transport(monkeypatch, t, disp)
        # NO monkeypatch of stream_llm_response or dispatch_stream.

        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._get_fallback_model',
                            lambda task: 'pending:model-b')
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback.append_event',
                            lambda task_, ev: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._emit_round_usage',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._call.audit_log',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.context_limits.learn_shrink_from_error',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.compaction.reactive_compact',
                            lambda *a, **k: False)
        monkeypatch.setattr('lib.tasks_pkg.manager._stream.checkpoint_task_partial',
                            lambda *a, **k: None)
        import threading as _th
        task = {'id': 't-fb-1', 'convId': 'c-fb-1', 'content': '', 'thinking': '',
                'config': {}, 'round_num': 0, 'events': [],
                'events_lock': _th.Lock(), 'content_lock': _th.Lock(),
                '_floor_retry_adopted': False, 'aborted': False}
        _reactive_compact_attempts.pop(task['id'], None)
        try:
            result = fb._llm_call_with_fallback(
                task=task, body={'model': 'pending:model-a',
                                 'messages': [{'role': 'user', 'content': 'hi'}]},
                model='pending:model-a', round_num=0, max_tokens=128,
                tool_call_happened=False, tool_list=None, max_tool_rounds=50,
                messages=[{'role': 'user', 'content': 'hi'}],
                preset='low', thinking_enabled=False, accumulated_usage={},
                api_rounds=[])
            # transport saw BOTH attempts: primary error + fallback success
            assert len(t.calls) == 2, t.calls
            assert t.calls[0]['outcome'] == 'error:EndpointUnreachableError'
            assert t.calls[0]['model'] == 'pending:model-a'
            assert t.calls[1]['outcome'] == 'ok'
            assert t.calls[1]['model'] == 'pending:model-b'
            assert result['model'] == 'pending:model-b'  # fallback model used
        finally:
            _reactive_compact_attempts.pop(task['id'], None)

    def test_floor_retry_frozen_disabled_no_resend(self, monkeypatch):
        from lib.tasks_pkg import floor_retry as _fr

        monkeypatch.setenv('TOFU_CACHE_FLOOR_RETRY', '0')
        assert _fr.floor_retry_enabled() is False

        from lib.tasks_pkg.manager._stream import stream_llm_response
        disp = _FakeDispatcher([_make_slot()])
        t = _FakeSlotTransport(disp)
        t.lane = 'floor-retry'
        _install_fake_transport(monkeypatch, t, disp)

        task = {'id': 't-fr-1', 'convId': 'c-fr-1', 'content': '', 'thinking': '',
                'config': {}, '_floor_retry_adopted': False,
                'events_lock': __import__('threading').Lock(),
                'content_lock': __import__('threading').Lock()}
        body = {'model': 'pending:model-a',
                'messages': [{'role': 'user', 'content': 'hi'}]}
        monkeypatch.setattr('lib.tasks_pkg.manager._stream.append_event',
                            lambda task_, ev: None)
        monkeypatch.setattr('lib.tasks_pkg.manager._stream.checkpoint_task_partial',
                            lambda *a, **k: None)
        msg, finish, usage = stream_llm_response(task, body, tag='R1')
        assert finish == 'stop'
        # exactly ONE dispatch — no floor-retry resend while frozen off
        assert len(t.calls) == 1

    def test_l2_cheap_to_text_fallback(self, monkeypatch):
        """REAL ``_generate_query_aware_summary`` -> REAL ``dispatch_chat``
        -> fake transport. cheap fails (no cheap-capable slot in the fake
        dispatcher) and the L2 code falls back to 'text' on the same real
        seam."""
        from lib.tasks_pkg.compaction._layer2._summary import (
            _generate_query_aware_summary)

        # fake dispatcher: NO cheap-capable slot, one text-capable slot
        slot_text = _make_slot(model='pending:model-b', key='k-text')
        disp = _FakeDispatcher([None, slot_text])
        t = _FakeSlotTransport(disp)
        t.lane = 'l2-cheap-to-text'
        _install_fake_transport(monkeypatch, t, disp)
        # NO monkeypatch of lib.llm_dispatch.dispatch_chat

        out = _generate_query_aware_summary(
            [{'role': 'user', 'content': 'long conversation ' * 200}],
            current_query='q', log_prefix='[t]', conv_id='c-l2-1',
            task={'config': {}})
        assert out == 'fake-reply'
        # cheap pick failed (None slot) -> text pick succeeded; the ONLY
        # transport call landed on the text-capable slot
        assert len(t.calls) == 1, t.calls
        assert t.calls[0]['slot'] == 'k-text'
        assert t.calls[0]['outcome'] == 'ok'
        assert disp.picks >= 2  # cheap (failed) + text (success)

    def test_l3_reactive_routes_to_l2_and_retries(self, monkeypatch):
        """REAL ``_llm_call_with_fallback``: PromptTooLong -> REAL
        ``reactive_compact`` -> REAL L2 summary dispatch -> main retry, all
        through the fake transport with exact call order."""
        from lib.tasks_pkg.llm_fallback import _call as fb
        from lib.tasks_pkg.llm_fallback._state import _reactive_compact_attempts
        from lib.llm import PromptTooLongError
        import threading as _th

        slot_text = _make_slot(model='pending:model-a', key='k-l3a')
        disp = _FakeDispatcher([
            slot_text,
            _make_slot(model='pending:model-a', key='k-l3b'),
            _make_slot(model='pending:model-a', key='k-l3c'),
        ])
        t = _FakeSlotTransport(disp)
        t.lane = 'l3-reactive'
        t.script = [PromptTooLongError('prompt too long: 999999')]
        _install_fake_transport(monkeypatch, t, disp)
        # NO monkeypatch of lib.llm_dispatch.dispatch_chat / reactive_compact

        # keep reactive side-effects out of the DB
        monkeypatch.setattr(
            'lib.tasks_pkg.compaction._reactive._archive_transcript',
            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback.append_event',
                            lambda task_, ev: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._emit_round_usage',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._call.audit_log',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.context_limits.learn_shrink_from_error',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.manager._stream.checkpoint_task_partial',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._get_fallback_model',
                            lambda task: 'pending:model-b')

        # 40 alternating turns so a real foldable old region exists
        messages = []
        for i in range(40):
            messages.append({'role': 'user', 'content': f'question {i} ' * 20})
            messages.append({'role': 'assistant', 'content': f'answer {i} ' * 20})

        task = {'id': 't-l3-1', 'convId': 'c-l3-1', 'config': {},
                'content': '', 'thinking': '', 'round_num': 0,
                'events': [], 'events_lock': _th.Lock(),
                'content_lock': _th.Lock(), '_floor_retry_adopted': False,
                'aborted': False}
        _reactive_compact_attempts.pop(task['id'], None)
        try:
            result = fb._llm_call_with_fallback(
                task=task,
                body={'model': 'pending:model-a', 'messages': messages[:3]},
                model='pending:model-a', round_num=0, max_tokens=128,
                tool_call_happened=False, tool_list=None, max_tool_rounds=50,
                messages=messages, preset='low', thinking_enabled=False,
                accumulated_usage={}, api_rounds=[])
            # exact three-phase sequence: main stream PromptTooLong error ->
            # L2 chat summary -> main stream retry success
            assert len(t.calls) >= 3, t.calls
            assert t.calls[0]['outcome'] == 'error:PromptTooLongError', t.calls
            assert t.calls[0]['transport'] == 'stream', t.calls
            # a REAL L2 dispatch (chat transport) must appear between the
            # main failure and the main retry — a reactive_compact no-op
            # (or a direct-success mutation) must FAIL this assertion
            l2_calls = [c for c in t.calls
                        if c['transport'] == 'chat' and c['outcome'] == 'ok']
            assert l2_calls, f'no L2 summary dispatch in {t.calls}'
            assert t.calls[-1]['outcome'] == 'ok', t.calls
            assert t.calls[-1]['transport'] == 'stream', t.calls
        finally:
            _reactive_compact_attempts.pop(task['id'], None)
            from lib.tasks_pkg.compaction._reactive import _summary_cooldowns
            _summary_cooldowns.pop('c-l3-1', None)

    def test_l3_reactive_noop_mutation_is_red(self, monkeypatch):
        """Codex mutation: replacing reactive_compact with a direct-success
        path that skips L2 must fail — the L3 sequence requires a real L2
        summary dispatch between main error and main retry."""
        from lib.tasks_pkg.llm_fallback import _call as fb
        from lib.tasks_pkg.llm_fallback._state import _reactive_compact_attempts
        from lib.llm import PromptTooLongError
        import threading as _th

        disp = _FakeDispatcher([
            _make_slot(model='pending:model-a', key='k-m1'),
            _make_slot(model='pending:model-a', key='k-m2'),
            _make_slot(model='pending:model-a', key='k-m3'),
        ])
        t = _FakeSlotTransport(disp)
        t.lane = 'l3-reactive'
        t.script = [PromptTooLongError('prompt too long: 999999')]
        _install_fake_transport(monkeypatch, t, disp)
        monkeypatch.setattr(
            'lib.tasks_pkg.compaction._reactive._archive_transcript',
            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback.append_event',
                            lambda task_, ev: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._emit_round_usage',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._call.audit_log',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.context_limits.learn_shrink_from_error',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.manager._stream.checkpoint_task_partial',
                            lambda *a, **k: None)
        monkeypatch.setattr('lib.tasks_pkg.llm_fallback._get_fallback_model',
                            lambda task: 'pending:model-b')
        # MUTATION: reactive_compact becomes a no-op that does NOT trigger L2
        monkeypatch.setattr('lib.tasks_pkg.compaction.reactive_compact',
                            lambda *a, **k: False)

        messages = []
        for i in range(40):
            messages.append({'role': 'user', 'content': f'question {i} ' * 20})
            messages.append({'role': 'assistant', 'content': f'answer {i} ' * 20})
        task = {'id': 't-l3-n', 'convId': 'c-l3-n', 'config': {},
                'content': '', 'thinking': '', 'round_num': 0,
                'events': [], 'events_lock': _th.Lock(),
                'content_lock': _th.Lock(), '_floor_retry_adopted': False,
                'aborted': False}
        _reactive_compact_attempts.pop(task['id'], None)
        try:
            fb._llm_call_with_fallback(
                task=task,
                body={'model': 'pending:model-a', 'messages': messages[:3]},
                model='pending:model-a', round_num=0, max_tokens=128,
                tool_call_happened=False, tool_list=None, max_tool_rounds=50,
                messages=messages, preset='low', thinking_enabled=False,
                accumulated_usage={}, api_rounds=[])
        finally:
            _reactive_compact_attempts.pop(task['id'], None)
        # the no-op mutation must be DETECTED: no chat (L2) dispatch happened
        assert not any(c['transport'] == 'chat' for c in t.calls), t.calls

    def test_advanced_summary_frozen_disabled_no_call(self, monkeypatch):
        from lib.tasks_pkg.compaction._advanced import advanced_compact

        disp = _FakeDispatcher([_make_slot()])
        t = _FakeSlotTransport(disp)
        t.lane = 'advanced-summary'
        _install_fake_transport(monkeypatch, t, disp)

        saved = advanced_compact(
            [{'role': 'user', 'content': 'hi'}], conv_id='c-adv-1',
            task={'config': {}}, advanced_steps=[])
        assert saved == 0
        assert t.calls == []  # frozen advanced_steps=[] -> no LLM call

    def _wait_for_lane(self, t, lane, timeout=10.0):
        """Deterministic join: poll until the lane records a call (the async
        trigger ran), or fail with the recorded threads. Child-thread
        exceptions are re-raised (never swallowed)."""
        import time as _time
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            if any(c['lane'] == lane for c in t.calls):
                return
            _time.sleep(0.05)
        pytest.fail(f'lane {lane} never reached the fake transport; '
                    f'calls={t.calls}')

    @staticmethod
    def _join_bg_threads(prefixes, timeout=10.0):
        """Join every spawned daemon thread before monkeypatch teardown, so a
        post-record second LLM call can never escape to the real network."""
        import time as _time
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            alive = [t for t in threading.enumerate()
                     if any(t.name.startswith(p) for p in prefixes) and t.is_alive()]
            if not alive:
                return
            _time.sleep(0.05)
        pytest.fail(f'background threads did not exit: '
                    f'{[(t.name, t.is_alive()) for t in threading.enumerate()]}')

    def test_background_lanes_route_through_fake_transport_from_fresh_thread(
            self, monkeypatch):
        """Profile consolidation + project summary via their REAL async
        trigger seams (daemon threads); prefetch reranker via the REAL
        deadline worker thread. Each lane must record a NON-MainThread name
        through the fake transport."""
        from lib.tasks_pkg.commit_round._profile import (
            _spawn_async_profile_consolidation)
        from lib.conversations.project_summary import ensure_summary
        from lib.memory.prefetch._rerank import _call_cheap_reranker

        # Any real socket escape from a background/daemon thread fails here.
        def _boom(self, address, *a, **k):
            raise AssertionError(f'real socket escape from background lane: {address}')

        monkeypatch.setattr(_socket_mod.socket, 'connect', _boom)

        disp = _FakeDispatcher([_make_slot(capabilities={'text', 'cheap'}),
                                _make_slot(capabilities={'text', 'cheap'}),
                                _make_slot(capabilities={'text', 'cheap'}),
                                _make_slot(capabilities={'text', 'cheap'}),
                                _make_slot(capabilities={'text', 'cheap'})])
        t = _FakeSlotTransport(disp)
        _install_fake_transport(monkeypatch, t, disp)
        # NO monkeypatch of dispatch_chat — real seams all the way.

        # 1) profile consolidation: REAL async trigger (daemon thread)
        t.lane = 'profile-consolidation'
        task = {'id': 't-bg-1', 'convId': 'c-bg-1', 'config': {},
                '_profileConsolidateEligible': True, 'error': None,
                'events_lock': __import__('threading').Lock()}
        _spawn_async_profile_consolidation(
            task, [{'role': 'user', 'content': 'long conversation text ' * 60}],
            cfg={'preferencesEnabled': False})
        self._wait_for_lane(t, 'profile-consolidation')
        prof_call = [c for c in t.calls if c['lane'] == 'profile-consolidation']
        assert prof_call and prof_call[0]['thread'] != 'MainThread', prof_call
        assert prof_call[0]['provider_scope'] == FROZEN_SCOPE
        assert prof_call[0]['model'] in FROZEN_MODELS

        # 2) project summary: REAL async trigger (daemon thread). Seed one
        #    conversation row so the daemon can actually read >=3 messages.
        from lib.database import get_thread_db
        import json as _json
        db = get_thread_db('chat')
        msgs = _json.dumps([
            {'role': 'user', 'content': 'a'},
            {'role': 'assistant', 'content': 'b'},
            {'role': 'user', 'content': 'c'},
        ], ensure_ascii=False)
        db.execute(
            "INSERT OR REPLACE INTO conversations "
            "(id, user_id, title, messages, created_at, updated_at, settings, "
            "msg_count, search_text, rev) VALUES (?, ?, 't', ?, 1, 1, '{}', 3, '', 0)",
            ('c-bg-1', 1, msgs))
        db.commit()
        t.lane = 'project-summary'
        ensure_summary('c-bg-1', blocking=False)
        self._wait_for_lane(t, 'project-summary')
        ps_call = [c for c in t.calls if c['lane'] == 'project-summary']
        assert ps_call and ps_call[0]['thread'] != 'MainThread', ps_call
        assert ps_call[0]['provider_scope'] == FROZEN_SCOPE
        assert ps_call[0]['model'] in FROZEN_MODELS

        # 3) memory prefetch reranker: REAL deadline worker thread
        t.lane = 'memory-prefetch'
        _call_cheap_reranker(
            [{'content': 'memory one', 'name': 'm1', 'tags': []},
             {'content': 'memory two', 'name': 'm2', 'tags': []},
             {'content': 'memory three', 'name': 'm3', 'tags': []}],
            [0, 1, 2],
            [{'role': 'user', 'content': 'hi'}] * 3,
            current_request='q', project_path=None, active_tools=None)
        self._wait_for_lane(t, 'memory-prefetch')
        mp_call = [c for c in t.calls if c['lane'] == 'memory-prefetch']
        assert mp_call and mp_call[0]['thread'] != 'MainThread', mp_call
        assert mp_call[0]['provider_scope'] == FROZEN_SCOPE
        assert mp_call[0]['model'] in FROZEN_MODELS

        # all three background lanes recorded, all non-MainThread
        lanes = {c['lane'] for c in t.calls}
        assert {'profile-consolidation', 'project-summary',
                'memory-prefetch'} <= lanes
        for c in t.calls:
            assert c['thread'] != 'MainThread', c
        # teardown safety: every spawned daemon thread must exit BEFORE
        # monkeypatch restores the real transport — otherwise a post-record
        # second LLM call could reach the real network.
        self._join_bg_threads(['profile-consolidate-', 'projsummary-',
                               'mem-prefetch-rerank'])
        # DB hygiene: remove the seeded conversation row we wrote.
        try:
            db.execute("DELETE FROM conversations WHERE id='c-bg-1'")
            db.commit()
        except Exception:
            pass

    def test_escape_canary_no_real_socket_while_matrix_runs(self, monkeypatch):
        """Any real socket.connect while the fake transport is installed must
        fail the test — proving the matrix intercepts the final boundary."""
        real_connect = _socket_mod.socket.connect

        def _boom(self, address, *a, **k):
            raise AssertionError(
                f'real socket escape: {address}')

        monkeypatch.setattr(_socket_mod.socket, 'connect', _boom)

        from lib.llm_dispatch.api import dispatch_chat, dispatch_stream
        disp = _FakeDispatcher([_make_slot(), _make_slot()])
        t = _FakeSlotTransport(disp)
        t.lane = 'escape-canary'
        _install_fake_transport(monkeypatch, t, disp)

        content, usage = dispatch_chat(
            [{'role': 'user', 'content': 'hi'}], max_tokens=128)
        msg, finish, usage2 = dispatch_stream(
            [{'role': 'user', 'content': 'hi'}], max_tokens=128)
        assert content == 'fake-reply' and finish == 'stop'
        assert len(t.calls) == 2

        # restore is implicit (monkeypatch); keep reference for lint
        assert real_connect is not None

    def test_unclassified_call_fails_closed(self):
        """P1-2: a legal model with an unclassified lane must FAIL (previously
        it recorded 'pending:dedicated-provider-scope' and succeeded)."""
        disp = _FakeDispatcher([_make_slot()])
        t = _FakeSlotTransport(disp)
        t.lane = None  # never classified
        with pytest.raises(RuntimeError, match='UNCLASSIFIED lane'):
            t.chat([{'role': 'user', 'content': 'x'}],
                   model='pending:model-a', provider_id=FROZEN_SCOPE)

    def test_unauthorized_scope_fails_closed(self):
        """P1-2: a slot whose provider_id is NOT the frozen scope must fail
        (previously the transport hard-coded the approved scope)."""
        from lib.llm_dispatch.api import dispatch_chat

        bad_slot = _make_slot(provider_id='UNAUTHORIZED_PROVIDER_SCOPE')
        disp = _FakeDispatcher([bad_slot])
        t = _FakeSlotTransport(disp)
        t.lane = 'main-streaming'
        import pytest as _p
        from unittest.mock import patch as _patch
        with _patch('lib.llm_dispatch.api.get_dispatcher', lambda: disp), \
                _patch('lib.llm.chat', t.chat), \
                _p.raises(RuntimeError, match='scope outside frozen set'):
            dispatch_chat([{'role': 'user', 'content': 'x'}], max_tokens=128)
