"""TASK-001: Off-mode byte baseline tests.

Verifies that `off` mode Prompt, Tool Schema, and L0/L1/L2/L3 outputs
remain byte-identical to the frozen v1.3 baseline.

Red -> Green workflow:
    1. Run tests WITHOUT fixtures -> FAIL (Red)
    2. Generate fixtures with off_baseline_probe.py
    3. Run tests WITH fixtures -> PASS (Green)
    4. Run probe twice independently -> byte and hash identical

Production path validation:
    - Fresh capture must call real build_body, L0/L1/L2/L3 entry points
    - Fresh bytes must match repo fixture bytes exactly (not just hash)
    - Tool Schema must be list, not tuple
    - Transport call count must be 0
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

FIXTURE_DIR = Path(__file__).parent / 'fixtures' / 'off-baseline-v1'
MANIFEST_PATH = FIXTURE_DIR / 'manifest.json'
_SUMMARY_FACADE_NAME = '_generate_query_aware_summary'


def _summary_facade_references(tree: ast.AST) -> list[ast.AST]:
    """Return every AST node that names the production summary facade.

    The probe has no legitimate reason to mention this symbol: it may only fake
    its dispatch leaf.  Rejecting *all* references closes positional, keyword,
    dotted-string, monkeypatch, setattr and direct assignment bypasses.
    """
    references = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == _SUMMARY_FACADE_NAME:
            references.append(node)
        elif isinstance(node, ast.Attribute) and node.attr == _SUMMARY_FACADE_NAME:
            references.append(node)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and _SUMMARY_FACADE_NAME in node.value):
            references.append(node)
    return references


def _legacy_positional_patch_object_references(tree: ast.AST) -> list[ast.Call]:
    """The pre-third-round guard, retained only to prove its known blind spots."""
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'object'
        and any(isinstance(arg, ast.Constant) and arg.value == _SUMMARY_FACADE_NAME
                for arg in node.args)
    ]


def _load_fixture(filename: str) -> bytes:
    """Load a binary fixture file."""
    path = FIXTURE_DIR / filename
    if not path.exists():
        pytest.fail(
            f'Fixture missing: {path}\n'
            f'Run only into a new temporary directory, or use --force after review.'
        )
    return path.read_bytes()


def _load_manifest() -> dict:
    """Load the fixture manifest."""
    if not MANIFEST_PATH.exists():
        pytest.fail(
            f'Manifest missing: {MANIFEST_PATH}\n'
            f'Regenerate only through an explicit reviewed output directory.'
        )
    return json.loads(MANIFEST_PATH.read_text())


def _fresh_capture():
    """Capture fresh baseline using production entry points."""
    from tests.agentic_context.off_baseline_probe import capture_baseline
    return capture_baseline()


@pytest.mark.unit
class TestProductionPathValidation:
    """Validate that probe uses real production entry points."""

    def test_fresh_capture_matches_repo_fixture_bytes(self):
        """Fresh capture bytes must exactly match repo fixture bytes."""
        manifest = _load_manifest()
        fresh = _fresh_capture()

        for key in ['prompt_utf8', 'tool_schema_utf8', 'l0_output_utf8',
                    'l1_output_utf8', 'l2_output_utf8', 'l3_output_utf8']:
            meta = manifest['artifacts'][key]
            fixture_bytes = _load_fixture(meta['filename'])
            fresh_bytes = fresh[key]

            assert fresh_bytes == fixture_bytes, \
                f'{key}: fresh capture differs from repo fixture\n' \
                f'  fresh length: {len(fresh_bytes)}\n' \
                f'  fixture length: {len(fixture_bytes)}\n' \
                f'  fresh sha256: {hashlib.sha256(fresh_bytes).hexdigest()}\n' \
                f'  fixture sha256: {meta["sha256"]}'

    def test_tool_schema_is_list_not_tuple(self):
        """Tool Schema must be a list (from build_body), not a tuple."""
        fresh = _fresh_capture()
        tool_schema_bytes = fresh['tool_schema_utf8']
        tool_schema = json.loads(tool_schema_bytes.decode('utf-8'))

        assert isinstance(tool_schema, list), \
            f'Tool Schema must be list, got {type(tool_schema).__name__}'

        # Must have at least some tools in off mode
        assert len(tool_schema) > 0, 'Tool Schema must not be empty'

    def test_transport_call_count_is_zero(self):
        """No network transport calls must occur during capture."""
        # Transport counter is checked inside capture_baseline
        # This test just verifies the assertion doesn't raise
        fresh = _fresh_capture()
        assert 'prompt_utf8' in fresh  # Capture succeeded without network calls

    def test_build_body_was_called(self):
        """Verify build_body was actually called (not mocked out)."""
        from lib.llm.body import build_body as real_build_body

        # Spy on build_body: wraps= preserves real behavior, we just count calls
        with patch('lib.llm.body.build_body', wraps=real_build_body) as spy_build:
            fresh = _fresh_capture()

            # Assert the real function was called at least once
            assert spy_build.call_count > 0, \
                f'build_body was not called (call_count={spy_build.call_count})'

            # Verify capture succeeded
            assert 'prompt_utf8' in fresh
            assert 'tool_schema_utf8' in fresh

    def test_micro_compact_was_called(self):
        """Verify L1 micro_compact was actually called."""
        from lib.tasks_pkg.compaction._layer1 import micro_compact as real_micro_compact

        # Spy on micro_compact: wraps= preserves real behavior, we just count calls
        with patch('lib.tasks_pkg.compaction._layer1.micro_compact', wraps=real_micro_compact) as spy_mc:
            fresh = _fresh_capture()

            # Assert the real function was called at least once
            assert spy_mc.call_count > 0, \
                f'micro_compact was not called (call_count={spy_mc.call_count})'

            # Verify capture succeeded
            assert 'l1_output_utf8' in fresh


@pytest.mark.unit
class TestOffByteBaseline:
    """Byte-level baseline tests for off mode."""

    def test_manifest_exists(self):
        """Manifest file exists and is valid JSON."""
        manifest = _load_manifest()
        assert manifest['fixture_version'] == 'off-baseline-v1'
        assert manifest['source_baseline_commit'] == 'f39cebadcc82434b5690b3a9b2a21e3b43d29734'
        assert set(manifest['capture_input']) == {
            'lib_tree', 'probe_blob', 'tests_package_blob',
        }
        assert all(
            isinstance(value, str) and len(value) == 40
            and all(char in '0123456789abcdef' for char in value)
            for value in manifest['capture_input'].values()
        )
        assert 'artifacts' in manifest
        assert len(manifest['artifacts']) == 6

    def test_prompt_baseline_frozen(self):
        """Prompt UTF-8 bytes match frozen baseline."""
        manifest = _load_manifest()
        meta = manifest['artifacts']['prompt_utf8']

        content = _load_fixture(meta['filename'])

        # Verify byte length
        assert len(content) == meta['byte_length'], \
            f'Prompt byte length changed: expected {meta["byte_length"]}, got {len(content)}'

        # Verify SHA-256
        actual_hash = hashlib.sha256(content).hexdigest()
        assert actual_hash == meta['sha256'], \
            f'Prompt SHA-256 mismatch:\n  expected: {meta["sha256"]}\n  actual:   {actual_hash}'

    def test_tool_schema_baseline_frozen(self):
        """Tool Schema UTF-8 bytes match frozen baseline."""
        manifest = _load_manifest()
        meta = manifest['artifacts']['tool_schema_utf8']

        content = _load_fixture(meta['filename'])

        assert len(content) == meta['byte_length'], \
            f'Tool Schema byte length changed: expected {meta["byte_length"]}, got {len(content)}'

        actual_hash = hashlib.sha256(content).hexdigest()
        assert actual_hash == meta['sha256'], \
            f'Tool Schema SHA-256 mismatch:\n  expected: {meta["sha256"]}\n  actual:   {actual_hash}'

    def test_l0_output_baseline_frozen(self):
        """L0 output UTF-8 bytes match frozen baseline."""
        manifest = _load_manifest()
        meta = manifest['artifacts']['l0_output_utf8']

        content = _load_fixture(meta['filename'])

        assert len(content) == meta['byte_length']
        actual_hash = hashlib.sha256(content).hexdigest()
        assert actual_hash == meta['sha256']

    def test_l1_output_baseline_frozen(self):
        """L1 output UTF-8 bytes match frozen baseline."""
        manifest = _load_manifest()
        meta = manifest['artifacts']['l1_output_utf8']

        content = _load_fixture(meta['filename'])

        assert len(content) == meta['byte_length']
        actual_hash = hashlib.sha256(content).hexdigest()
        assert actual_hash == meta['sha256']

    def test_l2_output_baseline_frozen(self):
        """L2 output UTF-8 bytes match frozen baseline."""
        manifest = _load_manifest()
        meta = manifest['artifacts']['l2_output_utf8']

        content = _load_fixture(meta['filename'])

        assert len(content) == meta['byte_length']
        actual_hash = hashlib.sha256(content).hexdigest()
        assert actual_hash == meta['sha256']

    def test_l3_output_baseline_frozen(self):
        """L3 output UTF-8 bytes match frozen baseline."""
        manifest = _load_manifest()
        meta = manifest['artifacts']['l3_output_utf8']

        content = _load_fixture(meta['filename'])

        assert len(content) == meta['byte_length']
        actual_hash = hashlib.sha256(content).hexdigest()
        assert actual_hash == meta['sha256']

    def test_can_detect_tampering(self):
        """Test can detect if any fixture byte or hash is modified."""
        manifest = _load_manifest()

        # Load first artifact
        first_key = list(manifest['artifacts'].keys())[0]
        meta = manifest['artifacts'][first_key]
        content = _load_fixture(meta['filename'])

        # Tamper with one byte
        tampered = bytearray(content)
        if len(tampered) > 0:
            tampered[0] = (tampered[0] + 1) % 256

        # Hash should change
        original_hash = hashlib.sha256(content).hexdigest()
        tampered_hash = hashlib.sha256(bytes(tampered)).hexdigest()

        assert original_hash != tampered_hash, \
            'Test infrastructure error: tampering did not change hash'


@pytest.mark.unit
def test_probe_determinism():
    """Probe produces identical output across independent runs.

    This test imports and runs the probe twice in the same process,
    capturing outputs to verify byte and hash identity.
    """
    from tests.agentic_context.off_baseline_probe import capture_baseline

    # Run 1
    artifacts_1 = capture_baseline()
    hashes_1 = {
        name: hashlib.sha256(content).hexdigest()
        for name, content in artifacts_1.items()
    }

    # Run 2
    artifacts_2 = capture_baseline()
    hashes_2 = {
        name: hashlib.sha256(content).hexdigest()
        for name, content in artifacts_2.items()
    }

    # Compare byte lengths
    for name in artifacts_1:
        len_1 = len(artifacts_1[name])
        len_2 = len(artifacts_2[name])
        assert len_1 == len_2, \
            f'{name}: byte length differs between runs: {len_1} vs {len_2}'

    # Compare raw bytes
    for name in artifacts_1:
        assert artifacts_1[name] == artifacts_2[name], \
            f'{name}: raw bytes differ between runs'

    # Compare SHA-256 hashes
    for name in hashes_1:
        assert hashes_1[name] == hashes_2[name], \
            f'{name}: SHA-256 differs between runs:\n  run1: {hashes_1[name]}\n  run2: {hashes_2[name]}'


@pytest.mark.unit
class TestProbeSafetyAndMeaningfulCoverage:
    """Regression guards for the second TASK-001 review findings."""

    def test_probe_reports_actual_inner_boundary_evidence(self):
        """Evidence comes from the Probe's own fakes, not a shadowed outer patch."""
        from tests.agentic_context.off_baseline_probe import capture_baseline_with_evidence

        _, evidence = capture_baseline_with_evidence()

        assert evidence['archive_calls_intercepted'] == 2
        assert evidence['event_calls_intercepted'] == 3
        assert evidence['l0_persist_calls_intercepted'] == 1
        assert evidence['archive_db_writes'] == 0
        assert evidence['event_external_persist'] == 0
        assert evidence['l0_file_writes'] == 0
        assert all(value == 0 for value in evidence['network_transport_calls'].values())
        assert evidence['project_files_unchanged'] is True
        assert evidence['temporary_directory_removed'] is True

    def test_l0_cases_cross_real_production_thresholds(self):
        """L0 capture must prove budget and hard-ceiling transformations."""
        import lib.tasks_pkg.compaction._budget as budget

        output = json.loads(_fresh_capture()['l0_output_utf8'])
        cases = {case['case']: case for case in output}

        assert cases['small']['output'] == cases['small']['original']
        assert cases['over_budget']['original_len'] > cases['over_budget']['budget_limit']
        assert cases['over_budget']['output'] != cases['over_budget']['original']
        assert cases['hard_ceiling']['original_len'] > budget._SINGLE_RESULT_HARD_CEILING_CHARS
        assert cases['hard_ceiling']['output'] != cases['hard_ceiling']['original']

    def test_l1_cold_tail_is_actually_compacted(self):
        """L1 capture must cover a cold result beyond the real hot tail."""
        import lib.tasks_pkg.compaction as compaction

        output = json.loads(_fresh_capture()['l1_output_utf8'])
        tool_messages = [m for m in output['messages'] if m.get('role') == 'tool']
        cold = tool_messages[:-compaction.MICRO_HOT_TAIL]
        hot = tool_messages[-compaction.MICRO_HOT_TAIL:]

        assert output['tokens_saved'] > 0
        assert all('compacted' in m.get('content', '') for m in cold)
        originals = output['original_tool_contents']
        assert all(m.get('content') == originals[m['tool_call_id']] for m in hot)
        assert output['pairing_valid'] is True

    def test_probe_reports_zero_external_side_effects(self):
        """The probe itself owns temporary isolation and exposes its evidence."""
        from tests.agentic_context.off_baseline_probe import capture_baseline_with_evidence

        artifacts, evidence = capture_baseline_with_evidence()

        assert set(artifacts) == {
            'prompt_utf8', 'tool_schema_utf8', 'l0_output_utf8',
            'l1_output_utf8', 'l2_output_utf8', 'l3_output_utf8',
        }
        assert evidence['archive_db_writes'] == 0
        assert evidence['event_external_persist'] == 0
        assert evidence['l0_file_writes'] == 0
        assert all(value == 0 for value in evidence['network_transport_calls'].values())
        assert evidence['project_files_unchanged'] is True
        assert evidence['temporary_directory_removed'] is True


