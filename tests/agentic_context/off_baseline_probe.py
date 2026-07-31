"""Deterministic, side-effect-free TASK-001 ``off`` baseline probe.

Real production Prompt/Schema and L0-L3 paths run here.  Only their innermost
network, persistence, archive, and event leaves are replaced with deterministic
fakes.  Fixture publication is explicit, provenance-gated, and fail-closed.
"""
from __future__ import annotations

import argparse
import copy
import ctypes
import errno
import hashlib
import json
import logging
import os
import shutil
import subprocess
import stat
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

# This is the historical off-byte baseline anchor, not the commit currently
# running publication.  Requiring HEAD itself would make a publisher commit
# self-referential because the publisher first appears in this history.
BASELINE_COMMIT = 'f39cebadcc82434b5690b3a9b2a21e3b43d29734'
CAPTURE_SOURCE_PATHS = (
    'lib',
    'tests/__init__.py',
    'tests/agentic_context/off_baseline_probe.py',
)
ARTIFACT_NAMES = (
    'prompt_utf8', 'tool_schema_utf8', 'l0_output_utf8',
    'l1_output_utf8', 'l2_output_utf8', 'l3_output_utf8',
)
_ARTIFACT_FILENAMES = {name: f'{name.replace("_utf8", "")}.bin' for name in ARTIFACT_NAMES}
_FIXTURE_FILENAMES = tuple(_ARTIFACT_FILENAMES.values()) + ('manifest.json',)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_FORMAL_FIXTURE_ROOT = _PROJECT_ROOT / 'tests' / 'agentic_context' / 'fixtures' / 'off-baseline-v1'
_L2_USAGE_CONV_ID = 'conv_off_baseline_l2'
_L3_USAGE_CONV_ID = 'conv_off_baseline_l3'

# Semantic publication operations.  Darwin and Linux map the exclusive flag
# differently, but both provide an atomic no-replace and exchange primitive.
RENAME_SWAP = 0x00000002
RENAME_EXCL = 0x00000004
_LINUX_RENAME_NOREPLACE = 0x00000001
_LINUX_RENAME_EXCHANGE = 0x00000002
_DIRECTORY_OPEN_FLAGS = (
    os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
)
_FILE_OPEN_FLAGS = os.O_WRONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
_TEMP_CLEANUP_ATTEMPTS = 3
_TEMP_CLEANUP_RETRY_SECONDS = 0.01


def _fixed_datetime() -> datetime:
    return datetime(2026, 7, 29, 0, 0, 0, tzinfo=timezone.utc)


def _fixed_short_id(prefix: str = '', length: int = 8) -> str:
    return f'{prefix}{"0" * length}'


def _file_state(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        'path': str(path.relative_to(_PROJECT_ROOT)),
        'size': stat.st_size,
        'mtime_ns': stat.st_mtime_ns,
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _project_state() -> dict[str, list[dict[str, Any]]]:
    """Read-only protected project state; never open a database connection."""
    def files_under(root: Path) -> list[dict[str, Any]]:
        return ([_file_state(path) for path in sorted(root.rglob('*')) if path.is_file()]
                if root.exists() else [])

    return {
        'database': ([_file_state(_PROJECT_ROOT / 'data' / 'tofu.db')]
                     if (_PROJECT_ROOT / 'data' / 'tofu.db').exists() else []),
        'data_files': files_under(_PROJECT_ROOT / 'data'),
        'log_files': files_under(_PROJECT_ROOT / 'logs'),
        'fixture_files': files_under(_FORMAL_FIXTURE_ROOT),
    }


def _build_fixed_task() -> dict[str, Any]:
    return {
        'taskId': 'task_baseline_v1_00000001', 'conversationId': 'conv_baseline_v1_fixture',
        'model': 'gpt-4o-mini', 'temperature': 0.7, 'maxTokens': 4096,
        'userId': 'user_baseline', 'projectPath': None, 'projectEnabled': False,
        'memoryEnabled': False, 'searchEnabled': False, 'swarmEnabled': False,
        'toolsEnabled': True,
        'messages': [
            {'role': 'user', 'content': 'Please review the code in review_target.py'},
            {'role': 'assistant', 'content': 'I will review the file.'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': 'call_0000000000000001', 'type': 'function',
                'function': {'name': 'read_files', 'arguments': '{"paths":["review_target.py"]}'},
            }]},
            {'role': 'tool', 'tool_call_id': 'call_0000000000000001',
             'content': 'def process(data):\n    return data * 2\n'},
            {'role': 'assistant', 'content': 'Found potential issue: missing input validation.'},
            {'role': 'user', 'content': 'Can you check for edge cases?'},
            {'role': 'assistant', 'content': 'Checking edge cases now.'},
        ],
    }