@pytest.mark.unit
def test_probe_determinism_across_independent_processes():
    """Two fresh interpreters must emit identical artifacts and manifests."""
    repo_root = Path(__file__).resolve().parents[2]

    def run_probe(output_dir: Path) -> tuple[dict, dict]:
        runtime_root = output_dir.parent / 'runtime'
        env = os.environ.copy()
        env.update({
            '_TOFU_ENV_REEXEC': '1',
            'TOFU_MLOCK': '0',
            'TOFU_DB_BACKEND': 'sqlite',
            'TOFU_DB_PATH': str(runtime_root / 'data' / 'probe.db'),
            'TOFU_DATA_DIR': str(runtime_root),
            'TOFU_DISABLE_SCHEDULER': '1',
            'PYTHONDONTWRITEBYTECODE': '1',
        })
        completed = subprocess.run(
            [sys.executable, '-m', 'tests.agentic_context.off_baseline_probe', str(output_dir)],
            cwd=repo_root, env=env, text=True, capture_output=True, check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        evidence_line = next(
            (line for line in completed.stdout.splitlines() if line.startswith('_PROBE_EVIDENCE=')),
            None,
        )
        assert evidence_line is not None, completed.stdout
        evidence = json.loads(evidence_line.removeprefix('_PROBE_EVIDENCE='))
        assert evidence['project_files_unchanged'] is True
        assert evidence['archive_db_writes'] == 0
        assert evidence['event_external_persist'] == 0
        assert evidence['l0_file_writes'] == 0
        assert all(value == 0 for value in evidence['network_transport_calls'].values())
        return json.loads((output_dir / 'manifest.json').read_text()), evidence

    with tempfile.TemporaryDirectory(prefix='off-baseline-run-1-') as run_1, \
         tempfile.TemporaryDirectory(prefix='off-baseline-run-2-') as run_2:
        dir_1, dir_2 = Path(run_1) / 'artifacts', Path(run_2) / 'artifacts'
        manifest_1, _ = run_probe(dir_1)
        manifest_2, _ = run_probe(dir_2)

        assert manifest_1 == manifest_2
        for name, meta in manifest_1['artifacts'].items():
            first = (dir_1 / meta['filename']).read_bytes()
            second = (dir_2 / meta['filename']).read_bytes()
            assert len(first) == len(second) == meta['byte_length']
            assert hashlib.sha256(first).hexdigest() == hashlib.sha256(second).hexdigest() == meta['sha256']
            assert first == second, f'{name}: independent processes emitted different bytes'


@pytest.mark.unit
class TestFinalReviewRegressionGuards:
    """Red/Green locks for the final TASK-001 review findings."""

    def test_l2_l3_summary_pipeline_reaches_dispatch_boundary(self):
        """L2/L3 must execute the real summary function and its dispatch leaf."""
        from tests.agentic_context.off_baseline_probe import capture_baseline_with_evidence

        artifacts, evidence = capture_baseline_with_evidence()

        assert evidence.get('dispatch_chat_calls', 0) == 2
        assert evidence.get('dispatch_stream_calls', 0) == 0
        assert all(call['system_prompt_is_real'] for call in evidence['dispatch_calls'])
        assert all(call['has_formatted_history'] for call in evidence['dispatch_calls'])
        assert b'<analysis>' not in artifacts['l2_output_utf8']
        assert b'<analysis>' not in artifacts['l3_output_utf8']
        assert artifacts['l2_output_utf8'].count(b'deterministic summary') == 1
        assert artifacts['l3_output_utf8'].count(b'deterministic summary') == 1

    @pytest.mark.parametrize('source', [
        'patch("lib.x._generate_query_aware_summary", object())',
        'patch.object(module, attribute="_generate_query_aware_summary", new=object())',
        'monkeypatch.setattr(module, "_generate_query_aware_summary", object())',
    ])
    def test_static_guard_rejects_every_previously_missed_facade_reference(self, source):
        """String patch, keyword patch.object and monkeypatch all trip the new guard."""
        tree = ast.parse(source)
        # This documents the actual pre-third-round blind spot without relying
        # on source-format matching: the old guard saw none of these forms.
        assert not _legacy_positional_patch_object_references(tree)
        assert _summary_facade_references(tree)

    def test_probe_never_references_summary_facade(self):
        """Only the dispatch leaf may be patched; summary stays production code."""
        import tests.agentic_context.off_baseline_probe as probe

        tree = ast.parse(Path(probe.__file__).read_text(encoding='utf-8'))
        assert not _summary_facade_references(tree), (
            'probe must not patch, wrap, assign or otherwise mention the summary facade')

    def test_probe_preserves_summary_facade_identity_during_capture(self):
        """Runtime identity catches an accidental persistent facade replacement."""
        from lib.tasks_pkg.compaction import _layer2
        from tests.agentic_context.off_baseline_probe import capture_baseline_with_evidence

        before = _layer2._generate_query_aware_summary
        capture_baseline_with_evidence()
        assert _layer2._generate_query_aware_summary is before

    def test_l2_l3_usage_tallies_are_real_and_deterministic(self):
        """The real recorder must accumulate each summary call for its own convId."""
        from tests.agentic_context.off_baseline_probe import capture_baseline_with_evidence

        _, evidence = capture_baseline_with_evidence()

        expected = {
            'n_calls': 1, 'prompt_tokens': 101, 'completion_tokens': 17,
            'total_tokens': 118, 'input_tokens': 101, 'output_tokens': 17,
        }
        assert evidence['usage_tallies'] == {'l2': expected, 'l3': expected}

    def test_probe_restores_preexisting_usage_state(self):
        """Probe-owned convIds must not leak usage into subsequent captures."""
        from lib.tasks_pkg.compaction import _compaction_usage as usage
        from tests.agentic_context.off_baseline_probe import capture_baseline_with_evidence

        with usage._lock:
            before = copy.deepcopy(usage._usage)
        capture_baseline_with_evidence()
        with usage._lock:
            assert usage._usage == before

    def test_project_snapshot_covers_formal_fixtures(self):
        """Probe isolation evidence must include every formal fixture file."""
        from tests.agentic_context.off_baseline_probe import _project_state

        snapshot = _project_state()
        expected = {str(path.relative_to(Path(__file__).parents[2]))
                    for path in FIXTURE_DIR.iterdir() if path.is_file()}
        recorded = {entry['path'] for entry in snapshot['fixture_files']}
        assert recorded == expected

    def test_save_fixtures_refuses_existing_target_without_force(self, tmp_path):
        """A sentinel target must survive the default fail-closed API path."""
        from tests.agentic_context.off_baseline_probe import save_fixtures

        sentinel = tmp_path / 'prompt.bin'
        sentinel.write_bytes(b'DO NOT OVERWRITE')

        with pytest.raises(FileExistsError):
            save_fixtures(str(tmp_path))

        assert sentinel.read_bytes() == b'DO NOT OVERWRITE'

    def test_cli_requires_an_explicit_directory_and_force_is_opt_in(self, tmp_path):
        """The CLI never selects or overwrites the checked-in fixture directory."""
        repo_root = Path(__file__).resolve().parents[2]
        fixture_before = {
            path.name: path.read_bytes()
            for path in FIXTURE_DIR.iterdir() if path.is_file()
        }
        env = os.environ.copy()
        env.update({
            '_TOFU_ENV_REEXEC': '1', 'TOFU_MLOCK': '0', 'PYTHONDONTWRITEBYTECODE': '1',
            'TOFU_DATA_DIR': str(tmp_path / 'runtime'),
            'TOFU_DB_PATH': str(tmp_path / 'runtime' / 'data' / 'probe.db'),
            'TOFU_DB_BACKEND': 'sqlite', 'TOFU_DISABLE_SCHEDULER': '1',
        })
        no_directory = subprocess.run(
            [sys.executable, '-m', 'tests.agentic_context.off_baseline_probe'],
            cwd=repo_root, env=env, text=True, capture_output=True, check=False,
        )
        assert no_directory.returncode != 0
        assert fixture_before == {path.name: path.read_bytes() for path in FIXTURE_DIR.iterdir() if path.is_file()}

        target = tmp_path / 'output'
        target.mkdir()
        (target / 'prompt.bin').write_bytes(b'sentinel')
        rejected = subprocess.run(
            [sys.executable, '-m', 'tests.agentic_context.off_baseline_probe', str(target)],
            cwd=repo_root, env=env, text=True, capture_output=True, check=False,
        )
        assert rejected.returncode != 0
        assert (target / 'prompt.bin').read_bytes() == b'sentinel'

        forced = subprocess.run(
            [sys.executable, '-m', 'tests.agentic_context.off_baseline_probe', '--force', str(target)],
            cwd=repo_root, env=env, text=True, capture_output=True, check=False,
        )
        assert forced.returncode == 0, forced.stdout + forced.stderr
        assert (target / 'manifest.json').exists()
        quarantines = [path for path in tmp_path.iterdir() if '.cleanup-' in path.name]
        assert len(quarantines) == 1
        self._assert_retained_quarantine(quarantines[0])
        assert f'fixture published; retained quarantine at {quarantines[0]}' in forced.stderr
        public_evidence = json.loads(forced.stdout.removeprefix('_PROBE_EVIDENCE='))
        assert public_evidence['retained_quarantine_count'] == 1
        assert 'retained_quarantine_paths' not in public_evidence

    def test_no_force_publication_rejects_a_racing_sentinel(self, tmp_path, monkeypatch):
        """A non-cooperating writer after staging must never be overwritten."""
        import tests.agentic_context.off_baseline_probe as probe

        target = tmp_path / 'race-output'
        sentinel = b'race sentinel must survive'
        real_publish = probe._publish_no_force

        def publish_after_race(staged_dir, destination):
            destination.mkdir()
            raced = destination / 'prompt.bin'
            raced.write_bytes(sentinel)
            inode = raced.stat().st_ino
            with pytest.raises(FileExistsError):
                real_publish(staged_dir, destination)
            assert raced.read_bytes() == sentinel
            assert raced.stat().st_ino == inode
            assert [path.name for path in destination.iterdir()] == ['prompt.bin']
            raise FileExistsError('deterministic race sentinel won')

        monkeypatch.setattr(probe, '_publish_no_force', publish_after_race)
        with pytest.raises(FileExistsError, match='race sentinel'):
            probe.save_fixtures(target)
        raced = target / 'prompt.bin'
        assert raced.read_bytes() == sentinel
        assert [path.name for path in target.iterdir()] == ['prompt.bin']

    @staticmethod
    def _stub_publication_capture(monkeypatch, probe):
        """Keep publication transaction tests entirely inside their tmp_path."""
        artifacts = {name: f'new-{name}'.encode('utf-8') for name in probe.ARTIFACT_NAMES}
        evidence = {
            'archive_calls_intercepted': 0, 'event_calls_intercepted': 0,
            'l0_persist_calls_intercepted': 0, 'dispatch_chat_calls': 0,
            'dispatch_stream_calls': 0, 'usage_tallies': {},
            'archive_db_writes': 0, 'event_external_persist': 0, 'l0_file_writes': 0,
            'network_transport_calls': {'httpx_client_send': 0, 'httpx_async_client_send': 0,
                                        'requests_session_send': 0},
            'project_files_unchanged': True, 'temporary_directory_removed': True,
        }
        provenance = {
            'source_baseline_commit': probe.BASELINE_COMMIT,
            'lib_tree': 'a' * 40,
            'probe_blob': 'b' * 40,
            'tests_package_blob': 'c' * 40,
        }
        manifest = {
            'source_baseline_commit': provenance['source_baseline_commit'],
            'capture_input': {
                'lib_tree': provenance['lib_tree'],
                'probe_blob': provenance['probe_blob'],
                'tests_package_blob': provenance['tests_package_blob'],
            },
            'artifacts': {
                name: {'filename': probe._ARTIFACT_FILENAMES[name], 'byte_length': len(content),
                       'sha256': hashlib.sha256(content).hexdigest()}
                for name, content in artifacts.items()
            },
        }
        monkeypatch.setattr(probe, '_capture_provenance', lambda: dict(provenance))
        monkeypatch.setattr(probe, 'capture_baseline_with_evidence', lambda: (artifacts, evidence))

        def compute_manifest(captured, *, provenance):
            assert captured == artifacts
            assert provenance == {
                'source_baseline_commit': probe.BASELINE_COMMIT,
                'lib_tree': 'a' * 40,
                'probe_blob': 'b' * 40,
                'tests_package_blob': 'c' * 40,
            }
            return manifest

        monkeypatch.setattr(probe, 'compute_manifest', compute_manifest)
        return artifacts

    @staticmethod
    def _write_full_fixture_dir(directory, filenames, prefix):
        directory.mkdir()
        contents = {}
        for index, name in enumerate(filenames):
            content = f'{prefix}-{index}-{name}'.encode('utf-8')
            (directory / name).write_bytes(content)
            contents[name] = content
        return contents

    def test_force_swap_failure_keeps_complete_old_and_staged_new_directories(self, tmp_path, monkeypatch):
        """A failed directory exchange has no mixed output and preserves staging."""
        import tests.agentic_context.off_baseline_probe as probe

        new = self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'force-output'
        old = self._write_full_fixture_dir(target, probe._FIXTURE_FILENAMES, 'old')
        observed = []

        def fail_swap(staged, destination, flags):
            observed.append((Path(staged), Path(destination), flags))
            raise OSError('simulated atomic swap failure')

        monkeypatch.setattr(probe, '_renamex_np', fail_swap, raising=False)
        with pytest.raises(OSError, match='simulated atomic swap failure'):
            probe.save_fixtures(target, force=True)
        staged, destination, flags = observed.pop()
        assert destination == target
        assert flags == probe.RENAME_SWAP
        assert {name: (target / name).read_bytes() for name in old} == old
        assert {name: (staged / probe._ARTIFACT_FILENAMES[name]).read_bytes() for name in new} == new

    def test_force_swap_success_keeps_old_directory_until_safe_cleanup(self, tmp_path, monkeypatch):
        """Successful exchange publishes seven new files atomically before cleanup."""
        import tests.agentic_context.off_baseline_probe as probe

        new = self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'force-output'
        old = self._write_full_fixture_dir(target, probe._FIXTURE_FILENAMES, 'old')
        real_remove_claimed_directory = probe._remove_claimed_directory
        seen_old = []
        retained_paths = []

        def swap(staged, destination, flags):
            if flags == probe.RENAME_SWAP:
                exchange = tmp_path / 'exchange'
                os.rename(staged, exchange)
                os.rename(destination, staged)
                os.rename(exchange, destination)
            else:
                assert flags == probe.RENAME_EXCL
                os.rename(staged, destination)

        def checked_cleanup(path, *args, **kwargs):
            path = Path(path)
            retained_paths.append(path)
            seen_old.append({name: (path / name).read_bytes() for name in old})
            return real_remove_claimed_directory(path, *args, **kwargs)

        monkeypatch.setattr(probe, '_renamex_np', swap, raising=False)
        monkeypatch.setattr(probe, '_remove_claimed_directory', checked_cleanup)
        evidence = probe.save_fixtures(target, force=True)
        assert {name: (target / probe._ARTIFACT_FILENAMES[name]).read_bytes() for name in new} == new
        assert seen_old == [old]
        assert len(retained_paths) == 1
        self._assert_retained_quarantine(retained_paths[0])
        assert evidence['retained_quarantine_paths'] == [str(retained_paths[0].resolve())]
        assert probe._public_evidence(evidence)['retained_quarantine_count'] == 1
        assert 'retained_quarantine_paths' not in probe._public_evidence(evidence)

    def test_force_cleanup_failure_keeps_old_directory_and_new_output(self, tmp_path, monkeypatch):
        """Cleanup failure is explicit; it cannot roll back or delete either directory."""
        import tests.agentic_context.off_baseline_probe as probe

        new = self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'force-output'
        old = self._write_full_fixture_dir(target, probe._FIXTURE_FILENAMES, 'old')
        staged_paths = []

        def swap(staged, destination, flags):
            if flags == probe.RENAME_SWAP:
                staged_paths.append(Path(staged))
                exchange = tmp_path / 'exchange'
                os.rename(staged, exchange)
                os.rename(destination, staged)
                os.rename(exchange, destination)
            else:
                assert flags == probe.RENAME_EXCL
                os.rename(staged, destination)

        monkeypatch.setattr(probe, '_renamex_np', swap, raising=False)
        monkeypatch.setattr(
            probe, '_remove_claimed_directory',
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError('cleanup denied')),
        )
        with pytest.raises(probe.FixturePublicationCommittedError,
                           match='force old target cleanup failed; retained directory') as raised:
            probe.save_fixtures(target, force=True)
        assert 'cleanup denied' in str(raised.value.__cause__)
        assert {name: (target / probe._ARTIFACT_FILENAMES[name]).read_bytes() for name in new} == new
        assert {name: (staged_paths[0] / name).read_bytes() for name in old} == old

    def test_cleanup_identity_check_then_replacement_preserves_external_path(self, tmp_path, monkeypatch):
        """A replacement after the ownership check must remain at its original path."""
        import tests.agentic_context.off_baseline_probe as probe

        owned = tmp_path / 'owned-cleanup'
        owned.mkdir()
        (owned / 'owned.txt').write_bytes(b'transaction-owned')
        expected_identity = probe._path_identity(owned)
        assert expected_identity is not None
        preserved_owned = tmp_path / 'preserved-owned'
        sentinel_bytes = b'external sentinel must remain at original path'
        seen = {'triggered': False}
        real_identity = probe._path_identity

        class IdentityAfterCheck(tuple):
            def __ne__(self, other):
                if not seen['triggered']:
                    seen['triggered'] = True
                    os.rename(owned, preserved_owned)
                    owned.mkdir()
                    (owned / 'external.txt').write_bytes(sentinel_bytes)
                return False

        def identity_with_post_check_replacement(path):
            actual = real_identity(path)
            if Path(path) == owned and not seen['triggered']:
                assert actual == expected_identity
                return IdentityAfterCheck(actual)
            return actual

        def atomic_swap(source, destination, flags):
            assert flags == probe.RENAME_EXCL
            os.rename(source, destination)

        monkeypatch.setattr(probe, '_renamex_np', atomic_swap)
        monkeypatch.setattr(probe, '_path_identity', identity_with_post_check_replacement)
        error = None
        try:
            probe._cleanup_owned_directory(owned, expected_identity, label='owned cleanup')
        except BaseException as caught:
            error = caught

        assert seen['triggered']
        assert (owned / 'external.txt').read_bytes() == sentinel_bytes
        assert owned.is_dir(), 'external replacement must remain at the original path'
        assert (preserved_owned / 'owned.txt').read_bytes() == b'transaction-owned'
        assert isinstance(error, probe.FixturePublicationConflict)
        assert 'conflict' in str(error).lower() or 'identity mismatch' in str(error).lower()

    def test_terminal_cleanup_after_fd_check_preserves_external_empty_directory_and_reports_conflict(
            self, tmp_path, monkeypatch):
        """Top-level removal cannot target a pathname after its FD identity check."""
        import tests.agentic_context.off_baseline_probe as probe

        quarantine = tmp_path / 'claimed-quarantine'
        quarantine.mkdir()
        (quarantine / 'owned.txt').write_bytes(b'transaction-owned')
        expected_identity = probe._path_identity(quarantine)
        assert expected_identity is not None
        moved_owned = tmp_path / 'moved-owned'
        real_clear = probe._clear_claimed_directory_fd
        observed = {}

        def replace_after_fd_check(directory_fd, display_path, *, label):
            os.rename(quarantine, moved_owned)
            quarantine.mkdir()
            observed['external_inode'] = quarantine.stat().st_ino
            return real_clear(directory_fd, display_path, label=label)

        monkeypatch.setattr(probe, '_clear_claimed_directory_fd', replace_after_fd_check)
        error = None
        try:
            probe._remove_claimed_directory(quarantine, expected_identity, label='terminal cleanup')
        except BaseException as caught:
            error = caught

        assert quarantine.is_dir(), 'external empty directory must remain at the original path'
        assert quarantine.stat().st_ino == observed['external_inode']
        self._assert_retained_quarantine(moved_owned)
        assert isinstance(error, probe.FixturePublicationConflict)
        assert str(quarantine) in str(error)

    def test_cleanup_surfaces_python312_style_deletion_error_without_masking(self, tmp_path, monkeypatch):
        """An owned fd-relative cleanup error must remain an OSError, never a callback TypeError."""
        import tests.agentic_context.off_baseline_probe as probe

        quarantine = tmp_path / 'claimed-quarantine'
        quarantine.mkdir()
        (quarantine / 'owned.txt').write_bytes(b'transaction-owned')
        expected_identity = probe._path_identity(quarantine)
        assert expected_identity is not None

        def raise_python312_style_error(*_args, **_kwargs):
            raise OSError('injected Python 3.12 deletion failure')

        monkeypatch.setattr(probe, '_clear_claimed_directory_fd', raise_python312_style_error,
                            raising=False)
        with pytest.raises(OSError, match='injected Python 3.12 deletion failure'):
            probe._remove_claimed_directory(quarantine, expected_identity, label='terminal cleanup')

    def test_nested_cleanup_claim_preserves_replaced_child(self, tmp_path, monkeypatch):
        """A child replaced during recursive cleanup must be restored, never cleared by pathname."""
        import tests.agentic_context.off_baseline_probe as probe

        quarantine = tmp_path / 'claimed-quarantine'
        child = quarantine / 'owned-child'
        child.mkdir(parents=True)
        (child / 'owned.txt').write_bytes(b'transaction-owned')
        expected_identity = probe._path_identity(quarantine)
        assert expected_identity is not None
        moved_owned_child = tmp_path / 'moved-owned-child'
        external = b'external replacement must survive'
        real_renameatx = probe._renameatx_np
        seen = {'replaced': False}

        def replace_child_before_claim(source_fd, source_name, target_fd, target_name, flags):
            if source_name == 'owned-child' and not seen['replaced']:
                seen['replaced'] = True
                os.rename(child, moved_owned_child)
                child.mkdir()
                (child / 'external.txt').write_bytes(external)
            return real_renameatx(source_fd, source_name, target_fd, target_name, flags)

        monkeypatch.setattr(probe, '_renameatx_np', replace_child_before_claim, raising=False)
        with pytest.raises(probe.FixturePublicationConflict, match='child cleanup conflict'):
            probe._remove_claimed_directory(quarantine, expected_identity, label='nested cleanup')

        assert seen['replaced'] is True
        assert (child / 'external.txt').read_bytes() == external
        assert (moved_owned_child / 'owned.txt').read_bytes() == b'transaction-owned'

    def test_cleanup_retains_hardlinked_file_without_mutating_external_inode(self, tmp_path):
        """A claimed hard link must not mutate data owned through another directory."""
        import tests.agentic_context.off_baseline_probe as probe

        outside = tmp_path / 'outside.txt'
        original = b'outside-data-must-survive'
        outside.write_bytes(original)
        quarantine = tmp_path / 'claimed-quarantine'
        quarantine.mkdir()
        os.link(outside, quarantine / 'linked.txt')
        expected_identity = probe._path_identity(quarantine)
        assert expected_identity is not None

        with pytest.raises(probe.FixtureCleanupRetained, match='retained quarantine'):
            probe._remove_claimed_directory(quarantine, expected_identity, label='hardlink cleanup')

        assert outside.read_bytes() == original
        assert outside.stat().st_nlink == 2

    def test_cleanup_retains_file_linked_after_claim_without_mutating_external_inode(
            self, tmp_path, monkeypatch):
        """A link added after atomic claim cannot race a content-clearing operation."""
        import tests.agentic_context.off_baseline_probe as probe

        quarantine = tmp_path / 'claimed-quarantine'
        quarantine.mkdir()
        original = b'late-link-data-must-survive'
        (quarantine / 'owned.txt').write_bytes(original)
        outside = tmp_path / 'outside.txt'
        expected_identity = probe._path_identity(quarantine)
        assert expected_identity is not None
        real_claim_child = probe._claim_child

        def claim_then_link(directory_fd, name, *, label, display_path):
            claimed = real_claim_child(
                directory_fd, name, label=label, display_path=display_path)
            if name == 'owned.txt' and claimed is not None:
                os.link(quarantine / claimed[0], outside)
            return claimed

        monkeypatch.setattr(probe, '_claim_child', claim_then_link)
        with pytest.raises(probe.FixtureCleanupRetained, match='retained quarantine'):
            probe._remove_claimed_directory(quarantine, expected_identity, label='late-link cleanup')

        assert outside.read_bytes() == original
        assert outside.stat().st_nlink == 2

    def test_cleanup_preserves_file_linked_after_identity_check_without_mutating_external_inode(
            self, tmp_path, monkeypatch):
        """A link created after identity inspection cannot race a destructive write."""
        import tests.agentic_context.off_baseline_probe as probe

        quarantine = tmp_path / 'claimed-quarantine'
        quarantine.mkdir()
        original = b'post-identity-link-data-must-survive'
        (quarantine / 'owned.txt').write_bytes(original)
        outside = tmp_path / 'outside.txt'
        expected_identity = probe._path_identity(quarantine)
        assert expected_identity is not None
        real_fstat = probe.os.fstat
        linked = {'value': False}

        def inspect_then_link(fd):
            info = real_fstat(fd)
            if stat.S_ISREG(info.st_mode) and not linked['value']:
                claim = next(quarantine.glob('.tofu-cleanup-*'))
                os.link(claim, outside)
                linked['value'] = True
            return info

        monkeypatch.setattr(probe.os, 'fstat', inspect_then_link)
        with pytest.raises(probe.FixtureCleanupRetained):
            probe._remove_claimed_directory(quarantine, expected_identity, label='post-identity cleanup')

        assert linked['value'] is True
        assert outside.read_bytes() == original
        assert outside.stat().st_nlink == 2

    @pytest.mark.parametrize(
        ('semantic_flag', 'linux_flag'),
        [(2, 2), (4, 1)],
    )
    def test_linux_renameat2_maps_publication_semantics(self, monkeypatch, semantic_flag, linux_flag):
        """Linux uses renameat2's NOREPLACE/EXCHANGE flags rather than unsafe os.rename."""
        import tests.agentic_context.off_baseline_probe as probe

        calls = []

        class FakeRenameat2:
            argtypes = None
            restype = None

            def __call__(self, source_fd, source_name, target_fd, target_name, flags):
                calls.append((source_fd, source_name, target_fd, target_name, flags))
                return 0

        class FakeLibc:
            renameat2 = FakeRenameat2()

        monkeypatch.setattr(probe.sys, 'platform', 'linux')
        monkeypatch.setattr(probe.ctypes, 'CDLL', lambda *_args, **_kwargs: FakeLibc())
        probe._renameatx_np(31, 'source', 37, 'target', semantic_flag)

        assert calls == [(31, b'source', 37, b'target', linux_flag)]

    def test_linux_renameat2_missing_symbol_fails_closed(self, monkeypatch):
        """A Linux libc without renameat2 cannot silently fall back to overwrite-prone rename."""
        import tests.agentic_context.off_baseline_probe as probe

        monkeypatch.setattr(probe.sys, 'platform', 'linux')
        monkeypatch.setattr(probe.ctypes, 'CDLL', lambda *_args, **_kwargs: object())
        with pytest.raises(OSError, match='atomic directory rename is unavailable'):
            probe._renameatx_np(31, 'source', 37, 'target', probe.RENAME_EXCL)

    @pytest.mark.skipif(not sys.platform.startswith('linux'), reason='requires Linux renameat2')
    def test_linux_renameat2_executes_no_replace_and_exchange(self, tmp_path):
        """Ubuntu CI executes both required kernel primitives without mocks."""
        import tests.agentic_context.off_baseline_probe as probe

        source = tmp_path / 'source'
        source.mkdir()
        (source / 'new.txt').write_bytes(b'new')
        target = tmp_path / 'target'
        probe._renamex_np(source, target, probe.RENAME_EXCL)
        assert not source.exists()
        assert (target / 'new.txt').read_bytes() == b'new'

        existing = tmp_path / 'existing'
        existing.mkdir()
        (existing / 'external.txt').write_bytes(b'external')
        rejected = tmp_path / 'rejected'
        rejected.mkdir()
        with pytest.raises(FileExistsError):
            probe._renamex_np(rejected, existing, probe.RENAME_EXCL)
        assert (existing / 'external.txt').read_bytes() == b'external'
        assert rejected.is_dir()

        replacement = tmp_path / 'replacement'
        replacement.mkdir()
        (replacement / 'old.txt').write_bytes(b'old')
        probe._renamex_np(target, replacement, probe.RENAME_SWAP)
        assert (target / 'old.txt').read_bytes() == b'old'
        assert (replacement / 'new.txt').read_bytes() == b'new'

    def test_fresh_publication_returns_no_retained_quarantine(self, tmp_path, monkeypatch):
        """Fresh and no-force publication succeeds with an empty public retention count."""
        import tests.agentic_context.off_baseline_probe as probe

        new = self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'fresh-output'
        monkeypatch.setattr(probe, '_publish_no_force', lambda staged, destination: os.rename(staged, destination))

        evidence = probe.save_fixtures(target)

        assert {name: (target / probe._ARTIFACT_FILENAMES[name]).read_bytes() for name in new} == new
        assert evidence['retained_quarantine_paths'] == []
        assert probe._public_evidence(evidence)['retained_quarantine_count'] == 0

    def test_force_without_existing_target_uses_atomic_no_replace_publication(self, tmp_path, monkeypatch):
        """Force does not turn a target-creation race into an overwrite permission."""
        import tests.agentic_context.off_baseline_probe as probe

        self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'new-force-output'
        calls = []

        def no_replace(staged, destination):
            calls.append((Path(staged), Path(destination)))
            destination.mkdir()
            (destination / 'prompt.bin').write_bytes(b'external winner')
            raise FileExistsError('external target won')

        monkeypatch.setattr(probe, '_publish_no_force', no_replace)
        with pytest.raises(FileExistsError, match='external target won'):
            probe.save_fixtures(target, force=True)
        assert calls and calls[0][1] == target
        assert (target / 'prompt.bin').read_bytes() == b'external winner'

    @staticmethod
    def _stage_dirs(parent, target):
        return list(parent.glob(f'.{target.name}.stage-*'))

    @staticmethod
    def _cleanup_quarantines(parent):
        return [path for path in parent.iterdir()
                if path.is_dir() and '.cleanup-' in path.name]

    @staticmethod
    def _assert_retained_quarantine(directory):
        """The publisher retains claimed content when POSIX cannot delete it race-safely."""
        assert directory.is_dir()
        assert any(directory.rglob('*'))

    def test_force_identity_race_preserves_external_sentinel_and_reports_conflict(self, tmp_path, monkeypatch):
        """A target replaced at the exchange boundary must never be cleanup-owned."""
        import tests.agentic_context.off_baseline_probe as probe

        new = self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'force-output'
        old = self._write_full_fixture_dir(target, probe._FIXTURE_FILENAMES, 'old')
        moved_old = tmp_path / 'moved-old'
        sentinel_bytes = b'external target must survive'
        seen = {}

        def adversarial_swap(staged, destination, flags):
            assert flags == probe.RENAME_SWAP
            os.rename(destination, moved_old)
            destination.mkdir()
            sentinel = destination / 'external.txt'
            sentinel.write_bytes(sentinel_bytes)
            seen['sentinel_inode'] = sentinel.stat().st_ino
            exchange = tmp_path / 'exchange'
            os.rename(staged, exchange)
            os.rename(destination, staged)
            os.rename(exchange, destination)
            seen['staged'] = Path(staged)

        monkeypatch.setattr(probe, '_renamex_np', adversarial_swap)
        with pytest.raises(probe.FixturePublicationCommittedConflict,
                           match='concurrent target change') as raised:
            probe.save_fixtures(target, force=True)
        assert str(seen['staged']) in str(raised.value)
        sentinel = seen['staged'] / 'external.txt'
        assert sentinel.read_bytes() == sentinel_bytes
        assert sentinel.stat().st_ino == seen['sentinel_inode']
        assert {name: (moved_old / name).read_bytes() for name in old} == old
        assert {name: (target / probe._ARTIFACT_FILENAMES[name]).read_bytes() for name in new} == new

    def test_force_post_swap_target_replacement_is_committed_conflict_not_refusal(
            self, tmp_path, monkeypatch, capsys):
        """A target replaced after a completed swap is a committed target conflict."""
        import tests.agentic_context.off_baseline_probe as probe

        new = self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'force-output'
        old = self._write_full_fixture_dir(target, probe._FIXTURE_FILENAMES, 'old')
        moved_new = tmp_path / 'moved-new'
        seen = {}

        def swap_then_replace_new_target(staged, destination, flags):
            assert flags == probe.RENAME_SWAP
            exchange = tmp_path / 'exchange'
            os.rename(staged, exchange)
            os.rename(destination, staged)
            os.rename(exchange, destination)
            os.rename(destination, moved_new)
            destination.mkdir()
            external = destination / 'external.txt'
            external.write_bytes(b'external target after committed swap')
            seen.update(staged=Path(staged), external_inode=external.stat().st_ino)

        monkeypatch.setattr(probe, '_renamex_np', swap_then_replace_new_target)
        with pytest.raises(probe.FixturePublicationCommittedConflict) as raised:
            probe.save_fixtures(target, force=True)

        assert raised.value.target_identity_changed is True
        assert (target / 'external.txt').read_bytes() == b'external target after committed swap'
        assert (target / 'external.txt').stat().st_ino == seen['external_inode']
        assert {name: (moved_new / probe._ARTIFACT_FILENAMES[name]).read_bytes() for name in new} == new
        assert {name: (seen['staged'] / name).read_bytes() for name in old} == old

        def raise_committed_target_conflict(*_args, **_kwargs):
            raise raised.value

        monkeypatch.setattr(probe, 'save_fixtures', raise_committed_target_conflict)
        assert probe.main(['--force', str(target)]) == 1
        stderr = capsys.readouterr().err
        assert 'fixture published but concurrent target change:' in stderr
        assert 'fixture generation refused' not in stderr
        assert 'cleanup conflict' not in stderr

    @pytest.mark.parametrize(
        ('error_class', 'message'),
        [
            ('FixturePublicationCommittedConflict', 'fixture published but cleanup conflict'),
            ('FixturePublicationCommittedError', 'fixture published but cleanup failed'),
        ],
    )
    def test_cli_reports_post_commit_cleanup_errors_without_refusal(self, monkeypatch, capsys,
                                                                    error_class, message):
        """A post-commit cleanup failure must not be described as a refused publication."""
        import tests.agentic_context.off_baseline_probe as probe

        error_type = getattr(probe, error_class)
        monkeypatch.setattr(
            probe, 'save_fixtures',
            lambda *_args, **_kwargs: (_ for _ in ()).throw(error_type('cleanup detail')),
        )

        assert probe.main(['--force', '/tmp/output']) == 1
        captured = capsys.readouterr()
        assert message in captured.err
        assert 'fixture generation refused' not in captured.err

    def test_no_force_race_quarantines_owned_staging_without_touching_sentinel(self, tmp_path, monkeypatch):
        """RENAME_EXCL failure quarantines only owned staging and preserves the sentinel."""
        import tests.agentic_context.off_baseline_probe as probe

        self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'race-output'
        sentinel = b'no-force external winner'

        def race(staged, destination):
            destination.mkdir()
            raced = destination / 'prompt.bin'
            raced.write_bytes(sentinel)
            inode = raced.stat().st_ino
            with pytest.raises(FileExistsError):
                probe._renamex_np(staged, destination, probe.RENAME_EXCL)
            assert raced.read_bytes() == sentinel and raced.stat().st_ino == inode
            raise FileExistsError('rename excl race')

        monkeypatch.setattr(probe, '_publish_no_force', race)
        with pytest.raises(FileExistsError, match='rename excl race') as raised:
            probe.save_fixtures(target)
        assert (target / 'prompt.bin').read_bytes() == sentinel
        assert not self._stage_dirs(tmp_path, target)
        assert isinstance(raised.value.__cause__, probe.FixtureCleanupRetained)
        quarantines = self._cleanup_quarantines(tmp_path)
        assert len(quarantines) == 1
        self._assert_retained_quarantine(quarantines[0])
        assert str(quarantines[0]) in str(raised.value.__cause__)

    def test_validation_failure_quarantines_owned_staging(self, tmp_path, monkeypatch):
        """Failed validation retains a provenance-safe owned staging quarantine."""
        import tests.agentic_context.off_baseline_probe as probe

        self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'validation-output'
        monkeypatch.setattr(probe, '_validate_staged_fixtures',
                            lambda *_args: (_ for _ in ()).throw(RuntimeError('validation injected')))
        with pytest.raises(RuntimeError, match='validation injected') as raised:
            probe.save_fixtures(target)
        assert not target.exists()
        assert not self._stage_dirs(tmp_path, target)
        assert isinstance(raised.value.__cause__, probe.FixtureCleanupRetained)
        quarantines = self._cleanup_quarantines(tmp_path)
        assert len(quarantines) == 1
        self._assert_retained_quarantine(quarantines[0])

    def test_partial_staging_write_failure_quarantines_owned_staging(self, tmp_path, monkeypatch):
        """A pre-publication write failure leaves no target and only an owned quarantine."""
        import tests.agentic_context.off_baseline_probe as probe

        self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'write-output'

        def partial_write(staged, _artifacts, _manifest):
            (Path(staged) / 'prompt.bin').write_bytes(b'partial')
            raise OSError('staging write injected')

        monkeypatch.setattr(probe, '_write_staged_fixtures', partial_write, raising=False)
        with pytest.raises(OSError, match='staging write injected') as raised:
            probe.save_fixtures(target)
        assert not target.exists()
        assert not self._stage_dirs(tmp_path, target)
        assert isinstance(raised.value.__cause__, probe.FixtureCleanupRetained)
        quarantines = self._cleanup_quarantines(tmp_path)
        assert len(quarantines) == 1
        self._assert_retained_quarantine(quarantines[0])

    def test_replaced_staging_identity_is_preserved_and_reported(self, tmp_path, monkeypatch):
        """Cleanup must not remove a path replaced by an external directory."""
        import tests.agentic_context.off_baseline_probe as probe

        self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'identity-output'
        displaced = tmp_path / 'displaced-staging'
        external = b'external staging sentinel'

        def replace_then_fail(staged, _evidence):
            staged = Path(staged)
            os.rename(staged, displaced)
            staged.mkdir()
            (staged / 'external.txt').write_bytes(external)
            raise RuntimeError('validation primary failure')

        monkeypatch.setattr(probe, '_validate_staged_fixtures', replace_then_fail)
        with pytest.raises(RuntimeError, match='validation primary failure') as raised:
            probe.save_fixtures(target)
        assert 'staging identity mismatch' in str(raised.value.__cause__)
        staged = self._stage_dirs(tmp_path, target)
        assert len(staged) == 1 and (staged[0] / 'external.txt').read_bytes() == external
        assert displaced.exists()
        assert not target.exists()

    def test_staging_cleanup_failure_keeps_primary_error_and_cleanup_error(self, tmp_path, monkeypatch):
        """Failure cleanup reports both causes and never redirects deletion to target."""
        import tests.agentic_context.off_baseline_probe as probe

        self._stub_publication_capture(monkeypatch, probe)
        target = tmp_path / 'cleanup-output'
        monkeypatch.setattr(probe, '_validate_staged_fixtures',
                            lambda *_args: (_ for _ in ()).throw(RuntimeError('validation primary failure')))
        monkeypatch.setattr(
            probe, '_remove_claimed_directory',
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError('staging cleanup denied')),
        )
        with pytest.raises(RuntimeError, match='validation primary failure') as raised:
            probe.save_fixtures(target)
        assert 'staging cleanup denied' in str(raised.value.__cause__)
        assert not target.exists()

    def test_probe_temp_cleanup_retries_a_delayed_sqlite_sidecar(self, tmp_path):
        """A sidecar appearing at the first cleanup attempt is retried inside probe tmp only."""
        import tests.agentic_context.off_baseline_probe as probe

        root = tmp_path / 'probe-tmp'
        root.mkdir()
        sidecar = root / 'runtime' / 'data' / 'probe.db-shm'
        calls = []

        class DelayedSidecarDirectory:
            name = str(root)

            def cleanup(self):
                calls.append('cleanup')
                if len(calls) == 1:
                    sidecar.parent.mkdir(parents=True)
                    sidecar.write_bytes(b'delayed sqlite sidecar')
                    raise OSError(probe.errno.ENOTEMPTY, 'Directory not empty', str(sidecar.parent))
                probe.shutil.rmtree(root)

        evidence = {}
        probe._ProbeSandbox._cleanup_temp_directory(DelayedSidecarDirectory(), evidence)

        assert calls == ['cleanup', 'cleanup']
        assert evidence['temporary_directory_removed'] is True
        assert not root.exists()

    def test_probe_temp_cleanup_fails_closed_after_bounded_sidecar_retries(self, tmp_path):
        """Persistent temp contents remain an explicit probe failure, never a swallowed cleanup error."""
        import tests.agentic_context.off_baseline_probe as probe

        root = tmp_path / 'probe-tmp'
        root.mkdir()
        sidecar = root / 'runtime' / 'data' / 'probe.db-shm'
        calls = []

        class PersistentSidecarDirectory:
            name = str(root)

            def cleanup(self):
                calls.append('cleanup')
                sidecar.parent.mkdir(parents=True, exist_ok=True)
                sidecar.write_bytes(b'persisting sqlite sidecar')
                raise OSError(probe.errno.ENOTEMPTY, 'Directory not empty', str(sidecar.parent))

        evidence = {}
        with pytest.raises(RuntimeError, match='probe temporary directory retained') as raised:
            probe._ProbeSandbox._cleanup_temp_directory(PersistentSidecarDirectory(), evidence)

        assert isinstance(raised.value.__cause__, OSError)
        assert len(calls) == probe._TEMP_CLEANUP_ATTEMPTS
        assert evidence['temporary_directory_removed'] is False

    @pytest.mark.parametrize('fail_at', [4, 7, 12])
    def test_sandbox_enter_failure_restores_early_middle_and_late_global_state(self, monkeypatch, fail_at):
        """A failed __enter__ must roll back without relying on __exit__."""
        import tests.agentic_context.off_baseline_probe as probe
        from lib.database import _core as database_core
        from lib.tasks_pkg.compaction import _budget as budget
        from lib.tasks_pkg.compaction import _layer2 as layer2_facade
        from lib.tasks_pkg import manager
        from lib.tasks_pkg.compaction import _compaction_usage as usage
        import lib.llm_dispatch as llm_dispatch

        with usage._lock:
            original_usage = copy.deepcopy(usage._usage)
            seeded_usage = {probe._L2_USAGE_CONV_ID: {'n_calls': 7}, probe._L3_USAGE_CONV_ID: {'n_calls': 9}}
            usage._usage.clear()
            usage._usage.update(copy.deepcopy(seeded_usage))
        originals = (logging.Logger._log, budget._persist_to_disk, layer2_facade._archive_transcript,
                     manager.append_event, llm_dispatch.dispatch_chat)
        db_state = {'value': 'before'}
        monkeypatch.setattr(probe._ProbeSandbox, '_snapshot_database_state',
                            staticmethod(lambda _module: {'value': 'before'}))
        monkeypatch.setattr(database_core, 'reset_sqlite_for_tests',
                            lambda _path: db_state.update(value='during'))
        monkeypatch.setattr(database_core, 'restore_db_state',
                            lambda snapshot: db_state.clear() or db_state.update(snapshot))
        real_enter = probe.ExitStack.enter_context
        calls = {'count': 0}

        def fail_nth(stack, context):
            calls['count'] += 1
            if calls['count'] == fail_at:
                raise RuntimeError(f'enter setup injected at {fail_at}')
            return real_enter(stack, context)

        monkeypatch.setattr(probe.ExitStack, 'enter_context', fail_nth)
        sandbox = probe._ProbeSandbox()
        try:
            with pytest.raises(RuntimeError, match=f'enter setup injected at {fail_at}'):
                sandbox.__enter__()
            with usage._lock:
                assert usage._usage == seeded_usage
            assert db_state == {'value': 'before'}
            assert (logging.Logger._log, budget._persist_to_disk, layer2_facade._archive_transcript,
                    manager.append_event, llm_dispatch.dispatch_chat) == originals
            assert sandbox._tmp is not None and not Path(sandbox._tmp.name).exists()
        finally:
            # This is only a Red-era belt for the old non-transactional enter.
            if sandbox._stack is not None:
                sandbox.__exit__(None, None, None)
            with usage._lock:
                usage._usage.clear()
                usage._usage.update(original_usage)

    def test_sandbox_setup_and_cleanup_errors_both_remain_visible(self, monkeypatch):
        """Rollback continues, preserving the setup error and a cleanup failure chain."""
        import tests.agentic_context.off_baseline_probe as probe
        from lib.tasks_pkg.compaction import _compaction_usage as usage

        with usage._lock:
            original_usage = copy.deepcopy(usage._usage)
            usage._usage[probe._L2_USAGE_CONV_ID] = {'n_calls': 3}
        real_enter = probe.ExitStack.enter_context
        calls = {'count': 0}

        def fail_late(stack, context):
            calls['count'] += 1
            if calls['count'] == 12:
                raise RuntimeError('setup failure retained')
            return real_enter(stack, context)

        def restore_then_fail(module, snapshot):
            with module._lock:
                module._usage.clear()
                module._usage.update(copy.deepcopy(snapshot))
            raise OSError('usage rollback cleanup failure')

        monkeypatch.setattr(probe.ExitStack, 'enter_context', fail_late)
        monkeypatch.setattr(probe._ProbeSandbox, '_restore_usage_state', staticmethod(restore_then_fail), raising=False)
        sandbox = probe._ProbeSandbox()
        try:
            with pytest.raises(RuntimeError, match='setup failure retained') as raised:
                sandbox.__enter__()
            assert 'usage rollback cleanup failure' in str(raised.value.__cause__)
            with usage._lock:
                assert usage._usage == {probe._L2_USAGE_CONV_ID: {'n_calls': 3}}
        finally:
            if sandbox._stack is not None:
                sandbox.__exit__(None, None, None)
            with usage._lock:
                usage._usage.clear()
                usage._usage.update(original_usage)

    @pytest.mark.parametrize('reason', [
        'baseline-not-ancestor', 'ancestry-command-failed', 'tracked-runtime-diff',
        'staged-runtime-diff', 'untracked-source-drift', 'unstaged-command-failed',
        'staged-command-failed', 'status-command-failed', 'lib-tree-command-failed',
        'probe-blob-command-failed', 'tests-package-blob-command-failed',
    ])
    def test_manifest_generation_fails_closed_when_provenance_rejects(self, monkeypatch, reason):
        """Fixture provenance rejects dirty capture inputs and unverifiable committed identities."""
        import tests.agentic_context.off_baseline_probe as probe

        def fake_git(args):
            if args == ['merge-base', '--is-ancestor', probe.BASELINE_COMMIT, 'HEAD']:
                if reason == 'ancestry-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='ancestor unavailable')
                return subprocess.CompletedProcess(
                    ['git', *args], 1 if reason == 'baseline-not-ancestor' else 0, stdout='', stderr='')
            if args == ['diff', '--quiet', '--', *probe.CAPTURE_SOURCE_PATHS]:
                if reason == 'unstaged-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='unstaged unavailable')
                return subprocess.CompletedProcess(['git', *args], 1 if reason == 'tracked-runtime-diff' else 0,
                                                   stdout='', stderr='')
            if args == ['diff', '--cached', '--quiet', '--', *probe.CAPTURE_SOURCE_PATHS]:
                if reason == 'staged-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='staged unavailable')
                return subprocess.CompletedProcess(['git', *args], 1 if reason == 'staged-runtime-diff' else 0,
                                                   stdout='', stderr='')
            if args == ['status', '--porcelain=v1', '-z', '--untracked-files=all', '--',
                        *probe.CAPTURE_SOURCE_PATHS]:
                if reason == 'status-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='status unavailable')
                return subprocess.CompletedProcess(
                    ['git', *args], 0,
                    stdout='?? lib/untracked_capture_source.py\0' if reason == 'untracked-source-drift' else '',
                    stderr='',
                )
            if args == ['rev-parse', 'HEAD:lib']:
                if reason == 'lib-tree-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='lib tree unavailable')
                return subprocess.CompletedProcess(['git', *args], 0, stdout='a' * 40 + '\n', stderr='')
            if args == ['rev-parse', 'HEAD:tests/agentic_context/off_baseline_probe.py']:
                if reason == 'probe-blob-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='probe blob unavailable')
                return subprocess.CompletedProcess(['git', *args], 0, stdout='b' * 40 + '\n', stderr='')
            if args == ['rev-parse', 'HEAD:tests/__init__.py']:
                if reason == 'tests-package-blob-command-failed':
                    return subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='tests package unavailable')
                return subprocess.CompletedProcess(['git', *args], 0, stdout='c' * 40 + '\n', stderr='')
            raise AssertionError(f'unexpected git provenance call: {args}')

        monkeypatch.setattr(probe, '_git', fake_git, raising=False)
        expected = {
            'baseline-not-ancestor': 'does not contain frozen anchor',
            'ancestry-command-failed': 'cannot verify baseline ancestry',
            'tracked-runtime-diff': 'tracked capture-source diff',
            'staged-runtime-diff': 'staged capture-source diff',
            'untracked-source-drift': 'untracked capture-source drift',
            'unstaged-command-failed': 'cannot inspect tracked capture-source diff',
            'staged-command-failed': 'cannot inspect staged capture-source diff',
            'status-command-failed': 'cannot inspect untracked capture-source drift',
            'lib-tree-command-failed': 'cannot resolve capture input lib tree',
            'probe-blob-command-failed': 'cannot resolve capture input probe blob',
            'tests-package-blob-command-failed': 'cannot resolve capture input tests package blob',
        }[reason]
        with pytest.raises(RuntimeError, match=expected):
            probe.compute_manifest({name: b'fixture' for name in probe.ARTIFACT_NAMES})

    def test_untracked_importable_capture_source_is_rejected(self, monkeypatch):
        """A clean commit cannot publish when an untracked module can alter the capture."""
        import tests.agentic_context.off_baseline_probe as probe

        head = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=probe._PROJECT_ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        monkeypatch.setattr(probe, 'BASELINE_COMMIT', head)
        real_git = probe._git

        def ignore_old_global_diff(args):
            if args in (['diff', '--quiet', '--'], ['diff', '--cached', '--quiet', '--']):
                return subprocess.CompletedProcess(['git', *args], 0, stdout='', stderr='')
            return real_git(args)

        monkeypatch.setattr(probe, '_git', ignore_old_global_diff)
        untracked = probe._PROJECT_ROOT / 'lib' / '_off_baseline_untracked_capture_source.py'
        assert not untracked.exists()
        untracked.write_text('CAPTURE_SOURCE_DRIFT = True\n', encoding='utf-8')
        try:
            with pytest.raises(RuntimeError, match='untracked capture-source drift'):
                probe.compute_manifest({name: b'fixture' for name in probe.ARTIFACT_NAMES})
        finally:
            untracked.unlink(missing_ok=True)

    def test_save_rechecks_source_drift_immediately_before_publish(self, monkeypatch, tmp_path):
        """A source file appearing after validation cannot cross the final publish boundary."""
        import tests.agentic_context.off_baseline_probe as probe

        head = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=probe._PROJECT_ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        monkeypatch.setattr(probe, 'BASELINE_COMMIT', head)
        real_git = probe._git

        def ignore_old_global_diff(args):
            if args in (['diff', '--quiet', '--'], ['diff', '--cached', '--quiet', '--']):
                return subprocess.CompletedProcess(['git', *args], 0, stdout='', stderr='')
            return real_git(args)

        monkeypatch.setattr(probe, '_git', ignore_old_global_diff)
        artifacts = {name: f'fixture-{name}'.encode('utf-8') for name in probe.ARTIFACT_NAMES}
        evidence = {
            'archive_db_writes': 0, 'event_external_persist': 0, 'l0_file_writes': 0,
            'network_transport_calls': {'httpx_client_send': 0, 'httpx_async_client_send': 0,
                                        'requests_session_send': 0},
            'project_files_unchanged': True, 'temporary_directory_removed': True,
        }
        monkeypatch.setattr(probe, 'capture_baseline_with_evidence', lambda: (artifacts, evidence))
        real_validate = probe._validate_staged_fixtures
        untracked = probe._PROJECT_ROOT / 'lib' / '_off_baseline_publish_window_source.py'
        assert not untracked.exists()

        def validate_then_introduce_source_drift(staged_dir, captured_evidence):
            real_validate(staged_dir, captured_evidence)
            untracked.write_text('PUBLISH_WINDOW_SOURCE_DRIFT = True\n', encoding='utf-8')

        monkeypatch.setattr(probe, '_validate_staged_fixtures', validate_then_introduce_source_drift)
        try:
            with pytest.raises(RuntimeError, match='untracked capture-source drift'):
                probe.save_fixtures(tmp_path / 'must-not-publish')
        finally:
            untracked.unlink(missing_ok=True)

    def test_httpx_is_declared_as_a_direct_runtime_dependency(self):
        """The probe imports httpx directly, so a clean install cannot rely on mcp's transitive extra."""
        requirements = (Path(__file__).resolve().parents[2] / 'requirements.txt').read_text(encoding='utf-8')
        assert any(line.strip().lower().startswith('httpx>=0.27.1,<1.0.0')
                   for line in requirements.splitlines())

    def test_save_checks_provenance_before_artifact_capture(self, monkeypatch, tmp_path):
        """Dirty provenance must abort before capture or publication begins."""
        import tests.agentic_context.off_baseline_probe as probe

        monkeypatch.setattr(
            probe, '_git',
            lambda args: subprocess.CompletedProcess(['git', *args], 2, stdout='', stderr='git unavailable'),
        )
        monkeypatch.setattr(
            probe, 'capture_baseline_with_evidence',
            lambda: pytest.fail('artifact capture must not start after provenance rejection'),
        )
        with pytest.raises(RuntimeError, match='cannot verify baseline ancestry'):
            probe.save_fixtures(tmp_path / 'must-not-publish')


@pytest.mark.unit
def test_off_byte_identity_with_context_and_langfuse_flags(monkeypatch):
    """TEST-001-01 / AC-001-01: off stays byte-identical under any flag mix.

    Two full captures run under different agentic-context / Langfuse flag
    combinations. For every artifact (Prompt, Tool Schema, L0-L3) the raw
    bytes AND the SHA-256 of both captures must equal each other and the
    frozen off-baseline fixture. The CP-001A mode resolver is part of the
    frozen surface: missing/invalid config must fail closed to ``off``.
    """
    from lib.tasks_pkg.agent_context.activation import resolve_mode

    # fail-closed mode resolution is part of the off contract
    assert resolve_mode({}) == 'off'
    assert resolve_mode({'agenticContextMode': 'off'}) == 'off'
    assert resolve_mode({'agenticContextMode': 'bogus'}) == 'off'
    assert resolve_mode({'agenticContextMode': 123}) == 'off'

    from tests.agentic_context.off_baseline_probe import ARTIFACT_NAMES, capture_baseline

    # The frozen fixture was captured with the login shell zsh; the system
    # prompt embeds $SHELL, so pin it (same discipline as the probe pinning
    # datetime) or byte identity depends on the invoking shell.
    monkeypatch.setenv('SHELL', '/bin/zsh')

    manifest = _load_manifest()
    flag_combos = [
        {'AGENTIC_CONTEXT_MODE': 'off', 'LANGFUSE_ENABLED': '0',
         'LANGFUSE_TRACING_ENABLED': '0'},
        {'AGENTIC_CONTEXT_MODE': 'off', 'LANGFUSE_ENABLED': '1',
         'LANGFUSE_TRACING_ENABLED': '1'},
    ]
    captures = []
    for combo in flag_combos:
        for key, value in combo.items():
            monkeypatch.setenv(key, value)
        captures.append(capture_baseline())

    first, second = captures
    for name in ARTIFACT_NAMES:
        meta = manifest['artifacts'][name]
        fixture_bytes = _load_fixture(meta['filename'])
        for label, capture in (('flags-off', first), ('flags-on', second)):
            assert capture[name] == fixture_bytes, (
                f'{name}: {label} capture differs from frozen off baseline\n'
                f'  capture sha256: {hashlib.sha256(capture[name]).hexdigest()}\n'
                f'  fixture sha256: {meta["sha256"]}')
            assert hashlib.sha256(capture[name]).hexdigest() == meta['sha256']
        assert first[name] == second[name], \
            f'{name}: two off captures under different flags differ in raw bytes'
        assert hashlib.sha256(first[name]).hexdigest() == hashlib.sha256(second[name]).hexdigest()