class _ProbeSandbox:
    """Temporary runtime roots plus fakes at the true production leaves."""

    def __init__(self) -> None:
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._stack: ExitStack | None = None
        self._usage_module: Any | None = None
        self.evidence: dict[str, Any] = {
            'archive_calls_intercepted': 0, 'archive_db_writes': 0,
            'event_calls_intercepted': 0, 'event_external_persist': 0,
            'l0_persist_calls_intercepted': 0, 'l0_file_writes': 0,
            'dispatch_chat_calls': 0,
            'dispatch_stream_calls': 0, 'dispatch_calls': [],
            'usage_tallies': {},
            'network_transport_calls': {
                'httpx_client_send': 0, 'httpx_async_client_send': 0,
                'requests_session_send': 0,
            },
        }

    @staticmethod
    def _snapshot_database_state(module: Any) -> dict[str, Any]:
        return {
            '_BACKEND': module._BACKEND, 'DB_PATH': module.DB_PATH,
            'db_available': module.db_available, 'pg_available': module.pg_available,
        }

    @staticmethod
    def _restore_usage_state(module: Any, snapshot: dict[str, Any]) -> None:
        with module._lock:
            module._usage.clear()
            module._usage.update(copy.deepcopy(snapshot))

    @staticmethod
    def _cleanup_temp_directory(temp_dir: tempfile.TemporaryDirectory[str],
                                evidence: dict[str, Any]) -> None:
        path = Path(temp_dir.name)
        cleanup_error: OSError | None = None
        try:
            for attempt in range(_TEMP_CLEANUP_ATTEMPTS):
                try:
                    temp_dir.cleanup()
                    break
                except OSError as error:
                    cleanup_error = error
                    if not path.exists() or attempt == _TEMP_CLEANUP_ATTEMPTS - 1:
                        break
                    # SQLite may unlink WAL sidecars immediately after the last
                    # connection closes. Retry only this owned temporary root.
                    time.sleep(_TEMP_CLEANUP_RETRY_SECONDS)
        finally:
            evidence['temporary_directory_removed'] = not path.exists()
        if path.exists():
            raise RuntimeError(f'probe temporary directory retained at {path}') from cleanup_error

    @staticmethod
    def _raise_after_rollback(setup_error: BaseException,
                              cleanup_error: BaseException) -> None:
        note = f'probe setup rollback also failed: {cleanup_error!r}'
        if hasattr(setup_error, 'add_note'):
            setup_error.add_note(note)
        raise setup_error from cleanup_error

    def __enter__(self) -> '_ProbeSandbox':
        stack = ExitStack()
        temp_dir = tempfile.TemporaryDirectory(prefix='tofu-off-baseline-')
        self._tmp = temp_dir
        stack.callback(self._cleanup_temp_directory, temp_dir, self.evidence)
        try:
            root = Path(temp_dir.name)
            runtime_root, db_path = root / 'runtime', root / 'runtime' / 'data' / 'probe.db'
            self.evidence['project_state_before'] = _project_state()
            stack.enter_context(patch.dict(os.environ, {
                'TOFU_DATA_DIR': str(runtime_root), 'TOFU_DB_BACKEND': 'sqlite',
                'TOFU_DB_PATH': str(db_path), 'TOFU_MLOCK': '0',
                'TOFU_DISABLE_SCHEDULER': '1', 'TRADING_ENABLED': '0',
            }, clear=False))
            # Install before production imports so a pytest-preloaded logger cannot append.
            stack.enter_context(patch.object(logging.Logger, '_log', lambda *args, **kwargs: None))

            def fail_transport(counter_key: str):
                def _fail(*args, **kwargs):
                    self.evidence['network_transport_calls'][counter_key] += 1
                    raise AssertionError(f'network transport reached: {counter_key}')
                return _fail

            stack.enter_context(patch('httpx.Client.send', side_effect=fail_transport('httpx_client_send')))
            stack.enter_context(patch('httpx.AsyncClient.send', side_effect=fail_transport('httpx_async_client_send')))
            stack.enter_context(patch('requests.Session.send', side_effect=fail_transport('requests_session_send')))

            import lib.log as tofu_log
            stack.enter_context(patch.object(tofu_log, 'audit_log', side_effect=lambda *args, **kwargs: None))
            from lib.database import _core as database_core
            db_snapshot = copy.deepcopy(self._snapshot_database_state(database_core))
            stack.callback(database_core.restore_db_state, copy.deepcopy(db_snapshot))
            database_core.reset_sqlite_for_tests(str(db_path))

            from lib.tasks_pkg.compaction import _budget as budget
            from lib.tasks_pkg.compaction import _layer2 as layer2_facade
            from lib.tasks_pkg.compaction._layer2 import _compact as layer2_compact
            from lib.tasks_pkg.compaction import _reactive as reactive
            from lib.tasks_pkg import manager
            from lib.tasks_pkg.compaction import _compaction_usage as compaction_usage
            import lib.llm_dispatch as llm_dispatch
            from lib.tasks_pkg.compaction._layer2._prompt import _SUMMARY_SYSTEM_PROMPT

            self._usage_module = compaction_usage
            with compaction_usage._lock:
                usage_snapshot = copy.deepcopy(compaction_usage._usage)
            stack.callback(self._restore_usage_state, compaction_usage, usage_snapshot)
            compaction_usage.reset_compaction_usage(_L2_USAGE_CONV_ID)
            compaction_usage.reset_compaction_usage(_L3_USAGE_CONV_ID)

            def fake_persist(content: str, tool_name: str, tool_use_id: str = '', conv_id: str = '') -> str:
                self.evidence['l0_persist_calls_intercepted'] += 1
                digest = hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]
                return (f'[Persisted to: probe://{tool_name}/{tool_use_id or "none"}]\n'
                        f'Output too large ({len(content)} chars, sha256={digest}).\n'
                        'Use read_files to access the full content if needed.\n')

            def fake_archive(*args, **kwargs) -> int:
                self.evidence['archive_calls_intercepted'] += 1
                return self.evidence['archive_calls_intercepted']

            def fake_append_event(*args, **kwargs) -> None:
                self.evidence['event_calls_intercepted'] += 1

            def fake_dispatch_chat(messages, **kwargs):
                self.evidence['dispatch_chat_calls'] += 1
                user_content = messages[1].get('content', '') if len(messages) > 1 else ''
                self.evidence['dispatch_calls'].append({
                    'system_prompt_is_real': bool(messages) and messages[0].get('content') == _SUMMARY_SYSTEM_PROMPT,
                    'has_formatted_history': ('## Conversation History to Compress' in user_content
                                              and '## Current User Query' in user_content),
                    'capability': kwargs.get('capability'),
                })
                return ('  <analysis>private reasoning</analysis>\n deterministic summary \n', {
                    'prompt_tokens': 101, 'completion_tokens': 17, 'total_tokens': 118,
                    'input_tokens': 101, 'output_tokens': 17,
                })

            def fail_dispatch_stream(*args, **kwargs):
                self.evidence['dispatch_stream_calls'] += 1
                raise AssertionError('summary probe must use non-streaming dispatch_chat')

            stack.enter_context(patch.object(budget, '_persist_to_disk', side_effect=fake_persist))
            stack.enter_context(patch.object(layer2_facade, '_archive_transcript', side_effect=fake_archive))
            stack.enter_context(patch.object(layer2_compact, '_archive_transcript', side_effect=fake_archive))
            stack.enter_context(patch.object(reactive, '_archive_transcript', side_effect=fake_archive))
            stack.enter_context(patch.object(manager, 'append_event', side_effect=fake_append_event))
            stack.enter_context(patch.object(llm_dispatch, 'dispatch_chat', side_effect=fake_dispatch_chat))
            stack.enter_context(patch.object(llm_dispatch, 'dispatch_stream', side_effect=fail_dispatch_stream))
        except BaseException as setup_error:
            try:
                stack.close()
            except BaseException as cleanup_error:
                self._raise_after_rollback(setup_error, cleanup_error)
            raise
        self._stack = stack.pop_all()
        return self

    def collect_usage_tallies(self) -> None:
        """Record real summary usage before restoring the probe-owned state."""
        assert self._usage_module is not None
        self.evidence['usage_tallies'] = {
            'l2': self._usage_module.get_compaction_usage(_L2_USAGE_CONV_ID),
            'l3': self._usage_module.get_compaction_usage(_L3_USAGE_CONV_ID),
        }

    def __exit__(self, exc_type, exc, tb) -> bool:
        assert self._stack is not None
        stack, self._stack = self._stack, None
        cleanup_error: BaseException | None = None
        try:
            stack.close()
        except BaseException as error:
            cleanup_error = error
        try:
            self.evidence['project_state_after'] = _project_state()
            self.evidence['project_files_unchanged'] = (
                self.evidence.get('project_state_before') == self.evidence['project_state_after'])
        except BaseException as state_error:
            if cleanup_error is None:
                cleanup_error = state_error
            elif hasattr(cleanup_error, 'add_note'):
                cleanup_error.add_note(f'project-state check also failed: {state_error!r}')
        if cleanup_error is not None:
            if exc is not None:
                if hasattr(exc, 'add_note'):
                    exc.add_note(f'probe cleanup also failed: {cleanup_error!r}')
                return False
            raise cleanup_error
        return False


def _large_tool_history(prefix: str, count: int, lines_per_result: int,
                        *, json_content: bool = False) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{'role': 'user', 'content': f'Analyze {prefix} history.'}]
    for index in range(count):
        call_id = f'call_{prefix}_{index:05d}'
        content = ('{"data":[' + ','.join(
            f'{{"id":{item},"value":"{"X" * 200}"}}' for item in range(100)) + ']}'
            if json_content else f'def {prefix}_function_{index}():\n' + ('    pass\n' * lines_per_result))
        messages.extend([
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': call_id, 'type': 'function',
                'function': {'name': 'read_files', 'arguments': f'{{"paths":["{prefix}_{index}.py"]}}'},
            }]},
            {'role': 'tool', 'tool_call_id': call_id, 'name': 'read_files', 'content': content},
            {'role': 'assistant', 'content': f'Analyzed {prefix}_{index}.'},
        ])
    return messages


def _capture_artifacts() -> dict[str, bytes]:
    task = _build_fixed_task()
    messages_for_injection = copy.deepcopy(task['messages'])
    with patch('lib.tasks_pkg.system_prompt_cc._environment.datetime') as mock_datetime:
        mock_datetime.now.return_value = _fixed_datetime()
        mock_datetime.utcnow.return_value = _fixed_datetime()
        from lib.tasks_pkg.system_context import _inject_system_contexts
        _inject_system_contexts(messages_for_injection, project_path=None, project_enabled=False,
                                memory_enabled=False, search_enabled=False, swarm_enabled=False,
                                has_real_tools=True, conv_id=task['conversationId'], task=task,
                                model=task['model'])

    from lib.tasks_pkg.model_config import _assemble_tool_list
    tool_list, _, _ = _assemble_tool_list(
        cfg=task, project_path='', project_enabled=False, task_id=task['taskId'], search_mode='web',
        search_enabled=False, fetch_enabled=False, code_exec_enabled=True, browser_enabled=False,
        desktop_enabled=False, swarm_enabled=False, image_gen_enabled=False, human_guidance_enabled=False,
        scheduler_enabled=False, messages=messages_for_injection, conv_id=task['conversationId'])
    from lib.llm.body import build_body
    body = build_body(messages=messages_for_injection, model=task['model'],
                      temperature=task['temperature'], max_tokens=task['maxTokens'],
                      tools=tool_list, stream=False)
    prompt_utf8 = json.dumps(body['messages'], ensure_ascii=False, sort_keys=False).encode('utf-8')
    tool_schema_utf8 = json.dumps(body.get('tools') or [], ensure_ascii=False, sort_keys=False).encode('utf-8')

    from lib.tasks_pkg.compaction import _budget as budget
    budget_limit, hard_limit = (budget.TOOL_RESULT_MAX_CHARS.get('bash', budget._DEFAULT_TOOL_RESULT_MAX),
                                budget._SINGLE_RESULT_HARD_CEILING_CHARS)
    l0_results = []
    for case_name, tool_name, original in (
        ('small', 'bash', 'small result\n'), ('over_budget', 'bash', 'B' * (budget_limit + 1)),
        ('hard_ceiling', 'read_files', 'H' * (hard_limit + 1)),
    ):
        budgeted = budget.budget_tool_result(tool_name, original, f'tc_l0_{case_name}', '')
        output = budget.clamp_tool_result_text(tool_name, budgeted, f'tc_l0_{case_name}', '')
        l0_results.append({'case': case_name, 'tool_name': tool_name, 'original': original,
                           'original_len': len(original),
                           'budget_limit': budget.TOOL_RESULT_MAX_CHARS.get(tool_name, budget._DEFAULT_TOOL_RESULT_MAX),
                           'budgeted_len': len(budgeted), 'output': output, 'output_len': len(output)})
    l0_output_utf8 = json.dumps(l0_results, ensure_ascii=False, sort_keys=False).encode('utf-8')

    import lib.tasks_pkg.compaction as compaction
    from lib.tasks_pkg.compaction._layer1 import micro_compact
    l1_messages: list[dict[str, Any]] = [{'role': 'user', 'content': 'Inspect all tool results.'}]
    original_tool_contents: dict[str, str] = {}
    for index in range(compaction.MICRO_HOT_TAIL + 2):
        call_id = f'call_l1_{index:05d}'
        content = f'L1-{index:05d}: ' + ('X' * (compaction.MICRO_COMPACT_THRESHOLD + 1))
        original_tool_contents[call_id] = content
        l1_messages.extend([
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': call_id, 'type': 'function',
                'function': {'name': 'bash', 'arguments': '{"command":"echo baseline"}'},
            }]},
            {'role': 'tool', 'tool_call_id': call_id, 'name': 'bash', 'content': content},
        ])
    tokens_saved = micro_compact(l1_messages, conv_id='', task=None)
    paired_call_ids = {call['id'] for message in l1_messages if message.get('role') == 'assistant'
                       for call in message.get('tool_calls', [])}
    result_call_ids = {message.get('tool_call_id') for message in l1_messages if message.get('role') == 'tool'}
    l1_output_utf8 = json.dumps({
        'tokens_saved': tokens_saved, 'messages': l1_messages, 'message_count': len(l1_messages),
        'hot_tail_call_ids': [f'call_l1_{i:05d}' for i in range(2, compaction.MICRO_HOT_TAIL + 2)],
        'original_tool_contents': original_tool_contents, 'pairing_valid': paired_call_ids == result_call_ids,
    }, ensure_ascii=False, sort_keys=False).encode('utf-8')

    from lib.tasks_pkg.compaction._layer2._compact import force_compact_if_needed
    from lib.tasks_pkg.compaction._reactive import reactive_compact
    with patch('lib.tasks_pkg.compaction._layer2._compact.short_id', side_effect=_fixed_short_id):
        l2_messages = _large_tool_history('l2', 20, 100)
        l2_compacted = force_compact_if_needed(
            l2_messages, task={'id': 'task_l2_baseline', 'convId': _L2_USAGE_CONV_ID}, force=True)
        l3_messages = _large_tool_history('l3', 15, 200, json_content=True)
        l3_compacted = reactive_compact(l3_messages, task={'id': 'task_l3_baseline', 'convId': _L3_USAGE_CONV_ID},
                                        error_text='prompt is too long: 150000 > 128000')
    l2_output_utf8 = json.dumps({'compacted': l2_compacted, 'messages': l2_messages,
                                 'message_count': len(l2_messages)}, ensure_ascii=False,
                                sort_keys=False).encode('utf-8')
    l3_output_utf8 = json.dumps({'compacted': l3_compacted, 'messages': l3_messages,
                                 'message_count': len(l3_messages)}, ensure_ascii=False,
                                sort_keys=False).encode('utf-8')
    return dict(zip(ARTIFACT_NAMES, (prompt_utf8, tool_schema_utf8, l0_output_utf8,
                                     l1_output_utf8, l2_output_utf8, l3_output_utf8), strict=True))