@pytest.mark.unit
def test_off_mode_activation_hook_inert():
    """F7: the real CP-001A hook, as wired into orchestrator/_run.py, must be
    inert in off mode — identical tool-list object, no Context tools, no
    token counting, no usage-cache invalidation, zero network.

    The first assertion is a wiring guard: ``_run.py`` must invoke the hook
    BEFORE computing ``_tools_this_round``. The rest drives the seam with
    the exact orchestrator call signature under blocked transports.
    """
    src = (Path(__file__).resolve().parents[2]
           / 'lib' / 'tasks_pkg' / 'orchestrator' / '_run.py').read_text(encoding='utf-8')
    assert src.index('maybe_activate_context_tools') < src.index('_tools_this_round = tool_list')

    from lib.tasks_pkg.agent_context.activation import maybe_activate_context_tools
    from lib.token_counter import usage_cache

    conv_id = 'conv_off_hook_inert'
    messages = [{'role': 'user', 'content': 'hi'}]
    tool_list = [{
        'type': 'function',
        'function': {
            'name': 'read_files', 'description': 'd',
            'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        },
    }]
    task = {
        'id': 'task_off_hook_inert', 'convId': conv_id, 'status': 'running',
        'aborted': False, 'config': {'agenticContextMode': 'off'},
        'messages': messages, '_tool_schema': tool_list,
    }
    usage_cache.record_usage(conv_id, prompt_tokens=99999, model='gpt-4o-mini',
                             message_count=len(messages), messages=messages)
    network_calls = {'count': 0}

    def _blocked(*args, **kwargs):
        network_calls['count'] += 1
        raise AssertionError('external network transport reached')

    def _forbidden_count_tokens(*args, **kwargs):
        pytest.fail('off mode reached lib.token_counter.api.count_tokens')

    def _forbidden_invalidate(*args, **kwargs):
        pytest.fail('off mode reached usage_cache.invalidate')

    try:
        # The seam call runs under blocked transports AND with the token
        # counter / usage-cache invalidate wired to pytest.fail: off mode
        # must be provably inert, not just "happens not to call" them.
        with patch('httpx.Client.send', _blocked), \
             patch('httpx.AsyncClient.send', _blocked), \
             patch('requests.Session.send', _blocked), \
             patch('lib.token_counter.api.count_tokens', _forbidden_count_tokens), \
             patch('lib.token_counter.usage_cache.invalidate', _forbidden_invalidate):
            new_tools, has_real, cap = maybe_activate_context_tools(
                task=task, cfg=task['config'], tool_list=tool_list,
                has_real_tools=True, max_tool_rounds=50,
                model='gpt-4o-mini', messages=messages)
        assert new_tools is tool_list
        assert [t['function']['name'] for t in new_tools] == ['read_files']
        assert has_real is True and cap == 50
        assert task['_agenticContextState'] == 'INACTIVE'
        assert task['_agenticContextActivationReason'] == 'MODE_OFF'
        assert task['_agenticContextEstimatedInputTokens'] is None
        assert task['_tool_schema'] is tool_list
        # off must neither count tokens nor invalidate the usage cache
        assert usage_cache._lookup(conv_id) is not None
        assert network_calls['count'] == 0
    finally:
        # Cleanup stays OUTSIDE the patch scope: invalidate is wired to
        # pytest.fail inside it, so the real function must run here.
        usage_cache.invalidate(conv_id)


@pytest.mark.unit
class TestSchedulerIsolation:
    """Codex fourth-round: the test bootstrap must not leave a live
    ``daily-report-scheduler`` thread. A live one writes ``logs/app.log``
    ~60s after import (``_scheduler_loop`` sleeps 60s then backfills),
    which breaks the off-byte ``project_state`` fail-closed snapshots."""

    def test_bootstrap_disables_daily_report_scheduler(self):
        import threading
        os.environ['TOFU_DISABLE_SCHEDULER'] = '1'
        from lib.daily_report import scheduler as _sched
        assert _sched._scheduler_started is False, (
            'daily-report scheduler started despite TOFU_DISABLE_SCHEDULER=1')
        names = [t.name for t in threading.enumerate()]
        assert 'daily-report-scheduler' not in names, (
            'daily-report-scheduler thread present in the test process')