def capture_baseline_with_evidence() -> tuple[dict[str, bytes], dict[str, Any]]:
    """Capture six artifacts while proving real external side effects are blocked."""
    with _ProbeSandbox() as sandbox:
        artifacts = _capture_artifacts()
        sandbox.collect_usage_tallies()
    assert tuple(artifacts) == ARTIFACT_NAMES
    assert all(value == 0 for value in sandbox.evidence['network_transport_calls'].values())
    assert sandbox.evidence['archive_db_writes'] == sandbox.evidence['event_external_persist'] == 0
    assert sandbox.evidence['l0_file_writes'] == 0
    assert sandbox.evidence['project_files_unchanged'], json.dumps({
        'before': sandbox.evidence['project_state_before'], 'after': sandbox.evidence['project_state_after'],
    }, ensure_ascii=False, sort_keys=True)
    assert sandbox.evidence['temporary_directory_removed']
    return artifacts, sandbox.evidence


def capture_baseline() -> dict[str, bytes]:
    """Artifact-only entry point used by freshness and determinism tests."""
    return capture_baseline_with_evidence()[0]


def _git(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(['git', *args], cwd=_PROJECT_ROOT, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as exc:
        raise RuntimeError(f'baseline provenance git invocation failed: {exc}') from exc


def _is_git_object_id(value: str) -> bool:
    return len(value) in (40, 64) and all(char in '0123456789abcdef' for char in value)


def _git_object_id(revision: str, *, label: str) -> str:
    result = _git(['rev-parse', revision])
    if result.returncode != 0:
        raise RuntimeError(f'baseline provenance cannot resolve {label}: {result.stderr.strip()}')
    object_id = result.stdout.strip()
    if not _is_git_object_id(object_id):
        raise RuntimeError(f'baseline provenance returned invalid {label}: {object_id!r}')
    return object_id


def _verified_baseline_commit() -> str:
    """Prove a clean descendant checkout before capture or publication."""
    ancestor = _git(['merge-base', '--is-ancestor', BASELINE_COMMIT, 'HEAD'])
    if ancestor.returncode == 1:
        raise RuntimeError(
            f'baseline provenance HEAD does not contain frozen anchor {BASELINE_COMMIT}')
    if ancestor.returncode != 0:
        raise RuntimeError(
            f'baseline provenance cannot verify baseline ancestry: {ancestor.stderr.strip()}')
    for args, label in (
        (['diff', '--quiet', '--', *CAPTURE_SOURCE_PATHS], 'tracked capture-source diff'),
        (['diff', '--cached', '--quiet', '--', *CAPTURE_SOURCE_PATHS], 'staged capture-source diff'),
    ):
        result = _git(args)
        if result.returncode == 1:
            raise RuntimeError(f'baseline provenance rejected {label}')
        if result.returncode != 0:
            raise RuntimeError(f'baseline provenance cannot inspect {label}: {result.stderr.strip()}')
    status = _git([
        'status', '--porcelain=v1', '-z', '--untracked-files=all', '--', *CAPTURE_SOURCE_PATHS,
    ])
    if status.returncode != 0:
        raise RuntimeError(
            'baseline provenance cannot inspect untracked capture-source drift: '
            f'{status.stderr.strip()}')
    records = [record for record in status.stdout.split('\0') if record]
    if records:
        if any(record.startswith('?? ') for record in records):
            raise RuntimeError('baseline provenance rejected untracked capture-source drift')
        raise RuntimeError('baseline provenance rejected capture-source status drift')
    return BASELINE_COMMIT


def _capture_provenance() -> dict[str, str]:
    """Return committed identities for every source surface used by capture."""
    return {
        'source_baseline_commit': _verified_baseline_commit(),
        'lib_tree': _git_object_id('HEAD:lib', label='capture input lib tree'),
        'probe_blob': _git_object_id(
            'HEAD:tests/agentic_context/off_baseline_probe.py',
            label='capture input probe blob',
        ),
        'tests_package_blob': _git_object_id(
            'HEAD:tests/__init__.py',
            label='capture input tests package blob',
        ),
    }


def compute_manifest(artifacts: dict[str, bytes], *, provenance: dict[str, str] | None = None) -> dict[str, Any]:
    provenance = _capture_provenance() if provenance is None else provenance
    expected_provenance = {
        'source_baseline_commit', 'lib_tree', 'probe_blob', 'tests_package_blob',
    }
    if set(provenance) != expected_provenance or not all(
            _is_git_object_id(value) for value in provenance.values()):
        raise RuntimeError('baseline provenance capture input identity is invalid')
    if tuple(artifacts) != ARTIFACT_NAMES:
        raise ValueError('artifact set/order does not match TASK-001 contract')
    return {
        'fixture_version': 'off-baseline-v1',
        'source_baseline_commit': provenance['source_baseline_commit'],
        'capture_input': {
            'lib_tree': provenance['lib_tree'],
            'probe_blob': provenance['probe_blob'],
            'tests_package_blob': provenance['tests_package_blob'],
        },
        'captured_at': _fixed_datetime().isoformat().replace('+00:00', 'Z'),
        'artifacts': {name: {'filename': _ARTIFACT_FILENAMES[name], 'byte_length': len(content),
                             'sha256': hashlib.sha256(content).hexdigest()}
                      for name, content in artifacts.items()},
    }


def _validate_staged_fixtures(staged_dir: Path, evidence: dict[str, Any]) -> None:
    if set(path.name for path in staged_dir.iterdir()) != set(_FIXTURE_FILENAMES):
        raise RuntimeError('staged fixture set is incomplete or contains unexpected files')
    manifest = json.loads((staged_dir / 'manifest.json').read_text(encoding='utf-8'))
    if set(manifest.get('artifacts', {})) != set(ARTIFACT_NAMES):
        raise RuntimeError('staged manifest artifact set is invalid')
    for name, meta in manifest['artifacts'].items():
        content = (staged_dir / meta['filename']).read_bytes()
        if len(content) != meta['byte_length'] or hashlib.sha256(content).hexdigest() != meta['sha256']:
            raise RuntimeError(f'staged fixture manifest mismatch: {name}')
    required_zero = ('archive_db_writes', 'event_external_persist', 'l0_file_writes')
    if any(evidence[key] != 0 for key in required_zero) or any(evidence['network_transport_calls'].values()):
        raise RuntimeError('probe side-effect evidence rejected fixture publication')
    if not evidence['project_files_unchanged'] or not evidence['temporary_directory_removed']:
        raise RuntimeError('probe filesystem isolation evidence rejected fixture publication')


def _validate_staged_capture_provenance(staged_dir: Path, provenance: dict[str, str]) -> None:
    """Require the staged manifest to attest to the exact captured source state."""
    manifest = json.loads((staged_dir / 'manifest.json').read_text(encoding='utf-8'))
    expected_capture_input = {
        'lib_tree': provenance['lib_tree'],
        'probe_blob': provenance['probe_blob'],
        'tests_package_blob': provenance['tests_package_blob'],
    }
    if (manifest.get('source_baseline_commit') != provenance['source_baseline_commit']
            or manifest.get('capture_input') != expected_capture_input):
        raise RuntimeError('staged fixture manifest capture provenance mismatch')


class FixturePublicationConflict(RuntimeError):
    """A publication path changed ownership while this transaction was active."""


class FixtureCleanupRetained(RuntimeError):
    """Directory contents were cleared but its top-level path was retained."""

    def __init__(self, message: str, *, retained_path: Path) -> None:
        super().__init__(message)
        self.retained_path = retained_path.resolve()


class FixturePublicationCommittedConflict(FixturePublicationConflict):
    """A force publication committed before a cleanup ownership conflict."""

    def __init__(self, message: str, *, target_identity_changed: bool = False) -> None:
        super().__init__(message)
        self.target_identity_changed = target_identity_changed


class FixturePublicationCommittedError(RuntimeError):
    """A force publication committed before a non-conflict cleanup failure."""


def _path_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _fd_identity(directory_fd: int) -> tuple[int, int, int]:
    info = os.fstat(directory_fd)
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _identity_at(directory_fd: int, name: str) -> tuple[int, int, int] | None:
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _restore_unexpected_claim(directory_fd: int, claim_name: str, original_name: str,
                              actual_identity: tuple[int, int, int], *, label: str,
                              display_path: Path) -> None:
    """Restore a replacement atomically when a claim moved the wrong inode."""
    if _identity_at(directory_fd, claim_name) != actual_identity:
        raise FixturePublicationConflict(
            f'{label} child cleanup conflict; retained replacement at {display_path / claim_name}')
    try:
        _renameatx_np(directory_fd, claim_name, directory_fd, original_name, RENAME_EXCL)
    except BaseException as error:
        raise FixturePublicationConflict(
            f'{label} child cleanup conflict; retained replacement at {display_path / original_name} '
            f'and claim at {display_path / claim_name}') from error
    if _identity_at(directory_fd, original_name) != actual_identity:
        raise FixturePublicationConflict(
            f'{label} child cleanup conflict; rollback identity mismatch at '
            f'{display_path / original_name}')


def _claim_child(directory_fd: int, name: str, *, label: str,
                 display_path: Path) -> tuple[str, tuple[int, int, int]] | None:
    """Atomically move one child into an opaque name before any recursive work."""
    expected_identity = _identity_at(directory_fd, name)
    if expected_identity is None:
        return None
    for _attempt in range(3):
        claim_name = f'.tofu-cleanup-{uuid.uuid4().hex}'
        try:
            _renameatx_np(directory_fd, name, directory_fd, claim_name, RENAME_EXCL)
        except FileNotFoundError:
            return None
        except FileExistsError:
            continue
        actual_identity = _identity_at(directory_fd, claim_name)
        if actual_identity != expected_identity:
            if actual_identity is None:
                raise FixturePublicationConflict(
                    f'{label} child cleanup conflict; claim disappeared at {display_path / claim_name}')
            _restore_unexpected_claim(
                directory_fd, claim_name, name, actual_identity,
                label=label, display_path=display_path,
            )
            raise FixturePublicationConflict(
                f'{label} child cleanup conflict; retained replacement at {display_path / name} '
                f'(expected={expected_identity!r}, actual={actual_identity!r})')
        return claim_name, expected_identity
    raise FixturePublicationConflict(
        f'{label} child cleanup claim collision; retained directory at {display_path}')


def _truncate_claimed_file(directory_fd: int, claim_name: str, original_name: str,
                           expected_identity: tuple[int, int, int], *, label: str,
                           display_path: Path) -> None:
    """Clear a claimed regular file through its FD, never through a pathname."""
    try:
        file_fd = os.open(claim_name, _FILE_OPEN_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError as error:
        raise FixturePublicationConflict(
            f'{label} child cleanup conflict; claim disappeared at {display_path / claim_name}') from error
    try:
        info = os.fstat(file_fd)
        actual_identity = info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)
        if actual_identity == expected_identity:
            if info.st_nlink != 1:
                raise FixturePublicationConflict(
                    f'{label} child cleanup conflict; retained hard-linked regular file at '
                    f'{display_path / claim_name}')
            os.ftruncate(file_fd, 0)
            return
    finally:
        os.close(file_fd)
    _restore_unexpected_claim(
        directory_fd, claim_name, original_name, actual_identity,
        label=label, display_path=display_path,
    )
    raise FixturePublicationConflict(
        f'{label} child cleanup conflict; retained replacement at {display_path / original_name} '
        f'(expected={expected_identity!r}, actual={actual_identity!r})')


def _clear_claimed_directory_fd(directory_fd: int, display_path: Path, *, label: str) -> None:
    """Clear claimed contents while retaining every terminal pathname safely.

    Each child is atomically moved to an opaque sibling before recursion.  A
    terminal unlink/rmdir cannot be tied to an inode on POSIX, so claimed names
    remain as empty directory/file quarantines instead of risking a replacement
    path.  Symlinks and special files are never followed.
    """
    with os.scandir(directory_fd) as entries:
        names = [entry.name for entry in entries]
    for name in names:
        claimed = _claim_child(directory_fd, name, label=label, display_path=display_path)
        if claimed is None:
            continue
        claim_name, expected_identity = claimed
        mode = expected_identity[2]
        if mode == stat.S_IFDIR:
            try:
                child_fd = os.open(claim_name, _DIRECTORY_OPEN_FLAGS, dir_fd=directory_fd)
            except FileNotFoundError as error:
                raise FixturePublicationConflict(
                    f'{label} child cleanup conflict; claim disappeared at '
                    f'{display_path / claim_name}') from error
            try:
                actual_identity = _fd_identity(child_fd)
                if actual_identity != expected_identity:
                    pass
                else:
                    _clear_claimed_directory_fd(
                        child_fd, display_path / claim_name, label=label)
            finally:
                os.close(child_fd)
            if actual_identity != expected_identity:
                _restore_unexpected_claim(
                    directory_fd, claim_name, name, actual_identity,
                    label=label, display_path=display_path,
                )
                raise FixturePublicationConflict(
                    f'{label} child cleanup conflict; retained replacement at '
                    f'{display_path / name}')
        elif mode == stat.S_IFREG:
            _truncate_claimed_file(
                directory_fd, claim_name, name, expected_identity,
                label=label, display_path=display_path,
            )


def _remove_claimed_directory(path: Path, expected_identity: tuple[int, int, int], *, label: str) -> None:
    """Clear an identity-bound tree and classify its retained top-level path."""
    directory_fd = os.open(path, _DIRECTORY_OPEN_FLAGS)
    try:
        opened_identity = _fd_identity(directory_fd)
        if opened_identity != expected_identity:
            raise FixturePublicationConflict(
                f'{label} cleanup conflict; retained replacement at {path} '
                f'(expected={expected_identity!r}, actual={opened_identity!r})')
        _clear_claimed_directory_fd(directory_fd, path, label=label)
    finally:
        os.close(directory_fd)
    retained_identity = _path_identity(path)
    if retained_identity != expected_identity:
        raise FixturePublicationConflict(
            f'{label} cleanup conflict; retained replacement at {path} '
            f'(expected={expected_identity!r}, actual={retained_identity!r})')
    raise FixtureCleanupRetained(
        f'{label} cleanup retained cleared quarantine at {path}; '
        'no identity-bound terminal removal is available',
        retained_path=path,
    )


def _cleanup_owned_directory(path: Path, expected_identity: tuple[int, int, int], *, label: str) -> None:
    """Quarantine and clear an owned tree without terminal pathname deletion.

    ``renamex_np(RENAME_EXCL)`` claims the directory into a fresh sibling before
    recursive removal.  If a concurrent writer replaced ``path`` after the
    identity check, the candidate is restored to its original name and cleanup
    fails closed.  After identity-bound content clearing, terminal names remain
    as quarantines because neither Darwin nor Linux offers inode-bound removal.
    """
    actual_identity = _path_identity(path)
    if actual_identity != expected_identity:
        raise FixturePublicationConflict(
            f'{label} identity mismatch; retained directory at {path} '
            f'(expected={expected_identity!r}, actual={actual_identity!r})')

    quarantine = path.parent / f'.{path.name}.cleanup-{uuid.uuid4().hex}'

    try:
        _renamex_np(path, quarantine, RENAME_EXCL)
    except BaseException as claim_error:
        # The directory remains at its original path when the atomic claim fails.
        raise RuntimeError(f'{label} cleanup claim failed; retained directory at {path}: {claim_error}') from claim_error

    claimed_identity = _path_identity(quarantine)
    if claimed_identity != expected_identity:
        # The atomic no-replace claim moved a concurrent replacement into
        # quarantine.  Restore it only if its original path is still vacant.
        try:
            _renamex_np(quarantine, path, RENAME_EXCL)
            if _path_identity(path) != claimed_identity:
                raise FixturePublicationConflict(
                    f'{label} cleanup rollback identity mismatch; retained replacement at {path}')
        except BaseException as rollback_error:
            raise FixturePublicationConflict(
                f'{label} cleanup conflict; retained replacement at {path} and '
                f'quarantine at {quarantine}') from rollback_error
        raise FixturePublicationConflict(
            f'{label} cleanup conflict; retained replacement at {path} '
            f'(expected={expected_identity!r}, actual={claimed_identity!r})')

    try:
        # Recursive deletion is anchored to the opened, atomically claimed
        # sibling, never the caller-visible path another writer can replace.
        _remove_claimed_directory(quarantine, expected_identity, label=label)
    except (FixtureCleanupRetained, FixturePublicationConflict):
        # The contents are safely gone, or another owner now controls the
        # pathname.  Do not roll anything back or touch either pathname.
        raise
    except BaseException as cleanup_error:
        try:
            if _path_identity(quarantine) != expected_identity:
                raise FixturePublicationConflict(
                    f'{label} cleanup rollback identity mismatch at {quarantine}')
            _renamex_np(quarantine, path, RENAME_EXCL)
            if _path_identity(path) != expected_identity:
                raise FixturePublicationConflict(
                    f'{label} cleanup rollback result mismatch; retained directory at {path}')
        except BaseException as rollback_error:
            raise RuntimeError(
                f'{label} cleanup failed; retained directory at {path} and '
                f'quarantine at {quarantine}: {cleanup_error}') from rollback_error
        raise RuntimeError(f'{label} cleanup failed; retained directory at {path}: {cleanup_error}') from cleanup_error


def _raise_after_staging_cleanup(primary_error: BaseException, staged_dir: Path,
                                 staging_identity: tuple[int, int, int]) -> None:
    try:
        _cleanup_owned_directory(staged_dir, staging_identity, label='staging')
    except BaseException as cleanup_error:
        if hasattr(primary_error, 'add_note'):
            primary_error.add_note(f'staging cleanup also failed: {cleanup_error!r}')
        raise primary_error from cleanup_error
    raise primary_error


def _renameatx_np(source_fd: int, source_name: str, target_fd: int, target_name: str,
                  flags: int) -> None:
    """Run the platform's atomic no-replace/exchange primitive relative to directory FDs."""
    if flags not in (RENAME_SWAP, RENAME_EXCL):
        raise ValueError(f'unsupported atomic rename flags: {flags!r}')
    if not source_name or not target_name or '/' in source_name or '/' in target_name:
        raise ValueError('atomic rename names must be single directory entries')
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        native_flags = flags
        try:
            rename = libc.renameatx_np
        except AttributeError as error:
            raise OSError(errno.ENOTSUP, 'atomic directory rename is unavailable') from error
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    elif sys.platform.startswith('linux'):
        native_flags = _LINUX_RENAME_EXCHANGE if flags == RENAME_SWAP else _LINUX_RENAME_NOREPLACE
        try:
            rename = libc.renameat2
        except AttributeError as error:
            raise OSError(errno.ENOTSUP, 'atomic directory rename is unavailable') from error
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    else:
        raise OSError(errno.ENOTSUP, 'atomic directory rename is unavailable')
    rename.restype = ctypes.c_int
    if rename(source_fd, os.fsencode(source_name), target_fd, os.fsencode(target_name), native_flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target_name)


def _renamex_np(source: Path, target: Path, flags: int) -> None:
    """Atomically rename sibling paths through directory FDs on macOS or Linux."""
    source_parent_fd = os.open(source.parent, _DIRECTORY_OPEN_FLAGS)
    try:
        target_parent_fd = os.open(target.parent, _DIRECTORY_OPEN_FLAGS)
        try:
            _renameatx_np(source_parent_fd, source.name, target_parent_fd, target.name, flags)
        finally:
            os.close(target_parent_fd)
    finally:
        os.close(source_parent_fd)


def _publish_no_force(staged_dir: Path, target: Path) -> None:
    """Atomically publish a complete sibling directory without replacement."""
    _renamex_np(staged_dir, target, RENAME_EXCL)


def _publish_force_swap(staged_dir: Path, target: Path,
                        staging_identity: tuple[int, int, int],
                        original_target_identity: tuple[int, int, int]) -> Path | None:
    """Exchange directories and only remove the target owned at transaction start."""
    _renamex_np(staged_dir, target, RENAME_SWAP)
    if _path_identity(target) != staging_identity:
        raise FixturePublicationCommittedConflict(
            f'force swap published new fixture but concurrent target change at {target}; '
            f'retained directory at {staged_dir}',
            target_identity_changed=True,
        )
    try:
        _cleanup_owned_directory(staged_dir, original_target_identity, label='force old target')
    except FixtureCleanupRetained as retained:
        return retained.retained_path
    except FixturePublicationConflict as conflict:
        raise FixturePublicationCommittedConflict(
            f'force swap published new fixture but concurrent target change cleanup conflict '
            f'at {staged_dir}: {conflict}') from conflict
    except BaseException as cleanup_error:
        raise FixturePublicationCommittedError(
            f'force swap published new fixture but cleanup failed at {staged_dir}: {cleanup_error}') from cleanup_error
    return None


def _write_staged_fixtures(staged_dir: Path, artifacts: dict[str, bytes],
                           manifest: dict[str, Any]) -> None:
    for name, content in artifacts.items():
        (staged_dir / _ARTIFACT_FILENAMES[name]).write_bytes(content)
    (staged_dir / 'manifest.json').write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def save_fixtures(output_dir: str | Path, *, force: bool = False) -> dict[str, Any]:
    """Atomically publish validated fixtures; never overwrite without ``force``."""
    target = Path(output_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    original_target_identity = _path_identity(target)
    target_existed_at_entry = original_target_identity is not None
    if target_existed_at_entry and original_target_identity[2] != stat.S_IFDIR:
        raise NotADirectoryError(target)
    if not force and target_existed_at_entry:
        raise FileExistsError(f'refusing to publish into existing fixture target: {target}')

    # Snapshot committed inputs before capture, then require the same identities
    # both immediately after capture and immediately before publication.
    initial_provenance = _capture_provenance()
    artifacts, captured_evidence = capture_baseline_with_evidence()
    evidence = dict(captured_evidence)
    evidence['retained_quarantine_paths'] = []
    post_capture_provenance = _capture_provenance()
    if post_capture_provenance != initial_provenance:
        raise RuntimeError('baseline provenance capture input changed during artifact capture')
    manifest = compute_manifest(artifacts, provenance=post_capture_provenance)
    staged_dir = Path(tempfile.mkdtemp(prefix=f'.{target.name}.stage-', dir=target.parent))
    staging_identity = _path_identity(staged_dir)
    if staging_identity is None:
        raise RuntimeError(f'cannot identify owned staging directory: {staged_dir}')
    swap_attempted = False
    try:
        _write_staged_fixtures(staged_dir, artifacts, manifest)
        _validate_staged_fixtures(staged_dir, evidence)
        _validate_staged_capture_provenance(staged_dir, post_capture_provenance)
        final_provenance = _capture_provenance()
        if final_provenance != post_capture_provenance:
            raise RuntimeError('baseline provenance capture input changed before fixture publication')
        if not target_existed_at_entry:
            # This includes force=True: a racing creator must win rather than be
            # overwritten.  The no-replace primitive publishes the whole directory.
            _publish_no_force(staged_dir, target)
            return evidence
        if not force:
            raise FileExistsError(f'refusing to publish into existing fixture target: {target}')
        assert original_target_identity is not None
        swap_attempted = True
        retained_path = _publish_force_swap(
            staged_dir, target, staging_identity, original_target_identity)
        if retained_path is not None:
            evidence['retained_quarantine_paths'].append(str(retained_path))
        return evidence
    except BaseException as primary_error:
        # After force swap starts, staged_dir may contain an externally replaced
        # target.  Preserve it; the force helper reports any ownership conflict.
        if swap_attempted:
            raise
        _raise_after_staging_cleanup(primary_error, staged_dir, staging_identity)


def _public_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """CLI evidence excludes temp paths and project file inventories."""
    public = {key: evidence[key] for key in (
        'archive_calls_intercepted', 'archive_db_writes', 'event_calls_intercepted',
        'event_external_persist', 'l0_persist_calls_intercepted', 'l0_file_writes',
        'dispatch_chat_calls', 'dispatch_stream_calls', 'usage_tallies',
        'network_transport_calls', 'project_files_unchanged', 'temporary_directory_removed',
    )}
    public['retained_quarantine_count'] = len(evidence.get('retained_quarantine_paths', ()))
    return public


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Generate verified TASK-001 off-baseline fixtures.')
    parser.add_argument('output_dir', nargs='?', help='new or explicitly forced fixture directory')
    parser.add_argument('--force', action='store_true', help='allow replacing the seven target fixture files')
    args = parser.parse_args(argv)
    if not args.output_dir:
        parser.print_usage(sys.stderr)
        return 2
    try:
        evidence = save_fixtures(args.output_dir, force=args.force)
    except FixturePublicationCommittedConflict as exc:
        if exc.target_identity_changed:
            print(f'fixture published but concurrent target change: {exc}', file=sys.stderr)
        else:
            print(f'fixture published but cleanup conflict: {exc}', file=sys.stderr)
        return 1
    except FixturePublicationCommittedError as exc:
        print(f'fixture published but cleanup failed: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:
        print(f'fixture generation refused: {exc}', file=sys.stderr)
        return 1
    for retained_path in evidence['retained_quarantine_paths']:
        print(f'fixture published; retained cleared quarantine at {retained_path}', file=sys.stderr)
    print('_PROBE_EVIDENCE=' + json.dumps(_public_evidence(evidence), sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
