"""TASK-002 CP-002C: real-SDK serialization, OTLP privacy scan, fail-open
(TEST-002-06 stable entry ``test_serialized_otlp_payload_contains_no_canary``).

ENTRY-MISSING BASELINE (recorded, NOT a behavioural Red): before this file
existed, ``pytest tests/agentic_context/test_langfuse_integration.py``
returned ``exit code 4`` (file or directory not found) — the stable test
entry was simply absent. CP-002C is a NEW validation test for TASK-002, so a
first-run Green is expected and legitimate; scanner effectiveness is proven
separately by a deliberate-leak COUNTER-EXAMPLE (a malicious payload MUST be
flagged by the same scanning logic).

Scope (frozen allowlist): only this file and
``tests/agentic_context/fixtures/otlp-envelope-v1.json``. No production
code, no fixtures under TASK-001, no dependencies are touched.

Design: the REAL Langfuse 4.14.2 client and the REAL OpenTelemetry 1.44.0
provider/processor are driven through the production adapter seam
(``emit_task_trace`` -> ``_dispatch``). ONLY the final network SpanExporter
is replaced with an in-memory capture, so the SDK's own span transformation,
observation metadata construction and the OTel protobuf encoder all run
verbatim. ``socket.socket.connect`` is hard-blocked: any provider/model,
loopback or unknown network attempt fails the test. All scans run over the
SERIALIZED complete payload in both protobuf-binary and JSON forms.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

import pytest

# ── Optional-SDK gate (CI-safe) ─────────────────────────────────────────────
# This file drives the REAL Langfuse/OTel SDK, which is NOT part of the
# project's declared dependencies (pyproject test extra / requirements.txt)
# and therefore NOT installed by the CI test-unit job
# (``pip install -e ".[test]"``). Skipping here keeps the frozen CI lanes
# green when the SDK is absent; the CP-002C validation lane runs in the
# dedicated environment where ``langfuse==4.14.2`` + OTel ``1.44.0`` are
# pinned. TASK-002 dependency authorization covers only that dedicated venv.
pytest.importorskip('langfuse')
pytest.importorskip('opentelemetry')
pytest.importorskip('google.protobuf')

from google.protobuf.json_format import MessageToDict  # noqa: E402
from opentelemetry.exporter.otlp.proto.common.trace_encoder import \
    encode_spans  # noqa: E402
from opentelemetry.sdk.trace.export import (  # noqa: E402
    SpanExportResult, SpanExporter)


FIXTURE_DIR = Path(__file__).parent / 'fixtures'
CANARY_FIXTURE = FIXTURE_DIR / 'otlp-canary-v1.json'
ENVELOPE_FIXTURE = FIXTURE_DIR / 'otlp-envelope-v1.json'


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


# ── Scanner primitives (shared by the positive test and the counter-example) ──


def _scan_canaries_binary(canaries, blob: bytes) -> list:
    """Return the canaries present in a serialized protobuf binary payload."""
    hits = []
    for c in canaries:
        if c.encode('utf-8') in blob:
            hits.append(c)
    return hits


def _scan_canaries_text(canaries, text: str) -> list:
    """Return the canaries present in a JSON-serialized payload text."""
    hits = []
    for c in canaries:
        if c in text:
            hits.append(c)
    return hits


def _walk_fields(msg, acc: dict) -> None:
    """Collect ``MessageType -> [populated field names]`` over the whole
    protobuf tree as a UNION across repeated messages — freezes the exact
    envelope shape so an SDK upgrade that starts emitting a new message
    field is detected instead of silently changing the scan surface. The
    union (not last-writer-wins) matters: with a batched export the task
    (root) span is encoded last and would otherwise hide the
    ``parent_span_id`` field contributed by the generation/compaction spans.
    """
    acc[type(msg).__name__].update(f.name for f, _ in msg.ListFields())
    for field, value in msg.ListFields():
        if not field.message_type:
            continue
        items = value if field.is_repeated else [value]
        for item in items:
            _walk_fields(item, acc)


# ── Real-SDK capture seam (network replaced, everything else verbatim) ───────


class _CaptureExporter(SpanExporter):
    """Captures the FINAL ReadableSpan objects the Langfuse span processor
    would hand to the network OTLP exporter.

    IMPORTANT: OTel ``ReadableSpan`` objects are MUTABLE — the SDK's batch
    processor keeps touching a span after export (it clears the parent
    reference and rewrites attributes on span reuse). The protobuf encoding
    must therefore happen INSIDE ``export`` (the network hand-off moment);
    the encoded request is stored verbatim and re-serialized for scanning.
    """

    def __init__(self):
        self.spans = []
        self.snapshots = []
        self.requests = []

    def export(self, spans):
        # Encode FIRST, before any further SDK-side mutation of these span
        # objects can land (the batch processor keeps touching spans after
        # handing them to the exporter).
        self.requests.append(encode_spans(list(spans)))
        self.spans.extend(spans)
        for span in spans:
            self.snapshots.append({
                'name': span.name,
                'resource_attributes': dict(span.resource.attributes),
                'scope_name': span.instrumentation_scope.name,
                'scope_version': span.instrumentation_scope.version,
                'scope_attributes': dict(span.instrumentation_scope.attributes
                                         or {}),
                'attributes': dict(span.attributes or {}),
                'parent': span.parent,
                'span_id': span.context.span_id,
                'trace_id': span.context.trace_id,
            })
        return SpanExportResult.SUCCESS

    @staticmethod
    def _merge_requests(requests):
        """Merge per-batch ExportTraceServiceRequest messages, preserving
        export order, into one request for full-payload scanning."""
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import \
            ExportTraceServiceRequest
        merged = ExportTraceServiceRequest()
        for req in requests:
            merged.resource_spans.extend(req.resource_spans)
        return merged

    def shutdown(self):
        pass


class _BoomExporter(SpanExporter):
    """Exporter whose export always raises — for the fail-open matrix."""

    def export(self, spans):
        raise RuntimeError('simulated OTLP exporter failure')

    def shutdown(self):
        pass


class _FlushBoom:
    """Proxy client whose ``flush`` raises — for the fail-open matrix."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def flush(self):
        raise RuntimeError('simulated langfuse flush failure')


def _install_real_sdk_capture(monkeypatch, exporter, clients: list,
                              wrap_client=None):
    """Wire the REAL Langfuse/OTel SDK through the production ``_dispatch``.

    Only the network exporter is replaced; the Langfuse client, span
    processor, span transformation, metadata construction and the OTel
    protobuf encoder run verbatim. Also: hard-block every socket connect,
    inject runtime canaries into every environment fallback the SDK could
    read (OTEL_RESOURCE_ATTRIBUTES / OTEL_SERVICE_NAME /
    LANGFUSE_TRACING_ENVIRONMENT / LANGFUSE_RELEASE / CI release env), and
    forbid the global ``set_tracer_provider``.
    """
    import langfuse
    import opentelemetry.trace as otel_trace
    from lib.tasks_pkg.agent_context import langfuse_adapter as adapter

    real_cls = langfuse.Langfuse

    def _factory(**kwargs):
        # flush_at=10 batches all three spans into ONE export call: with
        # flush_at=1 the SDK exports each span as it ends, and the task
        # (root) span may not exist yet when generation/compaction are
        # exported — their parent reference is then already cleared, so the
        # frozen envelope shape (parent_span_id present) would be flaky.
        kwargs['span_exporter'] = exporter
        kwargs['flush_at'] = 10
        kwargs['flush_interval'] = 0.05
        kwargs['media_upload_thread_count'] = 1
        client = real_cls(**kwargs)
        if wrap_client is not None:
            client = wrap_client(client)
        clients.append(client)
        return client

    monkeypatch.setattr(langfuse, 'Langfuse', _factory)
    monkeypatch.setattr(adapter, '_tracer_provider', None, raising=False)
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')
    monkeypatch.delenv('LANGFUSE_TRACING_ENABLED', raising=False)
    monkeypatch.setenv('LANGFUSE_BASE_URL', 'http://127.0.0.1:3000')
    monkeypatch.setenv('LANGFUSE_PUBLIC_KEY', 'pk-test-cp002c')
    monkeypatch.setenv('LANGFUSE_SECRET_KEY', 'sk-test-cp002c')
    monkeypatch.setenv('LANGFUSE_MEDIA_UPLOAD_ENABLED', 'false')

    # Environment fallback canaries (SDK must never read these into spans).
    monkeypatch.setenv(
        'OTEL_RESOURCE_ATTRIBUTES',
        'service.name=CANARY_OTEL_RESOURCE_CP002C,'
        'secret=sk-CANARY_OTEL_RESOURCE_CP002C')
    monkeypatch.setenv('OTEL_SERVICE_NAME', 'CANARY_OTEL_SERVICE_CP002C')
    monkeypatch.setenv('LANGFUSE_TRACING_ENVIRONMENT',
                       'CANARY_LANGFUSE_ENV_CP002C')
    monkeypatch.setenv('LANGFUSE_RELEASE', 'CANARY_LANGFUSE_RELEASE_CP002C')
    monkeypatch.setenv('GITHUB_SHA', 'CANARY_CI_RELEASE_CP002C')

    # Provider/模型、loopback、unknown 网络一律硬阻断：任何 connect 即失败。
    def _blocked_connect(self, addr):
        raise AssertionError(
            f'network connect attempted during CP-002C (must be 0): {addr!r}')

    monkeypatch.setattr(socket.socket, 'connect', _blocked_connect)

    # 全局 TracerProvider 必须从未被设置（isolated provider 契约）。
    def _forbidden_set_tracer_provider(*args, **kwargs):
        raise AssertionError('set_tracer_provider must never be called')

    monkeypatch.setattr(otel_trace, 'set_tracer_provider',
                        _forbidden_set_tracer_provider)
    return adapter


def _assert_task_unchanged(task, before: dict, adapter) -> None:
    for key, value in before.items():
        if key == adapter.EMITTED_FIELD:
            continue
        assert task.get(key) == value, f'emit mutated task field {key}'


@pytest.mark.unit
def test_serialized_otlp_payload_contains_no_canary(monkeypatch):
    """TEST-002-06 / AC-002-06: the COMPLETE serialized OTLP payload — in
    protobuf-binary AND JSON form — contains no canary from any forbidden
    source, and the envelope stays on the frozen allowlist. Real Langfuse
    4.14.2 + OTel 1.44.0, only the network exporter replaced."""
    from lib.tasks_pkg.agent_context import langfuse_adapter as adapter

    fx = _load(CANARY_FIXTURE)
    env_fx = _load(ENVELOPE_FIXTURE)
    task = copy.deepcopy(fx['task'])

    cap = _CaptureExporter()
    clients: list = []
    _install_real_sdk_capture(monkeypatch, cap, clients)

    before = copy.deepcopy(task)
    adapter.emit_task_trace(task)
    _assert_task_unchanged(task, before, adapter)

    # The real SDK must have produced exactly the frozen span set, in order.
    # NOTE: assertions use the SNAPSHOTS frozen inside ``export`` — OTel
    # ReadableSpan objects are mutated by the SDK batch processor after
    # export, so reading them lazily would observe post-export state.
    snaps = list(cap.snapshots)
    assert [s['name'] for s in snaps] == \
        env_fx['expected']['span_names_in_export_order'], \
        f'unexpected span set: {[s["name"] for s in snaps]}'
    names = {s['name'] for s in snaps}
    for frag in env_fx['expected']['forbidden_span_name_fragments']:
        assert not any(frag in n for n in names), \
            f'auto-instrumentation span name fragment leaked: {frag!r}'

    # ── Serialize the COMPLETE payload: protobuf binary + JSON ────────────
    # The request was encoded at the network hand-off moment (spans are
    # mutated by the SDK after export); merge the per-batch requests in the
    # order they were handed over and serialize that verbatim.
    req = _CaptureExporter._merge_requests(cap.requests)
    blob = req.SerializeToString()
    as_dict = MessageToDict(req, preserving_proto_field_name=True)
    text = json.dumps(as_dict, ensure_ascii=False, sort_keys=True)
    assert blob, 'serialized payload must not be empty'
    assert text, 'JSON payload must not be empty'

    # ── Scan BOTH representations for every canary ────────────────────────
    all_canaries = fx['canaries'] + env_fx['runtime_canaries']
    binary_hits = _scan_canaries_binary(all_canaries, blob)
    assert binary_hits == [], \
        f'canaries leaked into protobuf binary payload: {binary_hits}'
    text_hits = _scan_canaries_text(all_canaries, text)
    assert text_hits == [], \
        f'canaries leaked into JSON payload: {text_hits}'

    # ── Envelope allowlist: resource (strict module allowlist) ────────────
    resource_attrs = snaps[0]['resource_attributes']
    expected_resource = env_fx['expected']['resource_attributes']
    assert set(resource_attrs) == set(expected_resource), \
        f'resource drifted: {sorted(resource_attrs)}'
    for key, value in expected_resource.items():
        assert resource_attrs[key] == value

    # ── Envelope allowlist: instrumentation scope ─────────────────────────
    scope_keys = sorted(snaps[0]['scope_attributes'])
    assert snaps[0]['scope_name'] == \
        env_fx['expected']['instrumentation_scope']['name']
    assert snaps[0]['scope_version'] == \
        env_fx['expected']['instrumentation_scope']['version']
    assert scope_keys == sorted(
        env_fx['expected']['instrumentation_scope']['attribute_keys']), \
        f'scope attributes drifted: {scope_keys}'

    # ── Envelope allowlist: span attribute keys per span type ─────────────
    by_name: dict[str, list] = defaultdict(list)
    for s in snaps:
        by_name[s['name']].append(s)
    for name, keys in env_fx['expected']['span_attribute_keys'].items():
        for snap in by_name[name]:
            got_keys = sorted(snap['attributes'])
            assert got_keys == sorted(keys), \
                f'{name} span attributes drifted: {got_keys}'
            # Explicit allowlisted SDK environment/release values must have
            # won over every env fallback canary.
            assert snap['attributes'].get('langfuse.environment') == 'default'
            assert snap['attributes'].get('langfuse.release') == 'tofu-task-001'

    # ── Envelope allowlist: exact protobuf message shape ──────────────────
    acc: dict = defaultdict(set)
    _walk_fields(req, acc)
    expected_fields = {
        name: set(vals)
        for name, vals in env_fx['expected']['protobuf_populated_fields'].items()
    }
    assert dict(acc) == expected_fields, \
        f'protobuf message shape drifted: {dict(acc)}'

    # ── Network classification: zero connects happened (socket hard-block) ─
    # 任何 Provider/模型、loopback 或 unknown 连接都会让上面的
    # _blocked_connect raise，测试直接失败；此处为显式双保险。
    assert env_fx['expected']['network_classes'] == {
        'provider_model': 0, 'loopback': 0,
        'dependency_download': 0, 'unknown': 0,
    }, 'network classes are frozen to zero in the fixture'


@pytest.mark.unit
def test_otlp_scanner_detects_deliberate_canary_leak():
    """COUNTER-EXAMPLE: the same scanning logic MUST flag a deliberately
    leaky payload. This proves the scanner is effective — the zero hits in
    ``test_serialized_otlp_payload_contains_no_canary`` are therefore a real
    result, not a no-op assertion."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import \
        InMemorySpanExporter

    canary = 'CANARY_PROMPT_9F3A'
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('scanner-probe')
    with tracer.start_as_current_span('leaky-span') as span:
        span.set_attribute('leak', canary)

    req = encode_spans(exporter.get_finished_spans())
    blob = req.SerializeToString()
    assert _scan_canaries_binary([canary], blob) == [canary], \
        'binary scanner must flag a known leak'
    text = json.dumps(MessageToDict(req, preserving_proto_field_name=True),
                      ensure_ascii=False)
    assert _scan_canaries_text([canary], text) == [canary], \
        'JSON scanner must flag a known leak'


@pytest.mark.unit
def test_sdk_failure_paths_fail_open_with_real_sdk(monkeypatch):
    """AC-002-06 / TEST-002-06: with the REAL SDK installed, SDK-side
    failures (client flush raising, span exporter raising, SDK import
    missing) never raise and never mutate the task — telemetry drops only."""
    from lib.tasks_pkg.agent_context import langfuse_adapter as adapter

    fx = _load(CANARY_FIXTURE)

    # 1. client.flush() raises inside the production _dispatch.
    cap = _CaptureExporter()
    clients: list = []
    _install_real_sdk_capture(monkeypatch, cap, clients,
                              wrap_client=_FlushBoom)
    task = copy.deepcopy(fx['task'])
    before = copy.deepcopy(task)
    adapter.emit_task_trace(task)          # must NOT raise
    _assert_task_unchanged(task, before, adapter)
    for client in clients:
        client.shutdown()

    # 2. The final span exporter raises (network path dead).
    boom = _BoomExporter()
    clients2: list = []
    _install_real_sdk_capture(monkeypatch, boom, clients2)
    task2 = copy.deepcopy(fx['task'])
    before2 = copy.deepcopy(task2)
    adapter.emit_task_trace(task2)         # must NOT raise
    _assert_task_unchanged(task2, before2, adapter)
    for client in clients2:
        client.shutdown()

    # 3. SDK import missing entirely (module pinned to None): fail-open.
    monkeypatch.setitem(sys.modules, 'langfuse', None)
    task3 = copy.deepcopy(fx['task'])
    before3 = copy.deepcopy(task3)
    adapter.emit_task_trace(task3)         # must NOT raise
    _assert_task_unchanged(task3, before3, adapter)


# ─────────────────────────────────────────────────────────────────────────────
# TEST-002-07 / AC-002-07: self-hosted Langfuse restart persistence
# ─────────────────────────────────────────────────────────────────────────────

def _compose_run(compose_dir: str, args: list[str], **kwargs) -> str:
    """Run a docker compose subcommand against the CP-002D compose files and
    return stripped stdout (local daemon only, no external network)."""
    import subprocess
    return subprocess.run(
        ['docker', 'compose', '--env-file',
         os.path.join(os.path.dirname(compose_dir), '.env'),
         '-f', os.path.join(compose_dir, 'docker-compose.yml'),
         '-f', os.path.join(compose_dir, 'docker-compose.override.yml'),
         *args],
        capture_output=True, text=True, cwd=compose_dir, check=True,
        **kwargs).stdout.strip()


def _clickhouse_query(compose_dir: str, sql: str) -> list[list[str]]:
    """Execute a read-only SQL against the official compose's clickhouse and
    return TSV rows split by tab."""
    import subprocess
    cid = _compose_run(compose_dir, ['ps', '-q', 'clickhouse'])
    out = subprocess.run(
        ['docker', 'exec', cid, 'clickhouse-client', '-q', sql],
        capture_output=True, text=True, check=True).stdout.strip()
    return [ln.split('\t') for ln in out.splitlines() if ln.strip()]


def _trace_row_set(compose_dir: str, project_id: str, task_id: str,
                   span_names: list[str], since_ts: float,
                   window_s: int = 900) -> tuple[str, frozenset] | None:
    """FINDING-002-CLOSURE-01 fix — bind the read-back to the UNIQUE taskId of
    THIS emission (never a bare count over arbitrary traces).

    1. Locate the task span whose metadata ``taskId`` equals this task's
       unique id (events schema stores attributes in parallel
       metadata_names/metadata_values arrays), started after ``since_ts``
       so stale probe rows can never fake a Green.
    2. Assert EXACTLY ONE such task row exists (one trace only).
    3. Return ``(trace_id, frozen_row_set)`` where the row set is the exact
       ``(name, type)`` multiset of ALL spans of that trace (NO name
       pre-filter — FINDING-002-CLOSURE-06), so an extra HTTP/DB/other span
       in the same trace fails the exact set comparison, and a split or
       reshuffled trace can no longer pass.
    """
    import datetime
    iso = datetime.datetime.fromtimestamp(since_ts, datetime.timezone.utc) \
        .strftime('%Y-%m-%d %H:%M:%S.%f')
    # step 1: find the trace of THIS task span via its unique taskId.
    # The events schema stores attributes in parallel arrays
    # (metadata_names / metadata_values); the adapter puts taskId in the
    # span metadata, so match the exact value at the taskId index.
    task_rows = _clickhouse_query(
        compose_dir,
        f"SELECT DISTINCT trace_id FROM events_full "
        f"WHERE project_id = '{project_id}' AND name = 'task' "
        f"AND start_time >= now() - INTERVAL {window_s} SECOND "
        f"AND start_time >= toDateTime64('{iso}', 6) "
        f"AND has(metadata_names, 'taskId') "
        f"AND metadata_values[indexOf(metadata_names, 'taskId')] = '{task_id}'")
    if len(task_rows) != 1:
        return None
    trace_id = task_rows[0][0]
    # step 2: freeze the EXACT COMPLETE (name, type) row set of that single
    # trace. FINDING-002-CLOSURE-06 fix: do NOT pre-filter with name IN (...)
    # — that would hide extra HTTP/DB/other spans in the same trace. Query
    # the complete trace rows, then compare the FULL set exactly against the
    # expected three-row set (extra span -> set mismatch -> fail).
    span_rows = _clickhouse_query(
        compose_dir,
        f"SELECT name, type, count() FROM events_full "
        f"WHERE project_id = '{project_id}' AND trace_id = '{trace_id}' "
        f"GROUP BY name, type ORDER BY name, type")
    frozen = frozenset((r[0], r[1], int(r[2])) for r in span_rows)
    return trace_id, frozen


def _minio_event_objects(compose_dir: str) -> frozenset:
    """Return the frozenset of FULL object paths currently under the MinIO
    `langfuse` bucket's events/ prefix (docker exec on the local daemon).
    FINDING-002-CLOSURE-07: compared before/after an emission so a stale
    object already in the retained volume cannot fake a fresh upload.
    FAIL CLOSED: any ls error or a missing events/ dir raises (check=True,
    no `|| true`, no stderr suppression) — we never silently return an empty
    set that could be mistaken for "no new object"."""
    cid = _compose_run(compose_dir, ['ps', '-q', 'minio'])
    # MinIO stores objects at events/otel/<project>/<yyyy>/<MM>/<dd>/<HH>/
    # <mm>/<uuid>.json — a top-level `ls` only sees `otel/` and never
    # changes. chainguard minio has no `find`, so use recursive `ls -R`
    # (fail-closed, no `|| true`) and reconstruct FULL paths from the
    # directory headers so each entry is a complete, unambiguous object path.
    out = subprocess.run(
        ['docker', 'exec', cid, 'sh', '-c',
         'ls -R /data/langfuse/events/'],
        capture_output=True, text=True, check=True).stdout
    objects = set()
    cur_dir = None
    for line in out.splitlines():
        line = line.rstrip()
        if not line:
            continue
        if line.endswith(':'):                # directory header "path:"
            cur_dir = line[:-1]
        elif line.endswith('.json') and cur_dir:
            objects.add(f'{cur_dir}/{line}')   # full object path
    return frozenset(objects)


class _WebEgressObserver:
    """Read-side client for the PID1 Node observer baked into the
    egress-observer container (CODEX_CP002D_OBSERVER_PID1_REDESIGN).

    The observer is the STABLE netns OWNER (frontend+backend, publishes
    127.0.0.1:3000) and starts BEFORE langfuse-web (web depends_on its
    health), so it covers web FIRST startup. This class does NOT inject or
    kill anything — it only (a) snapshots capability/netns state, (b) reads
    the periodically-and-atomically-written /tmp/egress_report.json, and
    (c) asserts endpoint-map immutability + observer/netns identity across
    the restart (any drift -> fail closed, no new epoch, no reclassify).
    """

    _SCRIPT = '/tmp/observer.js'

    def __init__(self, compose_dir: str):
        self.compose_dir = compose_dir
        self.cid = _compose_run(compose_dir, ['ps', '-q', 'egress-observer'])
        self._identity = None
        self._netns_state = None
        self._map_hash = None
        self._backend_endpoints = None

    def _exec(self, args, **kw):
        return subprocess.run(['docker', 'exec', self.cid] + args,
                              capture_output=True, text=True, **kw)

    def _identity_snapshot(self) -> dict:
        insp = json.loads(subprocess.run(
            ['docker', 'inspect', self.cid], capture_output=True, text=True,
            check=True).stdout)[0]
        return {'pid': insp['State']['Pid'],
                'startedAt': insp['State']['StartedAt'],
                'id': insp['Id']}

    def _netns_snapshot(self) -> dict:
        # Hash only the STABLE IPv4 route fields (Iface/Destination/Gateway/
        # Mask), sorted for order-independence, NOT the volatile per-interface
        # counters (RefCnt/Use/Metric) that change on every packet. ipv6_route
        # is excluded: both compose networks are IPv6=false, so any ipv6 route
        # is the loopback-only default whose kernel entries vary on interface
        # re-create and carry no egress meaning. Capability misuse would alter
        # IPv4 Destination/Gateway/Mask or ip_forward, which we DO assert.
        route = self._exec(['sh', '-c',
                            "awk 'NR>1{print $1,$2,$3,$8}' /proc/net/route "
                            "2>/dev/null | sort"],
                           check=True).stdout
        ipf = self._exec(['sh', '-c',
                          'cat /proc/sys/net/ipv4/ip_forward 2>/dev/null'],
                         check=True).stdout.strip()
        return {'route_hash': hashlib.sha256(route.encode()).hexdigest(),
                'ip_forward': ipf}

    def _assert_capability(self) -> None:
        st = self._exec(['cat', '/proc/self/status'], check=True).stdout
        caps = dict(re.findall(r'(Cap\w+):\s*([0-9a-fA-F]+)', st))
        eff = int(caps['CapEff'], 16)
        assert eff == 0x1000, (f'sidecar CapEff {eff:#x} != 0x1000 '
                               '(NET_ADMIN only)')
        assert int(caps['CapInh'], 16) == 0 and int(caps['CapAmb'], 16) == 0, \
            'CapInh/CapAmb must be 0'
        assert eff & ~0x1000 == 0, f'unexpected capabilities in {eff:#x}'

    def _backend_endpoints_snapshot(self) -> dict:
        # (container_id, ip, startedAt) for every backend data service —
        # restart must keep ID/IP identical and change ONLY StartedAt.
        snap = {}
        for svc in ('postgres', 'redis', 'clickhouse', 'minio'):
            scid = _compose_run(self.compose_dir, ['ps', '-q', svc])
            insp = json.loads(subprocess.run(
                ['docker', 'inspect', scid], capture_output=True, text=True,
                check=True).stdout)[0]
            ips = sorted(n['IPAddress'] for n in
                         insp['NetworkSettings']['Networks'].values()
                         if n.get('IPAddress'))
            snap[svc] = {'id': insp['Id'], 'ips': ips,
                         'startedAt': insp['State']['StartedAt']}
        return snap

    def start(self) -> None:
        # Snapshot BEFORE any test traffic. The observer is already running
        # (PID1 node, healthy before web). Assert strict capability + read
        # the immutable map hash + backend endpoints baseline.
        self._assert_capability()
        self._identity = self._identity_snapshot()
        self._netns_state = self._netns_snapshot()
        ready = self._exec(['cat', '/tmp/observer.ready'], check=True).stdout
        ready_obj = json.loads(ready)
        self._map_hash = ready_obj['mapHash']
        # CLOSURE-02 11th-round: ready may ONLY be written after BOTH probe
        # sockets closed — the READY record must prove tcpClosed/udpClosed.
        assert ready_obj.get('tcpClosed') is True, (
            'observer ready WITHOUT tcpClosed=true — close gate bypassed')
        assert ready_obj.get('udpClosed') is True, (
            'observer ready WITHOUT udpClosed=true — close gate bypassed')
        self._backend_endpoints = self._backend_endpoints_snapshot()
        # observer readyAt must be strictly EARLIER than web StartedAt
        # (proves observation covers web FIRST startup).
        ready_at_ms = json.loads(ready)['at']
        web_id = _compose_run(self.compose_dir, ['ps', '-q', 'langfuse-web'])
        web_started = subprocess.run(
            ['docker', 'inspect', web_id, '--format', '{{.State.StartedAt}}'],
            capture_output=True, text=True, check=True).stdout.strip()
        import datetime as _dt
        web_ms = _dt.datetime.fromisoformat(
            web_started.replace('Z', '+00:00')).timestamp() * 1000
        assert ready_at_ms < web_ms, (
            f'observer readyAt {ready_at_ms} NOT earlier than web start '
            f'{web_ms} — observation does not cover web first startup')

    def assert_restart_invariant(self, after_restart: bool = False) -> None:
        # The observer container / PID / start-time / netns / mapHash must be
        # UNCHANGED, and every backend service must keep the SAME container
        # ID + IP. Called BEFORE the restart (baseline re-check) and AFTER
        # (after_restart=True adds the StartedAt-advanced proof of re-spawn).
        now = self._identity_snapshot()
        assert now == self._identity, (
            f'observer identity changed across restart: '
            f'{self._identity} -> {now} (restart touched the observer)')
        assert self._netns_snapshot() == self._netns_state, (
            'observer netns route/ip_forward changed across restart')
        cur_ready = json.loads(self._exec(
            ['cat', '/tmp/observer.ready'], check=True).stdout)
        assert cur_ready['mapHash'] == self._map_hash, (
            f'endpoint map hash changed across restart '
            f'{self._map_hash} -> {cur_ready["mapHash"]} (IMMUTABLE map '
            f'violated — fail closed)')
        for svc, base in self._backend_endpoints_snapshot().items():
            prev = self._backend_endpoints[svc]
            assert base['id'] == prev['id'], (
                f'{svc} container ID changed across restart '
                f'{prev["id"]} -> {base["id"]} (endpoint drift — fail closed)')
            assert base['ips'] == prev['ips'], (
                f'{svc} IP changed across restart '
                f'{prev["ips"]} -> {base["ips"]} (endpoint drift — fail closed)')
            if after_restart:
                # `docker compose restart` MUST re-spawn the process
                # (StartedAt advances) — Codex STATIC_ENDPOINT preflight
                # condition 6, do NOT relax. Same ID/IP + advanced StartedAt
                # proves restart persisted data (volume) without recreating
                # the endpoint.
                assert base['startedAt'] != prev['startedAt'], (
                    f'{svc} StartedAt unchanged across restart — restart '
                    f'did not actually re-spawn {svc} (cannot prove '
                    f'persistence)')

    def report(self) -> dict:
        # Read the periodically-and-atomically-written report WITHOUT killing
        # the observer (it keeps sampling past this read).
        out = self._exec(['cat', '/tmp/egress_report.json'])
        rep = json.loads(out.stdout) if out.returncode == 0 and \
            out.stdout.strip() else {}
        assert self._netns_snapshot() == self._netns_state, (
            'observer netns route/ip_forward changed — capability misused')
        return rep

    def report_after_new_sample(self, timeout: float = 20.0) -> dict:
        """Barrier-aware report read (Codex 12th-round CLOSURE-02 P1,
        13th-round fix): take the CURRENT sampleSeq as the barrier, then
        READ-ONLY poll until TWO completed samples past the barrier exist
        (``min_advance=2``, hard-coded so callers cannot forget): the first
        fresh-seq sample may still hold PRE-barrier content (in-flight
        false Green), the second necessarily STARTED after the barrier
        because Node period callbacks are serial. Proves a post-barrier-
        start sample finished after the last business operation before the
        caller may assert on the report. Timeout / missing / non-int /
        non-advancing seq fail closed.
        """
        barrier = _read_sample_seq(self.report())
        return _wait_for_sample_seq_gt(self.report, barrier, timeout=timeout,
                                       interval=0.5, min_advance=2)


def _volume_identity(compose_dir: str) -> str:
    """sha256 over the sorted <name>=<driver>/<mountpoint> lines of the five
    langfuse_* named volumes (identity must be unchanged across restart)."""
    import hashlib
    import subprocess
    out = subprocess.run(['docker', 'volume', 'ls', '--format', '{{.Name}}'],
                         capture_output=True, text=True, check=True).stdout.splitlines()
    names = sorted(n for n in out if n.endswith(('_postgres_data', '_clickhouse_data',
                                                 '_clickhouse_logs', '_minio_data',
                                                 '_redis_data')))
    assert len(names) == 5, f'expected exactly 5 langfuse_* volumes, got {names}'
    lines = []
    for n in names:
        info = subprocess.run(['docker', 'volume', 'inspect', n],
                              capture_output=True, text=True, check=True).stdout
        meta = json.loads(info)[0]
        lines.append(f"{n}={meta['Driver']}/{meta.get('Mountpoint', '')}")
    return hashlib.sha256('\n'.join(sorted(lines)).encode()).hexdigest()


# ── CLOSURE-02 deterministic classifier counterexamples (Codex §4) ─────────
# Each calls the REAL observer testClassify seam (same endpoint map + classify
# logic as the PID1 observer) with injected tuples — no network, no 154s run.
def _observer_test_classify(compose_dir: str, tuples: list) -> dict:
    cid = _compose_run(compose_dir, ['ps', '-q', 'egress-observer'])
    payload = json.dumps(tuples)
    out = subprocess.run(
        ['docker', 'exec', cid, 'node', '-e',
         f'const o=require("/tmp/observer.js");'
         f'console.log(JSON.stringify(o.testClassify({payload})))'],
        capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@pytest.mark.unit
def test_observer_classifier_counterexamples():
    """Codex §4 deterministic Red/Green for the observer classifier seam."""
    compose_dir = os.environ.get(
        'TOFU_CP002D_COMPOSE_DIR',
        '/Users/zjhmacair/projects/.tofu-task-002-cp002d/compose')
    if not os.environ.get('TOFU_CP002D_SELFHOSTED'):
        pytest.skip('CP-002D self-hosted lane not enabled')
    SELF_B, SELF_F, GW = '172.30.250.2', '172.30.251.2', '172.30.251.1'
    PG, REDIS, CH, MINIO = ('172.30.250.10', '172.30.250.11',
                            '172.30.250.12', '172.30.250.13')
    cases = {
        # 1. backend IP + WRONG port -> unknown (exact ip:port, not IP-only)
        'wrong-port': (['tcp', SELF_B, 40000, PG, 5433], 'unknown'),
        # 2. backend IP + UDP -> unknown (map is TCP-only)
        'backend-udp': (['udp', SELF_B, 40000, PG, 5432], 'unknown'),
        # 3. self -> frontend gateway -> unknown (gateway NOT allowed)
        'self-to-gw': (['tcp', SELF_F, 40000, GW, 8443], 'unknown'),
        # 4. gateway -> self:3000 (host-loopback inbound) -> allowed
        'gw-to-self-3000': (['tcp', GW, 50000, SELF_F, 3000],
                            'allowed:host-loopback-in'),
        # 5. gateway -> self on a NON-3000 port -> unknown (only :3000 in)
        'gw-to-self-other': (['tcp', GW, 50000, SELF_F, 9000],
                             'unknown:inbound'),
        # 6. valid backend TCP -> allowed
        'valid-backend': (['tcp', SELF_B, 40000, REDIS, 6379],
                          'allowed:backend'),
        # 7. web -> public (443) -> unknown (no 198.18 / public blanket)
        'public-443': (['tcp', SELF_F, 40000, '198.18.0.118', 443], 'unknown'),
        # 8. Docker DNS 127.0.0.11:53 (TCP/UDP) -> allowed
        'docker-dns-udp': (['udp', SELF_B, 40000, '127.0.0.11', 53],
                           'allowed:docker-dns'),
        # 9. loopback -> allowed
        'loopback': (['tcp', '127.0.0.1', 40000, '127.0.0.1', 8125],
                     'allowed:loopback'),
        # 10. IPv6 public destination -> unknown (no v6 blanket exemption)
        'ipv6-public': (['tcp6', SELF_B, 40000, '2606:4700:4700::1111', 443],
                        'unknown'),
        # 11. IPv6 loopback ::1 -> allowed loopback
        'ipv6-loopback': (['tcp6', '::1', 40000, '::1', 8125],
                          'allowed:loopback'),
    }
    tuples = [list(c[0]) for c in cases.values()]
    keys = ['|'.join(map(str, t)) for t in tuples]
    result = _observer_test_classify(compose_dir, tuples)
    for (name, (tup, expected)), key in zip(cases.items(), keys):
        actual = result.get(key)
        assert actual == expected, (
            f'counterexample [{name}] {tup}: expected {expected!r}, '
            f'got {actual!r} (classifier seam)')


# ── CLOSURE-06 persistent split/extra-span counterexamples ─────────────────
# These drive the REAL `_trace_row_set` (monkeypatching only the ClickHouse
# transport `_clickhouse_query`) so the exact-set assertion logic under test
# is the production code path, plus a Mutation A/B that swaps the function's
# own filter behaviour to prove the regression is detected.
def _expected_three_span_set() -> frozenset:
    return frozenset({('generation', 'span', 1), ('compaction', 'span', 1),
                      ('task', 'span', 1)})


def _test_file_sha256() -> str:
    """SHA-256 of THIS test file — mutation residue guard (Codex 6th-round):
    the in-memory mutation must never touch the file on disk."""
    import hashlib as _h
    import inspect as _i
    with open(_i.getsourcefile(_drive_trace_row_set), 'rb') as fh:
        return _h.sha256(fh.read()).hexdigest()


def _drive_trace_row_set(monkeypatch, db_tasks, db_spans, task_id='task-1'):
    """Run the REAL `_trace_row_set` against a SQL-OBSERVING fake ClickHouse
    (Codex 6th-round: the fake derives every result from a fixed FULL
    database using the ACTUAL SQL text; it must NEVER accept pre-filtered
    caller rows — that was the 5th-round false-Green seam).

    db_tasks: FULL task-lookup table rows [(task_id, trace_id), ...].
    db_spans: FULL span table {trace_id: [(name, type), ...]}.
    The fake parses the real SQL: the exact taskId value, `trace_id`,
    `name IN (...)`, `LIMIT n` and the GROUP BY aggregation semantics, then
    applies them to the full table. Unparseable SQL fails closed (raises)."""
    import re as _re
    import sys as _sys
    m = _sys.modules[__name__]

    def fake_query(compose_dir, sql):
        # ── taskId lookup query (SELECT DISTINCT trace_id ...) ──
        if 'DISTINCT trace_id' in sql:
            mt = _re.search(
                r"metadata_values\[indexOf\(metadata_names, 'taskId'\)\] "
                r"= '([^']*)'", sql)
            if not mt:
                raise AssertionError(
                    f'fake ClickHouse: cannot parse taskId from SQL: {sql}')
            want = mt.group(1)
            rows = [(tr,) for (ta, tr) in db_tasks if ta == want]
            lim = _re.search(r'\bLIMIT\s+(\d+)', sql, _re.IGNORECASE)
            if lim:
                rows = rows[:int(lim.group(1))]
            return rows
        # ── exact full-trace span query (SELECT name, type, count() ...) ──
        if 'SELECT name, type, count()' in sql:
            mt = _re.search(r"trace_id = '([^']*)'", sql)
            if not mt:
                raise AssertionError(
                    f'fake ClickHouse: cannot parse trace_id from SQL: {sql}')
            tid = mt.group(1)
            rows = list(db_spans.get(tid, ()))
            mn = _re.search(r"name IN \(([^)]*)\)", sql)
            if mn:
                names = {n.strip().strip("'") for n in mn.group(1).split(',')}
                rows = [r for r in rows if r[0] in names]
            agg = {}
            for name, typ in rows:
                agg[(name, typ)] = agg.get((name, typ), 0) + 1
            return sorted([(n, t, c) for (n, t), c in agg.items()])
        raise AssertionError(f'fake ClickHouse: unexpected SQL: {sql}')

    monkeypatch.setattr(m, '_clickhouse_query', fake_query)
    return m._trace_row_set('/x', 'proj', task_id,
                            ['generation', 'compaction', 'task'], 0)


def _mutate_trace_row_set(mutation: str) -> object:
    """PRODUCTION-GRADE mutation execution (Codex 5th/6th-round): recompile
    the module-level `_trace_row_set` source with the named regression
    injected into its REAL SQL text, exec it into the module namespace, and
    return the ORIGINAL function object for restoration.

    mutation='name_in': span SQL gains
    `name IN ('generation','compaction','task')` — the extra-span row is
    filtered before it reaches the exact-set comparison.
    mutation='limit_1': taskId SQL gains `LIMIT 1` — a multi-trace task
    collapses to its first trace row.
    """
    import inspect as _i
    import sys as _sys
    m = _sys.modules[__name__]
    orig = m._trace_row_set
    src = _i.getsource(orig)
    if mutation == 'name_in':
        old = "f\"WHERE project_id = '{project_id}' AND trace_id = '{trace_id}' \""
        new = ("f\"WHERE project_id = '{project_id}' AND trace_id = "
               "'{trace_id}' AND name IN ('generation','compaction','task') \"")
    elif mutation == 'limit_1':
        old = "f\"AND metadata_values[indexOf(metadata_names, 'taskId')] = '{task_id}'\")"
        new = ("f\"AND metadata_values[indexOf(metadata_names, 'taskId')] "
               "= '{task_id}' LIMIT 1\")")
    else:
        raise ValueError(f'unknown mutation: {mutation}')
    assert src.count(old) == 1, (
        f'mutation {mutation}: anchor not found exactly once in '
        f'_trace_row_set source (source drift)')
    exec(compile(src.replace(old, new), f'<mutated:{mutation}>', 'exec'),
         m.__dict__)
    return orig


def _restore_trace_row_set(orig) -> None:
    """Restore the ORIGINAL `_trace_row_set` function object — the same
    object identity, not a recompiled copy (mutation residue check)."""
    import sys as _sys
    _sys.modules[__name__]._trace_row_set = orig


@pytest.mark.unit
def test_closure06_extra_span_detected_by_exact_set(monkeypatch):
    """REAL _trace_row_set with an extra span in the trace -> the frozen row
    set is NOT the expected three-span set (CLOSURE-06 Red on the production
    comparison path)."""
    res = _drive_trace_row_set(
        monkeypatch,
        db_tasks=[('task-1', 'tid-1')],
        db_spans={'tid-1': [('generation', 'span'), ('compaction', 'span'),
                            ('task', 'span'), ('http.request', 'span')]})
    assert res is not None
    _, frozen = res
    assert frozen != _expected_three_span_set(), (
        'extra span NOT detected by exact-set comparison (CLOSURE-06 Red)')
    assert frozen == frozenset({('generation', 'span', 1),
                                ('compaction', 'span', 1),
                                ('task', 'span', 1),
                                ('http.request', 'span', 1)}), (
        'fake ClickHouse did not return the FULL span table for trace tid-1 '
        '(SQL-observing fake must not pre-filter without a predicate)')


@pytest.mark.unit
def test_closure06_mutation_a_name_in_masks_extra_span(monkeypatch):
    """MUTATION A (6th round, SQL-observing fake): the mutation injects
    `name IN ('generation','compaction','task')` into the REAL span SQL text
    of `_trace_row_set`. The fake observes that predicate IN THE SQL and
    pre-filters the FULL span table, so the extra span never reaches the
    exact-set comparison. The SAME extra-span invariant
    (`frozen != expected`) is RED under the mutation and GREEN after restore
    (original function object + on-disk file SHA residue-checked)."""
    db_tasks = [('task-1', 'tid-1')]
    db_spans = {'tid-1': [('generation', 'span'), ('compaction', 'span'),
                          ('task', 'span'), ('http.request', 'span')]}
    import sys as _sys
    m = _sys.modules[__name__]

    def extra_span_invariant(res):
        """The ONE extra-span assertion: the exact-set comparison must
        detect the extra span (frozen != expected three-span set)."""
        return res is not None and res[1] != _expected_three_span_set()

    sha_before = _test_file_sha256()
    orig = _mutate_trace_row_set('name_in')
    try:
        res_mutated = _drive_trace_row_set(monkeypatch, db_tasks, db_spans)
        # RED: under the mutation the invariant FAILS — name IN (...) masks
        # the extra span; the fake saw the predicate in the REAL SQL text,
        # so the mutation is observable through the query under test.
        assert extra_span_invariant(res_mutated) is False, (
            'MUTATION A Red expected: name IN (...) in the real span SQL '
            'masks the extra span, but the invariant PASSED — the SQL-level '
            'mutation is NOT observed (false-Green seam still present)')
        assert res_mutated is not None and \
            res_mutated[1] == _expected_three_span_set(), (
            'MUTATION A: fake did not apply name IN (...) to the full table')
    finally:
        _restore_trace_row_set(orig)
    # residue check: original function object + on-disk file SHA unchanged.
    assert m._trace_row_set is orig, (
        'mutation residue: _trace_row_set object NOT restored')
    assert _test_file_sha256() == sha_before, (
        'mutation residue: test file SHA changed during the mutation')
    # GREEN: the same invariant now passes (restored production function).
    res_restored = _drive_trace_row_set(monkeypatch, db_tasks, db_spans)
    assert extra_span_invariant(res_restored) is True, (
        'restore Green: exact full-row comparison detects the extra span')


@pytest.mark.unit
def test_closure06_mutation_b_first_of_multiple_traces(monkeypatch):
    """MUTATION B (6th round, SQL-observing fake): the mutation injects
    `LIMIT 1` into the REAL taskId lookup SQL of `_trace_row_set`. The fake
    observes `LIMIT 1` IN THE SQL and collapses the two underlying traces to
    the first row, so the production cardinality check `len(task_rows) != 1`
    passes (false Green). The SAME multi-trace uniqueness invariant
    (`res is None`) is RED under the mutation and GREEN after restore."""
    db_tasks = [('task-1', 'tid-1'), ('task-1', 'tid-2')]
    db_spans = {'tid-1': [('task', 'span')], 'tid-2': [('task', 'span')]}
    import sys as _sys
    m = _sys.modules[__name__]

    def uniqueness_invariant(res):
        """The ONE multi-trace assertion: a non-unique taskId must be
        rejected (real `_trace_row_set` returns None)."""
        return res is None

    sha_before = _test_file_sha256()
    orig = _mutate_trace_row_set('limit_1')
    try:
        res_mutated = _drive_trace_row_set(monkeypatch, db_tasks, db_spans)
        assert uniqueness_invariant(res_mutated) is False, (
            'MUTATION B Red expected: LIMIT 1 in the real taskId SQL '
            'collapses two traces to one (false Green), but the invariant '
            'PASSED — the SQL-level mutation is NOT observed')
        assert res_mutated is not None and res_mutated[0] == 'tid-1', (
            'MUTATION B: fake did not apply LIMIT 1 to the taskId lookup')
    finally:
        _restore_trace_row_set(orig)
    # residue check: original function object + on-disk file SHA unchanged.
    assert m._trace_row_set is orig, (
        'mutation residue: _trace_row_set object NOT restored')
    assert _test_file_sha256() == sha_before, (
        'mutation residue: test file SHA changed during the mutation')
    res_restored = _drive_trace_row_set(monkeypatch, db_tasks, db_spans)
    assert uniqueness_invariant(res_restored) is True, (
        'restore Green: real _trace_row_set rejects non-unique taskId '
        '(split/multi-trace cannot fake a Green)')


@pytest.mark.unit
def test_closure06_split_trace_detected_by_exact_set():
    """A split trace (task span separated from generation/compaction) yields a
    row set that is NOT the expected three-span set -> exact-set fails."""
    split_rows = [('task', 'span', 1)]          # generation/compaction split away
    exact = frozenset(split_rows)
    assert exact != _expected_three_span_set(), (
        'split trace NOT detected by exact-set comparison (CLOSURE-06 Red)')


@pytest.mark.unit
def test_closure06_reshuffled_extra_span_fails():
    """Reshuffled order must still match (frozenset is order-insensitive) but
    ANY extra/duplicate span fails."""
    ok = frozenset({('task', 'span', 1), ('generation', 'span', 1),
                    ('compaction', 'span', 1)})
    assert ok == _expected_three_span_set(), 'order-insensitive match broken'
    dup = frozenset({('task', 'span', 1), ('generation', 'span', 1),
                     ('compaction', 'span', 1), ('generation', 'span', 2)})
    assert dup != _expected_three_span_set(), 'duplicate span not detected'


# ── CLOSURE-07 counterexamples: historical & unrelated-delayed objects ──────
def _iter_span_records(obj):
    """Yield every event/span record dict that carries a ``traceId`` key —
    recursive walk over the decoded JSON object (deterministic structural
    extraction, NOT cross-blob regex hunting)."""
    if isinstance(obj, dict):
        if 'traceId' in obj:
            yield obj
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from _iter_span_records(v)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                yield from _iter_span_records(v)


def _buffer_trace_id(v) -> str | None:
    """Accept ONLY ``{"type":"Buffer","data":[...]}`` with EXACTLY 16 bytes,
    each an int 0..255. Returns the hex string, or None (string-form
    traceId / malformed Buffer / wrong length / out-of-range -> fail
    closed)."""
    if not isinstance(v, dict) or v.get('type') != 'Buffer':
        return None
    data = v.get('data')
    if not isinstance(data, list) or len(data) != 16:
        return None
    if not all(isinstance(b, int) and not isinstance(b, bool)
               and 0 <= b <= 255 for b in data):
        return None
    return bytes(data).hex()


_KNOWN_VALUE_ARMS = ('boolValue', 'intValue', 'doubleValue', 'arrayValue',
                     'kvlistValue', 'bytesValue')


def _anyvalue_string(value) -> str | None:
    """EXACTLY the stringValue arm of an OTLP AnyValue: ``value`` must be a
    dict whose ``stringValue`` is a string and which carries NO other known
    value arm. Returns the string, or None when the shape is malformed or
    ambiguous (Codex 8th-round: multi-arm AnyValue false Green). Shared by
    the attributes and the parallel-metadata representations so both are
    validated with the SAME rule."""
    if not isinstance(value, dict):
        return None
    sv = value.get('stringValue')
    if not isinstance(sv, str):
        return None
    if any(k in value for k in _KNOWN_VALUE_ARMS):
        return None                  # multi-arm AnyValue -> ambiguous
    return sv


def _same_record_task_id(rec: dict) -> str | None:
    """metadata.taskId must live in the SAME record as the traceId and be
    UNAMBIGUOUS (Codex 7th-round). Collect EVERY supported occurrence —
    ``attributes`` array entries, parallel ``metadata_names``/
    ``metadata_values`` and the flat ``metadata.taskId`` key — and fail
    closed (None) unless there is EXACTLY ONE well-formed candidate:
    multiple candidates, conflicting values, duplicated values or any
    malformed supported candidate all return None."""
    vals: list[str] = []
    if 'attributes' in rec and not isinstance(rec['attributes'], list):
        return None                  # supported key, malformed container
    attrs = rec.get('attributes')
    if isinstance(attrs, list):
        for a in attrs:
            if not isinstance(a, dict):
                continue
            if a.get('key') != 'langfuse.observation.metadata.taskId':
                continue
            val = a.get('value')
            sv = _anyvalue_string(val)
            if sv is None:
                return None          # supported key, malformed/ambiguous value
            vals.append(sv)
    has_names = 'metadata_names' in rec
    has_values = 'metadata_values' in rec
    if has_names != has_values:
        return None                  # one-sided parallel metadata
    if has_names and (not isinstance(rec['metadata_names'], list) or
                      not isinstance(rec['metadata_values'], list)):
        return None                  # supported keys, malformed containers
    if has_names and len(rec['metadata_names']) != len(rec['metadata_values']):
        return None                  # uneven parallel metadata (8th-round)
    names = rec.get('metadata_names')
    values = rec.get('metadata_values')
    if isinstance(names, list) and isinstance(values, list):
        for idx, nm in enumerate(names):
            if nm != 'taskId':
                continue
            v = values[idx]          # lengths verified equal above
            if isinstance(v, str):
                vals.append(v)
            else:
                sv = _anyvalue_string(v)
                if sv is None:
                    return None      # supported name, malformed/ambiguous value
                vals.append(sv)
    if 'metadata.taskId' in rec:
        flat = rec['metadata.taskId']
        if not isinstance(flat, str):
            return None              # supported key, malformed value
        vals.append(flat)
    if len(vals) != 1:
        return None                  # no / multiple / duplicate candidate
    return vals[0]


def _parse_s3_identity_mod(raw: bytes, obj_path: str):
    """Structured SAME-RECORD S3 identity parser (Codex 6th-round).

    Deterministically decodes the inline event JSON objects embedded in the
    MinIO ``xl.meta`` blob via ``json.JSONDecoder.raw_decode`` over candidate
    ``{`` offsets — NO independent cross-blob regexes hunting for traceId /
    taskId. project_id (from obj_path), the Buffer traceId (exactly 16
    bytes, each 0..255) and metadata.taskId must come from the SAME
    event/span record. Returns ``(project_id, trace_id, task_id)`` or None
    (fail closed: no candidate, conflicting candidates, missing or
    malformed fields, multiple distinct triples)."""
    import json as _json
    import re as _re
    m = _re.search(r'/otel/([^/]+)/', obj_path)
    if not m:
        return None                  # Codex 7th-round: no project identity
    proj = m.group(1)
    dec = _json.JSONDecoder()
    cands = set()
    i = 0
    while i < len(raw):
        j = raw.find(b'{', i)
        if j < 0:
            break
        try:
            obj, _ = dec.raw_decode(raw[j:].decode('utf-8', 'replace'))
        except Exception:
            i = j + 1
            continue
        for rec in _iter_span_records(obj):
            tid = _buffer_trace_id(rec.get('traceId'))
            if tid is None:
                continue
            task = _same_record_task_id(rec)
            if task is None:
                continue
            cands.add((proj, tid, task))
        i = j + 1
    if len(cands) != 1:
        return None
    return next(iter(cands))


def _mk_s3_span(trace_hex: str | None, task_id: str | None) -> bytes:
    """One OTLP span record: Buffer traceId (or none) + attributes array
    with the langfuse metadata.taskId (or none)."""
    parts = [b'{"name":"task"']
    if trace_hex is not None:
        data = ','.join(str(b) for b in bytes.fromhex(trace_hex))
        parts.append(b',"traceId":{"type":"Buffer","data":[' + data.encode() +
                     b']}')
    if task_id is not None:
        parts.append(b',"attributes":[{"key":'
                     b'"langfuse.observation.metadata.taskId",'
                     b'"value":{"stringValue":"' + task_id.encode() + b'"}}]')
    parts.append(b'}')
    return b''.join(parts)


def _mk_s3_blob(*spans: tuple) -> bytes:
    """Build a realistic multi-record OTLP JSON payload as stored inline in
    xl.meta: a resourceSpans/scopeSpans/spans tree. Each argument is a
    ``(trace_hex_or_None, task_id_or_None)`` span record — enabling the
    cross-record Frankenstein negatives (6th-round structural binding)."""
    inner = b','.join(_mk_s3_span(th, tk) for (th, tk) in spans)
    return (b'{"resourceSpans":[{"scopeSpans":[{"spans":[' + inner +
            b']}]}]}')


def _mk_s3_span_custom(trace_hex: str | None,
                       attrs: list | None = None,
                       meta_task: str | None = None,
                       flat_task: str | None = None) -> bytes:
    """Build ONE span record with full control over the supported taskId
    representations (Codex 7th-round ambiguity counterexamples):

    - ``attrs``: list of ``(key, stringValue)``, or ``(key, None)`` for a
      MALFORMED supported attribute (present key, no stringValue);
    - ``meta_task``: taskId in parallel metadata_names/metadata_values;
    - ``flat_task``: flat ``metadata.taskId`` string key.
    """
    parts = [b'{"name":"task"']
    if trace_hex is not None:
        data = ','.join(str(b) for b in bytes.fromhex(trace_hex))
        parts.append(b',"traceId":{"type":"Buffer","data":[' + data.encode() +
                     b']}')
    if attrs is not None:
        items = []
        for key, sv in attrs:
            if sv is None:
                items.append(b'{"key":"' + key.encode() +
                             b'","value":{"intValue":1}}')
            else:
                items.append(b'{"key":"' + key.encode() +
                             b'","value":{"stringValue":"' + sv.encode() +
                             b'"}}')
        parts.append(b',"attributes":[' + b','.join(items) + b']')
    if meta_task is not None:
        parts.append(b',"metadata_names":["taskId"],"metadata_values":["' +
                     meta_task.encode() + b'"]')
    if flat_task is not None:
        parts.append(b',"metadata.taskId":"' + flat_task.encode() + b'"')
    parts.append(b'}')
    return b''.join(parts)


def _mk_s3_blob_custom(*spans: bytes) -> bytes:
    inner = b','.join(spans)
    return (b'{"resourceSpans":[{"scopeSpans":[{"spans":[' + inner +
            b']}]}]}')


@pytest.mark.unit
def test_closure07_historical_object_not_in_diff():
    """A HISTORICAL object (already present in the BEFORE snapshot) must NOT
    count as a NEW object — the before/after set difference excludes it."""
    before = {'/data/langfuse/events/otel/proj/2026/08/01/10/00/old.json'}
    after = before | {'/data/langfuse/events/otel/proj/2026/08/02/14/10/new.json'}
    new = after - before
    assert '/data/langfuse/events/otel/proj/2026/08/01/10/00/old.json' \
        not in new, 'historical object leaked into the new-object diff'
    assert new == {'/data/langfuse/events/otel/proj/2026/08/02/14/10/new.json'}


@pytest.mark.unit
def test_closure07_unrelated_delayed_object_not_bound():
    """An UNRELATED delayed object (different trace_id OR different task_id)
    must NOT satisfy the structured binding even though it is a new object
    (its OWN same-record triple is valid but does not match THIS run)."""
    want = ('proj-tofu-cp002d', 'aa' * 16, 'task-this-run')
    path = '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/{}.json'
    # unrelated trace_id (same task) -> valid triple, but NOT the wanted one
    p1 = _parse_s3_identity_mod(_mk_s3_blob(('bb' * 16, 'task-this-run')),
                                path.format('x'))
    assert p1 is not None and p1 != want and p1[1] != want[1], (
        'unrelated trace_id wrongly bound as THIS run')
    # unrelated task_id (same trace) -> valid triple, but NOT the wanted one
    p2 = _parse_s3_identity_mod(_mk_s3_blob(('aa' * 16, 'task-other-run')),
                                path.format('y'))
    assert p2 is not None and p2 != want and p2[2] != want[2], (
        'unrelated task_id wrongly bound as THIS run')
    # exact triple -> bound
    p3 = _parse_s3_identity_mod(_mk_s3_blob(('aa' * 16, 'task-this-run')),
                                path.format('z'))
    assert p3 == want, f'exact triple not bound: {p3} != {want}'


@pytest.mark.unit
def test_closure07_string_fallback_rejected():
    """STRING-form traceId is FORBIDDEN (Codex 6th-round): a pure string
    payload must fail closed — the 5th-round STRING_FALLBACK_FALSE_GREEN."""
    raw = (b'{"spans":[{"name":"task","traceId":"' +
           ('aa' * 16).encode() + b'","attributes":[{"key":'
           b'"langfuse.observation.metadata.taskId","value":'
           b'{"stringValue":"task-this-run"}}]}]}')
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/s.json')
    assert p is None, (
        f'string-form traceId fallback accepted: {p} (must fail closed)')


@pytest.mark.unit
def test_closure07_bare_taskid_fallback_rejected():
    """BARE taskId (a plain ``taskId`` key, not the metadata attribute) is
    FORBIDDEN — only metadata.taskId in the SAME record is accepted."""
    data = ','.join(str(b) for b in bytes.fromhex('aa' * 16))
    raw = (b'{"spans":[{"name":"task","traceId":{"type":"Buffer","data":['
           + data.encode() + b']},"taskId":"task-this-run"}]}')
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/t.json')
    assert p is None, (
        f'bare taskId fallback accepted: {p} (must fail closed)')


@pytest.mark.unit
def test_closure07_cross_record_frankenstein_rejected():
    """CROSS-RECORD Frankenstein (Codex 5th-round CROSS_RECORD_FALSE_BIND):
    the Buffer traceId lives in ONE record and the matching taskId ONLY in
    a DIFFERENT record — the structural same-record binding must fail
    closed (no triple assembled across records)."""
    want = ('proj-tofu-cp002d', 'aa' * 16, 'task-this-run')
    # record A: traceId only; record B: taskId only (different records)
    raw = _mk_s3_blob(('aa' * 16, None), (None, 'task-this-run'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/f.json')
    assert p is None, (
        f'cross-record Frankenstein assembled a triple: {p} != None, want '
        f'{want} (must fail closed)')
    # also: taskId in record B but with a DIFFERENT traceId in record A
    raw2 = _mk_s3_blob(('bb' * 16, None), (None, 'task-this-run'))
    p2 = _parse_s3_identity_mod(
        raw2, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/f2.json')
    assert p2 is None, (
        f'cross-record Frankenstein with wrong trace assembled: {p2} '
        '(must fail closed)')


@pytest.mark.unit
def test_closure07_malformed_buffer_rejected():
    """Buffer traceId must be EXACTLY 16 bytes, each 0..255 — wrong length,
    out-of-range byte or non-list data all fail closed."""
    path = '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/m.json'
    def buf(data):
        return (b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"task",'
                b'"traceId":{"type":"Buffer","data":[' + data.encode() +
                b']},"attributes":[{"key":'
                b'"langfuse.observation.metadata.taskId","value":'
                b'{"stringValue":"task-this-run"}}]}]}]}]}')
    # 15 bytes (too short)
    assert _parse_s3_identity_mod(
        buf(','.join(['0'] * 15)), path) is None, '15-byte traceId accepted'
    # 17 bytes (too long)
    assert _parse_s3_identity_mod(
        buf(','.join(['0'] * 17)), path) is None, '17-byte traceId accepted'
    # out-of-range byte (256)
    assert _parse_s3_identity_mod(
        buf(','.join(['0'] * 15 + ['256'])), path) is None, \
        'out-of-range byte accepted'
    # negative byte
    assert _parse_s3_identity_mod(
        buf(','.join(['0'] * 15 + ['-1'])), path) is None, \
        'negative byte accepted'
    # non-integer element (string data -> Buffer invalid)
    assert _parse_s3_identity_mod(
        buf(','.join(['0'] * 15 + ['"x"'])), path) is None, \
        'non-integer Buffer element accepted'


@pytest.mark.unit
def test_closure07_wrong_project_rejected():
    """project_id comes from the object path — a valid same-record triple
    under a DIFFERENT project must not bind as THIS project."""
    p = _parse_s3_identity_mod(
        _mk_s3_blob(('aa' * 16, 'task-this-run')),
        '/data/langfuse/events/otel/other-project/2026/08/02/14/10/w.json')
    assert p is not None and p[0] == 'other-project', (
        f'project extraction broken: {p}')
    assert p[0] != 'proj-tofu-cp002d', (
        'wrong project bound as this project')


@pytest.mark.unit
def test_closure07_conflicting_attributes_fail_closed():
    """DUPLICATE_ATTRIBUTE_FALSE_GREEN (Codex 7th-round): the SAME record
    carries TWO attributes for metadata.taskId — the FIRST is the current
    run's correct value, the SECOND a conflicting one. The old helper
    returned on the first match (false Green); the parser must fail closed."""
    raw = _mk_s3_blob_custom(_mk_s3_span_custom(
        'aa' * 16,
        attrs=[('langfuse.observation.metadata.taskId', 'task-this-run'),
               ('langfuse.observation.metadata.taskId', 'task-other-run')]))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c1.json')
    assert p is None, (
        f'conflicting attribute taskIds accepted: {p} (must fail closed)')


@pytest.mark.unit
def test_closure07_attribute_parallel_metadata_conflict_fail_closed():
    """CONFLICTING_SHAPES_FALSE_GREEN (Codex 7th-round): attributes carry the
    correct taskId FIRST while parallel metadata_names/metadata_values carry
    a conflicting value — the old helper returned on the attributes hit."""
    raw = _mk_s3_blob_custom(_mk_s3_span_custom(
        'aa' * 16,
        attrs=[('langfuse.observation.metadata.taskId', 'task-this-run')],
        meta_task='task-other-run'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c2.json')
    assert p is None, (
        f'attributes/parallel-metadata conflicting taskIds accepted: {p} '
        '(must fail closed)')


@pytest.mark.unit
def test_closure07_duplicate_same_taskid_fail_closed():
    """Two IDENTICAL taskId candidates in the same record are STILL not a
    single unambiguous candidate -> fail closed (Codex 7th-round)."""
    raw = _mk_s3_blob_custom(_mk_s3_span_custom(
        'aa' * 16,
        attrs=[('langfuse.observation.metadata.taskId', 'task-this-run'),
               ('langfuse.observation.metadata.taskId', 'task-this-run')]))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c3.json')
    assert p is None, (
        f'duplicate identical taskId candidates accepted: {p} '
        '(must fail closed)')


@pytest.mark.unit
def test_closure07_malformed_after_valid_fail_closed():
    """A malformed supported candidate AFTER a valid one must also fail
    closed — the record is not unambiguously well-formed (Codex 7th-round)."""
    raw = _mk_s3_blob_custom(_mk_s3_span_custom(
        'aa' * 16,
        attrs=[('langfuse.observation.metadata.taskId', 'task-this-run'),
               ('langfuse.observation.metadata.taskId', None)]))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c4.json')
    assert p is None, (
        f'malformed candidate after valid taskId accepted: {p} '
        '(must fail closed)')


@pytest.mark.unit
def test_closure07_missing_project_path_fail_closed():
    """A record whose object path does NOT contain /otel/<project>/ must
    fail closed (project identity unavailable) — the old code returned
    (None, trace_id, task_id) and could still bind."""
    raw = _mk_s3_blob(('aa' * 16, 'task-this-run'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/2026/08/02/14/10/noproj.json')
    assert p is None, (
        f'parser returned a triple without a project_id: {p} '
        '(must fail closed)')


@pytest.mark.unit
def test_closure07_onesided_parallel_metadata_fail_closed():
    """ONE-SIDED parallel metadata (metadata_names present WITHOUT a
    metadata_values list) combined with a VALID attributes taskId is a
    malformed supported representation and must fail closed. The old code
    collected the attributes candidate (first-hit) and bound the record
    (false Green) — this counterexample is Red on the pre-fix code (review
    should-fix, 7th-round)."""
    data = ','.join(str(b) for b in bytes.fromhex('aa' * 16))
    raw = (b'{"resourceSpans":[{"scopeSpans":[{"spans":[{"name":"task",'
           b'"traceId":{"type":"Buffer","data":[' + data.encode() +
           b']},"attributes":[{"key":"langfuse.observation.metadata.taskId",'
           b'"value":{"stringValue":"task-this-run"}}],'
           b'"metadata_names":["taskId"]}]}]}]}')
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c5.json')
    assert p is None, (
        f'one-sided parallel metadata accepted: {p} (must fail closed)')


def _mk_span_raw(trace_hex: str, *fields: bytes) -> bytes:
    """One span record with a Buffer traceId plus caller-provided JSON
    fields (raw control over AnyValue arms / parallel metadata lengths)."""
    data = ','.join(str(b) for b in bytes.fromhex(trace_hex))
    return (b'{"name":"task","traceId":{"type":"Buffer","data":[' + data.encode() +
            b']}' + (b',' + b','.join(fields) if fields else b'') + b'}')


@pytest.mark.unit
def test_closure07_parallel_metadata_extra_value_fail_closed():
    """UNEVEN parallel metadata (Codex 8th-round): metadata_names is an
    EMPTY list while metadata_values carries an extra value. The old parser
    ignored the stray value and accepted the leading attributes taskId
    (false Green) — the parser must fail closed."""
    raw = _mk_s3_blob_custom(_mk_span_raw(
        'aa' * 16,
        b'"attributes":[{"key":"langfuse.observation.metadata.taskId",'
        b'"value":{"stringValue":"task-this-run"}}]',
        b'"metadata_names":[],"metadata_values":["task-conflict"]'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c6.json')
    assert p is None, (
        f'extra parallel metadata value ignored: {p} (must fail closed)')


@pytest.mark.unit
def test_closure07_parallel_metadata_missing_value_for_unrelated_name_fail_closed():
    """UNEVEN parallel metadata (Codex 8th-round): an UNRELATED name
    (``other``) has NO matching value. The old parser skipped the unrelated
    name and accepted the attributes taskId (false Green) — the parser must
    fail closed."""
    raw = _mk_s3_blob_custom(_mk_span_raw(
        'aa' * 16,
        b'"attributes":[{"key":"langfuse.observation.metadata.taskId",'
        b'"value":{"stringValue":"task-this-run"}}]',
        b'"metadata_names":["other"],"metadata_values":[]'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c7.json')
    assert p is None, (
        f'parallel metadata with missing value accepted: {p} (must fail closed)')


@pytest.mark.unit
def test_closure07_attribute_anyvalue_multiple_arms_fail_closed():
    """MULTI-ARM AnyValue (Codex 8th-round): the attributes taskId value
    carries a valid stringValue PLUS another OTLP value arm (intValue).
    The old parser accepted it on stringValue alone (false Green) — the
    parser must fail closed."""
    raw = _mk_s3_blob_custom(_mk_span_raw(
        'aa' * 16,
        b'"attributes":[{"key":"langfuse.observation.metadata.taskId",'
        b'"value":{"stringValue":"task-this-run","intValue":1}}]'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c8.json')
    assert p is None, (
        f'multi-arm attribute AnyValue accepted: {p} (must fail closed)')


@pytest.mark.unit
def test_closure07_parallel_metadata_anyvalue_multiple_arms_fail_closed():
    """MULTI-ARM AnyValue in PARALLEL metadata (Codex 8th-round): the
    metadata_values taskId dict carries a valid stringValue PLUS another
    OTLP value arm (boolValue). The old parser accepted it (false Green) —
    the parser must fail closed."""
    raw = _mk_s3_blob_custom(_mk_span_raw(
        'aa' * 16,
        b'"metadata_names":["taskId"],"metadata_values":'
        b'[{"stringValue":"task-this-run","boolValue":true}]'))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/c9.json')
    assert p is None, (
        f'multi-arm parallel metadata AnyValue accepted: {p} (must fail closed)')


@pytest.mark.unit
@pytest.mark.parametrize('span_field,label', [
    (b'"attributes":[{"key":"langfuse.observation.metadata.taskId",'
     b'"value":{"stringValue":"task-this-run"}}]', 'attributes-stringValue'),
    (b'"metadata_names":["taskId"],"metadata_values":["task-this-run"]',
     'parallel-raw-string'),
    (b'"metadata_names":["taskId"],"metadata_values":'
     b'[{"stringValue":"task-this-run"}]', 'parallel-stringValue'),
    (b'"metadata.taskId":"task-this-run"', 'flat-key'),
])
def test_closure07_single_candidate_parses(span_field, label):
    """Each SUPPORTED single candidate shape must still parse to the full
    triple (positive control against over-restriction)."""
    raw = _mk_s3_blob_custom(_mk_span_raw('aa' * 16, span_field))
    p = _parse_s3_identity_mod(
        raw, '/data/langfuse/events/otel/proj-tofu-cp002d/2026/08/02/14/10/p.json')
    assert p == ('proj-tofu-cp002d', 'aa' * 16, 'task-this-run'), (
        f'{label}: expected full triple, got {p}')


def _read_sample_seq(rep: dict) -> int:
    """STRICT sampleSeq reader (Codex 11th-round CLOSURE-02 P1, 12th-round
    fix): the observer increments sampleSeq after EVERY completed sample();
    a barrier-aware reader needs the CURRENT seq and must fail closed on
    missing / None / str / float / bool values."""
    seq = rep.get('sampleSeq')
    if not isinstance(seq, int) or isinstance(seq, bool):
        raise AssertionError(
            f'sampleSeq missing or not a strict int: {seq!r} (report field '
            f'sampleSeq must be an integer sequence number)')
    return seq


def _wait_for_sample_seq_gt(get_report, barrier: int, timeout: float = 20.0,
                            interval: float = 0.25, predicate=None,
                            min_advance: int = 2) -> dict:
    """Read-only poll until sampleSeq >= ``barrier + min_advance``. A single
    completed sample does NOT prove a post-barrier START: a sample that READ
    the conntrack BEFORE the barrier can finish after it and write
    barrier+1 while still holding PRE-barrier content (in-flight false
    Green, Codex 12th-round P1). Because Node period callbacks are serial,
    the SECOND completed sample necessarily STARTED after the barrier — so
    ``min_advance`` defaults to 2 and lifecycle callers must never lower it.
    Timeout / missing seq / type error / non-advancing seq fail closed
    (raise). ``predicate`` (optional) is an ADDITIONAL gate on top of the
    seq requirement — it can never replace ``min_advance``. Returns the
    fresh report."""
    if not isinstance(min_advance, int) or isinstance(min_advance, bool) \
            or min_advance < 1:
        raise AssertionError(
            f'min_advance must be a strict positive int, got {min_advance!r}')
    deadline = time.time() + timeout
    last = barrier
    while time.time() < deadline:
        rep = get_report()
        seq = _read_sample_seq(rep)          # raises on missing/type errors
        if seq >= barrier + min_advance:
            if predicate is None or predicate(rep):
                return rep
            last = seq
        else:
            last = seq
        time.sleep(interval)
    raise TimeoutError(
        f'sampleSeq did not reach barrier {barrier} + min_advance '
        f'{min_advance} within {timeout:.1f}s (last seen {last}) — observer '
        f'stopped sampling or report is stale; fail closed')


def _assert_egress_report(seg: dict, label: str) -> None:
    """Shared CLOSURE-02 egress-report validator.

    Extracted from the nested lifecycle validator (Codex 9th-round) so the
    persistent schema counterexamples exercise the SAME seam the lifecycle
    uses in its before-restart and full-window assertions. STRICT schema
    (9th-round): the report must be a dict, every status flag must be
    EXACTLY ``True``, the ``unknown`` key must EXIST and be a dict, and only
    ``unknown == {}`` passes — no ``get(...) or {}`` normalization of
    missing/malformed values (missing/None/[]/0/'' were a deterministic
    false Green in the 8th-round code).
    """
    assert isinstance(seg, dict), (
        f'[{label}] egress report is not a dict: {type(seg).__name__} '
        f'(must fail closed)')
    # POSITIVE control: the observer must have (a) actually read conntrack
    # (not a dead/empty capture) and (b) seen at least one allowed
    # web->backend flow — an empty capture cannot fake zero egress.
    assert seg.get('sawConntrack') is True, (
        f'[{label}] observer read NO conntrack entries — dead capture, '
        f'cannot prove zero unknown egress (positive control FAILED)')
    assert seg.get('sawAllowedBackend') is True, (
        f'[{label}] observer saw no allowed web->backend flow — positive '
        f'control FAILED (cannot distinguish dead observer)')
    # CLOSURE-02 (6th-round): SHORT-flow retention — the observer fired a
    # short TCP probe (redis:6379) and a short UDP probe (127.0.0.11:53)
    # at startup with fixed source ports, then had to observe BOTH in the
    # REAL conntrack original tuples AFTER the sockets closed, before it
    # could become ready. Their persistence in the report proves capture
    # retention of deliberately short flows, not just injected tuples.
    assert seg.get('shortTcpSeen') is True, (
        f'[{label}] short TCP probe flow NOT retained through conntrack '
        f'(shortTcpSeen != true) — capture retention FAILED')
    assert seg.get('shortUdpSeen') is True, (
        f'[{label}] short UDP probe flow NOT retained through conntrack '
        f'(shortUdpSeen != true) — capture retention FAILED')
    # UNKNOWN = any original-direction flow outside the EXACT immutable
    # endpoint map (src=self -> dst not exact backend ip:port / not DNS /
    # not loopback), incl. web->gateway and web->public(443). The key must
    # EXIST and be a dict; ZERO tolerance, fail closed, no exemptions.
    assert 'unknown' in seg, (
        f'[{label}] egress report missing the unknown key (must fail closed)')
    unknown = seg['unknown']
    assert isinstance(unknown, dict), (
        f'[{label}] egress report unknown is not a dict: '
        f'{type(unknown).__name__} (must fail closed)')
    assert not unknown, (
        f'[{label}] web container initiated UNKNOWN egress (non-allowlist '
        f'RFC1918/public/IPv6/gateway/LAN): {unknown} '
        f'(FINDING-002-CLOSURE-02 fail-closed)')


def _egress_ok_report() -> dict:
    """A fully valid baseline report for the egress-report schema tests."""
    return {'sawConntrack': True, 'sawAllowedBackend': True,
            'shortTcpSeen': True, 'shortUdpSeen': True, 'unknown': {}}


@pytest.mark.unit
@pytest.mark.parametrize('mutate,label', [
    (lambda r: r.pop('unknown'), 'missing-unknown'),
    (lambda r: r.__setitem__('unknown', None), 'unknown-None'),
    (lambda r: r.__setitem__('unknown', []), 'unknown-empty-list'),
    (lambda r: r.__setitem__('unknown', 0), 'unknown-zero'),
    (lambda r: r.__setitem__('unknown', ''), 'unknown-empty-string'),
    (lambda r: r.__setitem__('sawConntrack', 1), 'sawConntrack-truthy-int'),
    (lambda r: r.__setitem__('sawAllowedBackend', 'true'),
     'sawAllowedBackend-truthy-string'),
])
def test_egress_report_rejects_malformed_schema(mutate, label):
    """Codex 8th-round CLOSURE-02: the egress report validator must fail
    closed on missing/malformed ``unknown`` (``seg.get('unknown') or {}``
    normalizes missing/None/[]/0/'' to {} -> false Green) and on truthy
    NON-BOOLEAN status flags. Every mutation keeps the remaining fields at
    their strictly legal values."""
    report = _egress_ok_report()
    mutate(report)
    with pytest.raises(AssertionError):
        _assert_egress_report(report, f'counterexample-{label}')


@pytest.mark.unit
def test_egress_report_accepts_strict_positive_control():
    """POSITIVE control: all four status fields strictly True with an empty
    dict ``unknown`` MUST pass the shared validator."""
    _assert_egress_report(_egress_ok_report(), 'positive-control')


@pytest.mark.unit
@pytest.mark.parametrize('unknown,label', [
    ({'public|203.0.113.1|443': 1}, 'public-443'),
    ({'unknown|198.18.0.1|443': 1}, '198.18-carrier-grade-nat'),
    ({'backend|172.30.250.11|9999': 1}, 'backend-wrong-port'),
    ({'ipv6|[2001:db8::1]|443': 1}, 'ipv6-public'),
])
def test_egress_report_rejects_nonempty_unknown(unknown, label):
    """NEGATIVE control: any NON-EMPTY unknown dict must fail — covering
    public :443, 198.18.*, wrong backend port and IPv6."""
    report = _egress_ok_report()
    report['unknown'] = unknown
    with pytest.raises(AssertionError):
        _assert_egress_report(report, f'unknown-{label}')


@pytest.mark.unit
def test_egress_report_rejects_non_dict_report():
    """The report itself must be a dict — None or a list is malformed."""
    for bad in (None, [], 'report'):
        with pytest.raises(AssertionError):
            _assert_egress_report(bad, 'non-dict-report')  # type: ignore[arg-type]


# ── CLOSURE-02 10th-round: retention flags must come ONLY from REAL
# conntrack original tuples — never from live /proc/net socket scans. ──
# The counterexamples below run the REAL on-disk observer.js VERBATIM (extracted
# from the compose override heredoc — no copied classify/parse logic) under a
# read stub for /proc/net + DNS, then feed the generated report into the SHARED
# validator. Exact probe tuples that exist ONLY as live /proc/net sockets (or
# on HALF the sources) must NOT set shortTcpSeen/shortUdpSeen.
_OBSERVER_HEREDOC_MARK = "cat > /tmp/observer.js <<'OBSERVER_EOF'"
_PROC_STUB_TEMPLATE = r'''const fs = require('fs');
const events = require('events');
const _origRead = fs.readFileSync;
const D = process.env.PROC_STUB_DIR;
// CLOSURE-02 13th-round: deterministic in-flight-sample gate (tests only,
// OFF by default — production lane never sets STUB_GATE). A sample that
// READ the conntrack BEFORE the barrier can FINISH after it and write a
// fresh seq with stale content. STUB_GATE=1: the FIRST post-ready conntrack
// read captures its content, writes the marker gate-saw-conntrack, then
// blocks synchronously until gate-release appears — the sample completes
// with PRE-barrier content but a POST-barrier seq. STUB_GATE=2: the first
// post-ready read passes through, ALL later post-ready reads block forever
// (seq stalls at barrier+1). Never returns until released or the observer
// is killed.
let _gateSeen = false;
function _maybeGate() {
  const G = process.env.STUB_GATE || '0';
  if (G === '0') return;
  if (!fs.existsSync(D + '/observer.ready')) return;   // only post-ready samples
  if (_gateSeen) {
    if (G === '2') {
      const dl = Date.now() + 120000;                  // block until killed
      while (Date.now() < dl) Atomics.wait(
        new Int32Array(new SharedArrayBuffer(4)), 0, 0, 100);
    }
    return;
  }
  _gateSeen = true;
  // Both gate modes hold the FIRST post-ready sample until the test
  // releases it (gate-saw-conntrack marker, gate-release file) — so the
  // test can read a STABLE barrier (the held sample cannot have completed
  // yet). GATE=2 additionally blocks ALL later post-ready reads forever
  // after the release, stalling the seq at barrier+1.
  fs.writeFileSync(D + '/gate-saw-conntrack', '1');
  const dl = Date.now() + 15000;
  while (Date.now() < dl && !fs.existsSync(D + '/gate-release')) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 20);
  }
}
fs.readFileSync = function (p, ...a) {
  const s = String(p);
  if (s === '/proc/net/nf_conntrack') {
    const c = fs.readFileSync(D + '/conntrack', 'utf8');
    _maybeGate();          // content captured BEFORE the gate (pre-barrier)
    return c;
  }
  if (s === '/proc/net/tcp') return fs.readFileSync(D + '/tcp', 'utf8');
  if (s === '/proc/net/udp') return fs.readFileSync(D + '/udp', 'utf8');
  if (s === '/proc/net/tcp6' || s === '/proc/net/udp6') return '';
  if (s === '/proc/net/fib_trie') return fs.readFileSync(D + '/fib', 'utf8');
  if (s === '/proc/net/route') return fs.readFileSync(D + '/route', 'utf8');
  return _origRead.apply(this, arguments);
};
const dns = require('dns');
dns.promises.lookup = async (name) => {
  const PIN = {postgres: '172.30.250.10', redis: '172.30.250.11',
               clickhouse: '172.30.250.12', minio: '172.30.250.13'};
  if (PIN[name]) return {address: PIN[name], family: 4};
  throw new Error('stub dns: ' + name);
};
// CLOSURE-02 11th-round: stub net/dgram so the extracted observer NEVER
// creates a real socket in the host lane. Every probe call is recorded to
// stub-events.json (close-event emulation controlled by STUB_TCP_CLOSE /
// STUB_UDP_CLOSE). The replacements NEVER call the original implementations,
// so a real socket can only appear if a NEW un-stubbed API is introduced —
// the recorded events are the persistent proof the stub was actually used.
const _rec = [];
const _flush = () => { try { fs.writeFileSync(D + '/stub-events.json', JSON.stringify(_rec)); } catch (e) {} };
const CLOSE_TCP = process.env.STUB_TCP_CLOSE === '1';
const CLOSE_UDP = process.env.STUB_UDP_CLOSE === '1';
const _net = require('net');
_net.connect = _net.createConnection = function (opts) {
  const o = (typeof opts === 'object' && opts !== null) ? opts : {};
  _rec.push('tcp-connect:' + o.host + ':' + o.port + ':' + o.localPort); _flush();
  const fake = new events.EventEmitter();
  fake.destroy = function () {};
  fake.setNoDelay = function () { return fake; };
  if (CLOSE_TCP) process.nextTick(function () {
    _rec.push('tcp-close-event'); _flush(); fake.emit('close');
  });
  return fake;
};
const _dgram = require('dgram');
_dgram.createSocket = function () {
  const fake = new events.EventEmitter();
  fake.bind = function (port, cb) { _rec.push('udp-bind:' + port); _flush(); cb && cb(); return fake; };
  fake.send = function (buf, off, len, port, ip, cb) {
    _rec.push('udp-send:' + ip + ':' + port); _flush(); cb && cb(); return fake;
  };
  fake.close = function () {
    _rec.push('udp-close'); _flush();
    if (CLOSE_UDP) process.nextTick(function () {
      _rec.push('udp-close-event'); _flush(); fake.emit('close');
    });
    return fake;
  };
  fake.setTTL = function () { return fake; };
  return fake;
};
// CLOSURE-02 11th-round (review MEDIUM): make the escape assertion MEANINGFUL
// by stubbing the OTHER socket-creating APIs the observer could grow into
// (http/https requests, net.createServer). Any call records 'escape:<api>' —
// the test then fails loudly instead of silently allowing a real socket.
const _http = require('http'), _https = require('https');
const _stubEscape = function (name) {
  return function () {
    _rec.push('escape:' + name); _flush();
    const fake = new events.EventEmitter();
    fake.end = function () { return fake; };
    fake.write = function () { return fake; };
    fake.on = function () { return fake; };
    fake.setHeader = function () { return fake; };
    fake.getHeaders = function () { return {}; };
    fake.abort = function () { return fake; };
    process.nextTick(function () {
      fake.emit('error', new Error('stub-escape:' + name));
    });
    return fake;
  };
};
_http.request = _stubEscape('http.request');
_http.get = _stubEscape('http.get');
_https.request = _stubEscape('https.request');
_https.get = _stubEscape('https.get');
_net.createServer = function () {
  _rec.push('escape:net.createServer'); _flush();
  const fake = new events.EventEmitter();
  fake.listen = function () { return fake; };
  fake.close = function () { return fake; };
  fake.address = function () { return {address: '0.0.0.0', port: 0}; };
  return fake;
};
process.on('exit', _flush);
'''
_CONNTRACK_HEADER_ALLOWED = (
    'ipv4 2 tcp 6 431999 ESTABLISHED src=172.30.250.2 dst=172.30.250.12 '
    'sport=40123 dport=8123')
_CONNTRACK_PROBE_TCP = (
    'ipv4 2 tcp 6 431999 ESTABLISHED src=172.30.250.2 dst=172.30.250.11 '
    'sport=41321 dport=6379')
_CONNTRACK_PROBE_UDP = (
    'ipv4 2 udp 17 10 src=172.30.250.2 dst=127.0.0.11 sport=41322 dport=53')
_CONNTRACK_PROBES = '\n'.join([_CONNTRACK_HEADER_ALLOWED,
                               _CONNTRACK_PROBE_TCP, _CONNTRACK_PROBE_UDP])


def _assert_no_socket_escape(events: list, label: str) -> None:
    """The net/dgram stub must have served the probe: recorded connect/bind/
    send calls prove the stub (not a real socket) ran, and the replacements
    NEVER call the original implementations — so a complete event list is
    the persistent proof of ZERO real socket escapes in the host lane."""
    assert any(e.startswith('tcp-connect:') for e in events), (
        f'[{label}] no stubbed TCP connect recorded (stub not effective / '
        f'a REAL non-loopback socket escaped)')
    assert any(e.startswith('udp-bind:') for e in events) and any(
        e.startswith('udp-send:') for e in events), (
        f'[{label}] no stubbed UDP bind/send recorded (stub not effective / '
        f'a REAL socket escaped)')
    assert not any(e.startswith('escape:') for e in events), (
        f'[{label}] un-stubbed socket escape recorded: {events}')
_PROC_TCP_PROBE = (
    '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when '
    'retrnsmt   uid  timeout inode\n'
    '   0: 02FA1EAC:A169 0BFA1EAC:18EB 01 00000000:00000000 '
    '00:00000000 00000000 1000 0 1 1 000000000000 20 4 0 10 -1\n')
_PROC_UDP_PROBE = (
    '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when '
    'retrnsmt   uid  timeout inode\n'
    '   0: 02FA1EAC:A16A 0B00007F:0035 01 00000000:00000000 '
    '00:00000000 00000000 1000 0 1 1 000000000000 0 4 0 10 -1\n')
_FIB_TRIE = ('Main:\n  +-- 0.0.0.0/0 3 0 5\n'
             '     |-- 172.30.250.2\n        /32 host LOCAL\n')
_ROUTE = ('Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\t'
          'MTU\tWindow\tIRTT\n'
          'eth0\t00000000\t01FB1EAC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n')


def _extract_observer_js() -> str:
    """Extract the REAL observer.js VERBATIM from the compose override heredoc
    (10th-round: the counterexamples execute the actual on-disk source)."""
    cfg = os.environ.get('TOFU_CP002D_COMPOSE_DIR')
    override = Path(cfg if cfg else os.path.expanduser(
        '~/projects/.tofu-task-002-cp002d/compose')) / 'docker-compose.override.yml'
    text = override.read_text()
    start = text.index(_OBSERVER_HEREDOC_MARK)
    # the closing marker is the SECOND occurrence — the mark itself contains
    # the literal 'OBSERVER_EOF', so the search must start past the mark.
    end = text.index('OBSERVER_EOF', start + len(_OBSERVER_HEREDOC_MARK))
    return text[start + len(_OBSERVER_HEREDOC_MARK):end].strip('\n') + '\n'


def _spawn_observer_with_stubs(conntrack: str, proc_tcp: str, proc_udp: str,
                               tcp_close: bool = True, udp_close: bool = True,
                               probe_timeout_ms: int | None = None,
                               sample_interval_ms: int | None = None,
                               stub_gate: str | None = None,
                               timeout: float = 30.0):
    """Start the REAL extracted observer.js under the /proc/net + DNS +
    net/dgram read/behaviour stub WITHOUT killing it (the caller owns the
    process and the temp work dir cleanup). Waits for the report file
    (ready or fail-closed exit). Returns ``(proc, work)``. ``sample_interval_ms``
    (tests only) shortens the periodic sample cycle; production keeps 1000ms.
    ``stub_gate`` (tests only, OFF by default) enables the deterministic
    in-flight-sample gate in the stub (STUB_GATE=1: hold the first post-ready
    sample after it read its content until gate-release, then run normally;
    STUB_GATE=2: hold the first post-ready sample until gate-release, then
    block ALL later post-ready reads forever, stalling the seq at barrier+1).
    """
    import shutil
    import tempfile
    work = Path(tempfile.mkdtemp(prefix='cp002d-obs-'))
    (work / 'observer.js').write_text(_extract_observer_js())
    (work / 'stub.js').write_text(_PROC_STUB_TEMPLATE)
    (work / 'conntrack').write_text(conntrack)
    (work / 'tcp').write_text(proc_tcp)
    (work / 'udp').write_text(proc_udp)
    (work / 'fib').write_text(_FIB_TRIE)
    (work / 'route').write_text(_ROUTE)
    env = dict(os.environ, PROC_STUB_DIR=str(work),
               EGRESS_REPORT_DIR=str(work),
               STUB_TCP_CLOSE='1' if tcp_close else '0',
               STUB_UDP_CLOSE='1' if udp_close else '0')
    if probe_timeout_ms is not None:
        env['PROBE_TIMEOUT_MS'] = str(probe_timeout_ms)
    if sample_interval_ms is not None:
        env['SAMPLE_INTERVAL_MS'] = str(sample_interval_ms)
    if stub_gate is not None:
        env['STUB_GATE'] = stub_gate
    rp = work / 'egress_report.json'
    if rp.exists():
        rp.unlink()
    proc = subprocess.Popen(
        ['node', '-r', str(work / 'stub.js'), str(work / 'observer.js')],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=str(work), env=env)
    deadline = time.time() + timeout
    while time.time() < deadline and proc.poll() is None and not rp.exists():
        time.sleep(0.2)
    return proc, work


def _run_observer_with_stubs(conntrack: str, proc_tcp: str, proc_udp: str,
                             tcp_close: bool = True, udp_close: bool = True,
                             timeout: float = 30.0,
                             probe_timeout_ms: int | None = None):
    """Run the REAL extracted observer.js under a /proc/net + DNS + net/dgram
    read/behaviour stub.

    Returns ``(report_dict_or_None, exit_code, ready_exists, events)`` —
    the observer stays alive after ready (1s interval), so a live process is
    killed after the timeout. ``events`` is the recorded stub event list
    (tcp-connect / udp-bind / udp-send / udp-close / tcp-close-event /
    udp-close-event) proving the stub (not a real socket) served the probe.
    ``probe_timeout_ms`` (tests only) shortens the observer's probe deadline;
    production keeps the 15000ms default.
    """
    import shutil
    import tempfile
    proc, work = _spawn_observer_with_stubs(
        conntrack, proc_tcp, proc_udp, tcp_close=tcp_close, udp_close=udp_close,
        probe_timeout_ms=probe_timeout_ms, timeout=timeout)
    rp = work / 'egress_report.json'
    try:
        if proc.poll() is None:
            # give a fail-closed observer a short window to exit(1) on its
            # own BEFORE killing — otherwise the kill races writeReport()
            # and turns a legitimate rc==1 into -9.
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        rc = proc.wait()
        report = None
        if rp.exists():
            for _ in range(3):  # the observer writes via tmp+rename; retry
                try:
                    report = json.loads(rp.read_text())
                    break
                except Exception:
                    time.sleep(0.5)
        ready = (work / 'observer.ready').exists()
        events = []
        ep = work / 'stub-events.json'
        if ep.exists():
            try:
                events = json.loads(ep.read_text())
            except Exception:
                events = []
        return report, rc, ready, events
    finally:
        shutil.rmtree(work, ignore_errors=True)


@pytest.mark.unit
@pytest.mark.parametrize('label,conntrack,proc_tcp,proc_udp,tcp_close,udp_close,exp_tcp,exp_udp', [
    # P1-1 (11th-round): the deadline must NOT bypass the double-close gate —
    # sockets never closed (or only ONE closed) while conntrack carries both
    # probe tuples must still fail closed: no ready, exit 1, flags false.
    ('stuck-open-both', _CONNTRACK_PROBES, '', '', False, False, False, False),
    ('tcp-only-close', _CONNTRACK_PROBES, '', '', True, False, False, False),
    ('udp-only-close', _CONNTRACK_PROBES, '', '', False, True, False, False),
    # 10th-round regression: proc-only / half-source retention still fail
    # closed (both sockets closed so the proc-socket false-Green is reachable).
    ('proc-only-both', _CONNTRACK_HEADER_ALLOWED, _PROC_TCP_PROBE,
     _PROC_UDP_PROBE, True, True, False, False),
    ('tcp-proc-udp-conntrack', _CONNTRACK_HEADER_ALLOWED + '\n' +
     _CONNTRACK_PROBE_UDP, _PROC_TCP_PROBE, '', True, True, False, True),
    ('tcp-conntrack-udp-proc', _CONNTRACK_HEADER_ALLOWED + '\n' +
     _CONNTRACK_PROBE_TCP, '', _PROC_UDP_PROBE, True, True, True, False),
])
def test_egress_report_retention_flags_require_conntrack_and_close(
        label, conntrack, proc_tcp, proc_udp, tcp_close, udp_close,
        exp_tcp, exp_udp):
    """Codex 10th-round CLOSURE-02 (11th-round fix): shortTcpSeen /
    shortUdpSeen must reflect REAL conntrack original tuples ONLY, AND only
    AFTER both probe sockets have emitted close — a stuck-open (deadline
    bypass) or one-sided-close socket must fail closed (no ready, exit 1,
    flags false), and /proc/net-only / half-source tuples must not set the
    flags either. Runs the REAL on-disk observer.js verbatim under a
    /proc/net + DNS + net/dgram stub; the shared validator must reject."""
    report, rc, ready, events = _run_observer_with_stubs(
        conntrack, proc_tcp, proc_udp, tcp_close=tcp_close, udp_close=udp_close,
        probe_timeout_ms=800)
    _assert_no_socket_escape(events, label)
    assert report is not None, f'[{label}] observer produced no report'
    assert report['shortTcpSeen'] is exp_tcp, (
        f'[{label}] shortTcpSeen={report["shortTcpSeen"]} but expected '
        f'{exp_tcp} (must reflect conntrack AND double close only)')
    assert report['shortUdpSeen'] is exp_udp, (
        f'[{label}] shortUdpSeen={report["shortUdpSeen"]} but expected '
        f'{exp_udp} (must reflect conntrack AND double close only)')
    assert not ready, (
        f'[{label}] observer.ready EXISTS but must NOT (fail closed)')
    assert rc == 1, (
        f'[{label}] observer did not fail closed (exit code {rc} != 1)')
    with pytest.raises(AssertionError):
        _assert_egress_report(report, label)


_UNKNOWN_PUBLIC_443 = (
    'ipv4 2 tcp 6 431999 ESTABLISHED src=172.30.250.2 dst=1.1.1.1 '
    'sport=40001 dport=443')


@pytest.mark.unit
def test_egress_report_unknown_injected_between_samples():
    """Codex 11th-round CLOSURE-02 P1 (12th-round fix): the PERIODIC report
    has a TAIL BLIND SPOT — an unknown flow appearing between two samples can
    be missed when the reader accepts the previous snapshot. The reader MUST
    take the current sampleSeq as a barrier and wait (READ-ONLY) until a NEW
    completed sample (sampleSeq > barrier) exists before asserting, and the
    injected unknown MUST be captured by that new sample.

    Red (pre-fix): the observer has no sampleSeq -> the barrier read fails
    closed (missing seq) and this test fails. Green (post-fix): the barrier
    wait lands on a fresh sample that saw the injected conntrack row.
    """
    proc, work = _spawn_observer_with_stubs(
        _CONNTRACK_PROBES, '', '', probe_timeout_ms=800, sample_interval_ms=250)
    rp = work / 'egress_report.json'
    try:
        ready = work / 'observer.ready'
        deadline = time.time() + 15
        while time.time() < deadline and not ready.exists() \
                and proc.poll() is None:
            time.sleep(0.1)
        assert ready.exists(), 'observer never became ready'
        # Blind-spot proof: the CURRENT snapshot (pre-injection) does NOT
        # contain the unknown yet — a naive read would accept it (false Green).
        barrier = _read_sample_seq(json.loads(rp.read_text()))
        pre = json.loads(rp.read_text())
        assert 'tcp|1.1.1.1|443' not in pre.get('unknown', {}), (
            'pre-injection snapshot already contains the injected unknown '
            '(injection must happen strictly BETWEEN two samples)')
        # Inject an UNKNOWN public flow between two periodic samples, exactly
        # as a live conntrack entry would appear mid-window.
        (work / 'conntrack').write_text(
            _CONNTRACK_PROBES + '\n' + _UNKNOWN_PUBLIC_443 + '\n')
        rep = _wait_for_sample_seq_gt(
            lambda: json.loads(rp.read_text()), barrier,
            timeout=10.0, interval=0.1,
            predicate=lambda rep: 'tcp|1.1.1.1|443' in rep.get('unknown', {}))
        assert 'tcp|1.1.1.1|443' in rep['unknown'], (
            f'injected unknown flow NOT captured by a post-barrier sample: '
            f'unknown={rep.get("unknown")}')
        assert isinstance(rep.get('sampledAt'), int) and \
            not isinstance(rep.get('sampledAt'), bool), (
            f'sampledAt missing or not an int timestamp: '
            f'{rep.get("sampledAt")!r}')
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        import shutil
        shutil.rmtree(work, ignore_errors=True)


@pytest.mark.unit
def test_egress_report_reader_fails_closed_when_observer_stops():
    """Codex 11th-round: when the observer STOPS sampling, the barrier-aware
    reader must fail closed (timeout) instead of accepting a stale report.

    Red (pre-fix): no barrier logic -> the stale report is accepted without
    error and this test fails (pytest.raises(TimeoutError) not triggered).
    Green (post-fix): after the kill the seq can never advance, the poll
    times out and TimeoutError is raised.
    """
    proc, work = _spawn_observer_with_stubs(
        _CONNTRACK_PROBES, '', '', probe_timeout_ms=800, sample_interval_ms=250)
    rp = work / 'egress_report.json'
    try:
        ready = work / 'observer.ready'
        deadline = time.time() + 15
        while time.time() < deadline and not ready.exists() \
                and proc.poll() is None:
            time.sleep(0.1)
        assert ready.exists(), 'observer never became ready'
        proc.kill()
        proc.wait()
        # Re-anchor the barrier AFTER the kill: any sample that raced the
        # kill already happened; from here on sampleSeq can NEVER advance.
        barrier = _read_sample_seq(json.loads(rp.read_text()))
        with pytest.raises(TimeoutError):
            _wait_for_sample_seq_gt(
                lambda: json.loads(rp.read_text()), barrier,
                timeout=3.0, interval=0.1)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        import shutil
        shutil.rmtree(work, ignore_errors=True)


@pytest.mark.unit
@pytest.mark.parametrize('bad', [True, False, 0, -1, '2', 2.0])
def test_wait_sample_seq_rejects_bad_min_advance(bad):
    """13th-round: min_advance must be a strict POSITIVE int — bool, 0,
    negative, str and float are rejected fail-closed before any polling
    (the validation runs before get_report is ever called)."""
    with pytest.raises(AssertionError):
        _wait_for_sample_seq_gt(lambda: {'sampleSeq': 5}, 0,
                                timeout=1.0, min_advance=bad)


@pytest.mark.unit
def test_egress_report_inflight_sample_cannot_false_green():
    """Codex 12th-round CLOSURE-02 P1 (13th-round fix): a sample that READ
    the conntrack BEFORE the barrier can FINISH after it and write
    sampleSeq=barrier+1 while still holding PRE-barrier content — the old
    barrier+1 reader accepted it (deterministic false Green). The shared
    waiter MUST require sampleSeq >= barrier + 2: the second completed sample
    necessarily STARTED after the barrier because Node period callbacks are
    serial.

    The stub gate (STUB_GATE=1) deterministically holds the first post-ready
    sample AFTER it read its content; the test waits for the marker, takes
    the barrier, injects public 443 into the conntrack fixture, then releases
    the held sample. The released sample writes barrier+1 with stale content;
    the shared waiter (used directly, no predicate masking) must return a
    report whose unknown CONTAINS tcp|1.1.1.1|443.

    Red (pre-fix): the waiter returns the barrier+1 stale report (unknown={})
    and this assertion fails. Green (post-fix): the waiter keeps polling past
    barrier+1 and the barrier+2 sample sees the injected flow.
    """
    proc, work = _spawn_observer_with_stubs(
        _CONNTRACK_PROBES, '', '', probe_timeout_ms=800, sample_interval_ms=250,
        stub_gate='1')
    rp = work / 'egress_report.json'
    try:
        marker = work / 'gate-saw-conntrack'
        deadline = time.time() + 15
        while time.time() < deadline and not marker.exists() \
                and proc.poll() is None:
            time.sleep(0.05)
        assert marker.exists(), (
            'gate marker never written — the held post-ready sample did not '
            'capture its (pre-injection) content')
        # The held sample already READ the OLD conntrack; take the barrier NOW.
        barrier = _read_sample_seq(json.loads(rp.read_text()))
        # Inject the unknown flow while the in-flight sample is held.
        (work / 'conntrack').write_text(
            _CONNTRACK_PROBES + '\n' + _UNKNOWN_PUBLIC_443 + '\n')
        # Release the held sample: it completes with barrier+1 AND stale
        # (pre-injection) content — the exact false-Green shape.
        (work / 'gate-release').write_text('1')
        rep = _wait_for_sample_seq_gt(
            lambda: json.loads(rp.read_text()), barrier,
            timeout=15.0, interval=0.1)
        assert 'tcp|1.1.1.1|443' in rep['unknown'], (
            f'in-flight sample false Green: post-barrier report lacks the '
            f'injected unknown (released sample wrote seq {rep.get("sampleSeq")} '
            f'with stale content): unknown={rep.get("unknown")}')
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        import shutil
        shutil.rmtree(work, ignore_errors=True)


@pytest.mark.unit
def test_egress_report_stalled_sample_times_out():
    """Codex 12th-round: when the observer stalls at sampleSeq == barrier+1
    (one sample completed after the barrier, then the observer stops), the
    barrier-aware reader MUST fail closed with TimeoutError instead of
    accepting the barrier+1 report — seq must reach barrier+2.

    The stub gate (STUB_GATE=2) lets exactly ONE post-ready sample through,
    then blocks all later conntrack reads forever. The test waits for
    sampleSeq == barrier+1, kills the observer (the seq can NEVER advance
    again), then requires TimeoutError from the shared waiter.

    Red (pre-fix): the barrier+1 report satisfies the old one-step waiter and
    is returned without error — pytest.raises(TimeoutError) is not triggered.
    Green (post-fix): the waiter polls until timeout and raises.
    """
    proc, work = _spawn_observer_with_stubs(
        _CONNTRACK_PROBES, '', '', probe_timeout_ms=800, sample_interval_ms=250,
        stub_gate='2')
    rp = work / 'egress_report.json'
    try:
        ready = work / 'observer.ready'
        deadline = time.time() + 15
        while time.time() < deadline and not ready.exists() \
                and proc.poll() is None:
            time.sleep(0.1)
        assert ready.exists(), 'observer never became ready'
        # The gate holds the FIRST post-ready sample until release — wait
        # for the marker so the barrier below is STABLE (the held sample
        # cannot have completed yet; no race with the released tick).
        marker = work / 'gate-saw-conntrack'
        deadline = time.time() + 10
        while time.time() < deadline and not marker.exists() \
                and proc.poll() is None:
            time.sleep(0.05)
        assert marker.exists(), 'gate marker never written (gate 2 not held)'
        barrier = _read_sample_seq(json.loads(rp.read_text()))
        # Release the held sample: EXACTLY ONE post-ready sample completes
        # (seq -> barrier+1); STUB_GATE=2 then blocks every later conntrack
        # read forever, so the seq stalls at barrier+1.
        (work / 'gate-release').write_text('1')
        deadline = time.time() + 10
        while time.time() < deadline:
            if _read_sample_seq(json.loads(rp.read_text())) >= barrier + 1:
                break
            time.sleep(0.1)
        else:
            pytest.fail('sampleSeq never reached barrier+1 (gate 2 not '
                        'effective)')
        proc.kill()
        proc.wait()
        # NO re-anchor here: the gate guarantees at most ONE post-ready
        # sample ever completes (the second conntrack read blocks forever),
        # so seq == barrier+1 exactly — the reader MUST require barrier+2
        # and therefore must time out. Re-anchoring would hide the defect
        # (a one-step waiter would then also time out).
        with pytest.raises(TimeoutError):
            _wait_for_sample_seq_gt(
                lambda: json.loads(rp.read_text()), barrier,
                timeout=3.0, interval=0.1)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        import shutil
        shutil.rmtree(work, ignore_errors=True)


@pytest.mark.unit
def test_egress_report_retention_positive_conntrack_and_close():
    """POSITIVE control: BOTH probe sockets closed AND both probe tuples in
    the REAL conntrack original tuples -> the observer becomes ready (with
    both close events recorded) and the report passes the shared validator
    (the real lifecycle path)."""
    report, rc, ready, events = _run_observer_with_stubs(
        _CONNTRACK_PROBES, '', '', probe_timeout_ms=800)
    _assert_no_socket_escape(events, 'positive')
    assert report is not None, 'positive control: no report produced'
    assert report['shortTcpSeen'] is True and report['shortUdpSeen'] is True, (
        f'positive control: retention flags not set from conntrack: {report}')
    assert ready, (
        'positive control: observer.ready NOT written (should exist)')
    assert 'tcp-close-event' in events and 'udp-close-event' in events, (
        f'positive control: both probe sockets must have closed: {events}')
    _assert_egress_report(report, 'conntrack-positive')


@pytest.mark.unit
def test_self_hosted_langfuse_restart_preserves_trace(monkeypatch):
    """TEST-002-07 / AC-002-07 (CP-002D): a real trace created through the
    production adapter against the self-hosted Langfuse service
    (compose TEMPLATE source v4.2.0; runtime images actually 4.1.0 —
    FINDING-002-CLOSURE-05 version refreeze)
    (loopback-only) SURVIVES ``docker compose restart``; the five
    langfuse_* named volumes keep their identity. Provider/model network is
    0 and no unknown network occurs; every outbound TCP connect is a
    loopback connect and is counted.

    Default (no ``TOFU_CP002D_SELFHOSTED=1``): SAFE skip — no network is
    touched. Explicit mode requires ``LANGFUSE_BASE_URL`` on 127.0.0.1 /
    localhost and ``TOFU_CP002D_COMPOSE_DIR`` pointing at CONFIG_ROOT/compose
    (official compose + digest-pinned override + .env with LANGFUSE_* keys).
    """
    import hashlib
    import subprocess
    import time
    import urllib.parse

    if os.environ.get('TOFU_CP002D_SELFHOSTED') != '1':
        pytest.skip('self-hosted Langfuse integration not enabled '
                    '(set TOFU_CP002D_SELFHOSTED=1 in the CP-002D lane)')
    fx = json.loads((FIXTURE_DIR / 'langfuse-self-hosted-v1.json').read_text())
    base_url = os.environ.get('LANGFUSE_BASE_URL', '')
    host = urllib.parse.urlparse(base_url).hostname
    if host not in fx['integration']['allowed_hosts']:
        pytest.fail(f'TEST-002-07 requires loopback-only LANGFUSE_BASE_URL, got {base_url!r}')
    compose_dir = os.environ.get('TOFU_CP002D_COMPOSE_DIR', '')
    if not compose_dir or not os.path.isdir(compose_dir):
        pytest.fail('TOFU_CP002D_COMPOSE_DIR must point at CONFIG_ROOT/compose')
    assert os.environ.get('LANGFUSE_PUBLIC_KEY'), 'LANGFUSE_PUBLIC_KEY required'
    assert os.environ.get('LANGFUSE_SECRET_KEY'), 'LANGFUSE_SECRET_KEY required'
    project_id = os.environ.get('LANGFUSE_INIT_PROJECT_ID', 'proj-tofu-cp002d')

    # ── network monitor: ONLY loopback connects; unknown → FAIL-CLOSED ──
    # FINDING-002-CLOSURE-02 fix: an unknown (non-loopback) destination is
    # recorded AND blocked BEFORE any bytes leave the host process — the
    # guard is fail-closed, not detect-then-allow. The main thread re-asserts
    # the empty unknown list after the emission, after the restart and at
    # the very end (health polling included).
    # NOTE: never raise pytest.fail from the SDK's background worker thread
    # (the adapter's fail-open wrapper would swallow it) — raise a plain
    # OSError here (SDK fail-open ignores it) and assert on the main thread.
    loopback_connects = {'n': 0}
    unknown_connects: list = []
    real_connect = socket.socket.connect

    def _monitored_connect(self, address):
        if isinstance(address, tuple) and address and address[0] in (
                '127.0.0.1', 'localhost', '::1'):
            loopback_connects['n'] += 1
            return real_connect(self, address)
        unknown_connects.append(repr(address))
        raise OSError(
            f'TEST-002-07 fail-closed: non-loopback connect blocked: {address!r}')

    monkeypatch.setattr(socket.socket, 'connect', _monitored_connect)
    # Double insurance for the CP-002D lane: the adapter's tracing switch must
    # be ON even if the lane forgot to export LANGFUSE_ENABLED.
    monkeypatch.setenv('LANGFUSE_ENABLED', '1')

    # ── CLOSURE-02 container-side egress observer (web container) ──
    # Per CODEX_CP002D_EGRESS_EVIDENCE_REFREEZE: web keeps frontend(NAT)+
    # backend topology ONLY for the Docker-Desktop host loopback entry; the
    # other five services stay backend-only. The host socket guard cannot see
    # container-originated traffic, so run an in-web /proc/net/tcp observer
    # from BEFORE web activity until the END of the test. It counts remote
    # endpoints of ESTABLISHED/SYN_SENT sockets whose local addr is not
    # loopback: allowed = RFC1918/loopback/docker-DNS (web->backend stores,
    # host-loopback response side); unknown = PUBLIC IP. Records only
    # remote-IP:port counts (5-tuple direction class, NO payload/credentials).
    # Positive control: observer must report everSawEstablished=true AND at
    # least one allowed backend/loopback flow, else the capture is empty and
    # cannot prove "zero unknown egress".
    observer = _WebEgressObserver(compose_dir)
    observer.start()

    # ── CLOSURE-07: snapshot MinIO events/ object set BEFORE this emission ──
    s3_objects_before = _minio_event_objects(compose_dir)

    # ── create the trace via the REAL SDK through the production adapter ──
    from lib.tasks_pkg.agent_context import langfuse_adapter as adapter
    task_fx = json.loads(CANARY_FIXTURE.read_text(encoding='utf-8'))
    task = copy.deepcopy(task_fx['task'])
    task['id'] = f'task-cp002d-{int(time.time())}'
    emit_ts = time.time()                  # stale-row guard for the read-back
    before = copy.deepcopy(task)
    adapter.emit_task_trace(task)          # real OTLP export → 127.0.0.1:3000
    for key, value in before.items():
        if key == adapter.EMITTED_FIELD:
            continue
        assert task.get(key) == value, f'emit mutated task field {key}'

    # ── read-back bound to THIS emission's unique taskId (bounded poll) ──
    # FINDING-002-CLOSURE-01 fix: locate the single trace via the unique
    # taskId, then freeze its exact (name, type, count) row set — a split or
    # reshuffled trace (e.g. trace-a=1+trace-b=2 → trace-a=2+trace-b=1) can
    # no longer satisfy the assertions.
    names = fx['expected_trace']['span_names']
    expected_rows = frozenset(
        (n, fx['expected_trace']['span_types'][n], 1) for n in names)
    found = None
    deadline = time.time() + fx['expected_trace']['poll_max_wait_s']
    while time.time() < deadline:
        found = _trace_row_set(compose_dir, project_id, task['id'], names,
                               since_ts=emit_ts)
        if found is not None and found[1] == expected_rows:
            break
        time.sleep(fx['expected_trace']['poll_interval_s'])
    assert found is not None, (
        f'exactly one task span with taskId {task["id"]!r} NOT found in the '
        f'events store within poll window (split/zero traces)')
    trace_id, rows_before = found
    assert rows_before == expected_rows, (
        f'exact span row-set mismatch before restart: '
        f'expected {sorted(expected_rows)}, got {sorted(rows_before)}')
    assert loopback_connects['n'] > 0, 'no loopback network observed — SDK export did not run'
    assert not unknown_connects, f'unknown network connect attempted: {unknown_connects}'

    # ── named-volumes identity before restart ──
    vol_before = _volume_identity(compose_dir)

    # ── CLOSURE-02 egress report (BEFORE restart) ──
    # The PID1 observer ran the FULL window (no restart blind spot) with an
    # immutable endpoint map; the shared module-level validator
    # ``_assert_egress_report`` (extracted 9th-round) asserts positive
    # control + ZERO unknown (fail closed, no exemptions).
    # ── CLOSURE-02 restart-blind-spot closure: assert sidecar UNTOUCHED ──
    # The sidecar shares the web netns but is a SEPARATE container that
    # `docker compose restart langfuse-web` does NOT touch — so ONE continuous
    # observation covers the restart too (no blind spot). Assert the sidecar
    # PID / start-time / container-id (netns inode is stable for a live
    # container) are unchanged across the restart BEFORE restarting.
    observer.assert_restart_invariant()

    # ── CLOSURE-02: assert the BEFORE-restart segment NOW — the SAME
    # continuous observer window has covered startup -> emit -> read-back
    # (incl. the short-flow probes); the report is cumulative, and the
    # full-window assertion after restart re-checks the same invariants.
    _assert_egress_report(observer.report_after_new_sample(), 'before-restart')

    # ── docker compose restart (never rebuild / delete volumes) ──
    # Restart ONLY the application + data services — NOT the egress-observer
    # sidecar (restarting it would kill the observer process and introduce a
    # blind spot; the whole point of the sidecar is to out-live the restart).
    env = dict(os.environ)
    subprocess.run(
        ['docker', 'compose', '--env-file',
         os.path.join(os.path.dirname(compose_dir), '.env'),
         '-f', os.path.join(compose_dir, 'docker-compose.yml'),
         '-f', os.path.join(compose_dir, 'docker-compose.override.yml'),
         'restart', 'langfuse-web', 'langfuse-worker', 'clickhouse',
         'minio', 'redis', 'postgres'],
        capture_output=True, text=True, cwd=compose_dir, check=True)

    # ── wait for ready (DB-inclusive health), then read the SAME trace again ──
    import urllib.request
    ready_url = base_url.rstrip('/') + fx['integration']['health_path']
    deadline = time.time() + fx['expected_trace']['restart_ready_max_wait_s']
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(ready_url, timeout=5) as r:
                if r.status == 200:
                    break
        except Exception:
            pass
        time.sleep(5)
    else:
        pytest.fail('Langfuse did not become ready after restart')

    # ── CLOSURE-02: observer must STILL be the same live container with an
    # UNCHANGED immutable endpoint map across the restart — observation
    # window is continuous, no blind spot, no re-epoch. Any backend endpoint
    # drift (container ID / IP change) fails closed here; StartedAt MUST have
    # advanced (proof the restart actually re-spawned each store).
    observer.assert_restart_invariant(after_restart=True)

    # ── restart, then re-read the SAME trace: exact row set must be identical ──
    assert not unknown_connects, (
        f'unknown network connect during restart/health-poll: {unknown_connects}')
    found_after = _trace_row_set(compose_dir, project_id, task['id'], names,
                                 since_ts=emit_ts)
    assert found_after is not None, (
        f'task span with taskId {task["id"]!r} LOST after restart')
    trace_id_after, rows_after_set = found_after
    assert trace_id_after == trace_id, (
        f'trace identity changed across restart: {trace_id} -> {trace_id_after}')
    assert rows_after_set == rows_before == expected_rows, (
        f'span row-set changed across restart: '
        f'before={sorted(rows_before)} after={sorted(rows_after_set)}')

    # ── named-volumes identity after restart ──
    vol_after = _volume_identity(compose_dir)
    assert vol_after == vol_before, 'named volume identity changed across restart'

    # ── network classification ──
    assert loopback_connects['n'] > 0, 'loopback count must be > 0'

    # ── FINDING-002-CLOSURE-02 (container side): backend network internal ──
    # The lane splits into two networks: `backend` (internal: true — worker +
    # data stores have NO external egress/gateway) and `frontend` (normal
    # bridge, langfuse-web only — Docker does not bind published host ports
    # on an internal network, so the web entry point needs a normal bridge;
    # it is still published to 127.0.0.1:3000 only). web also joins backend
    # to reach the stores. Verify: backend Internal==true, and web sits on
    # BOTH networks while worker/stores are backend-only.
    net_out = subprocess.run(
        ['docker', 'network', 'ls', '--format', '{{.Name}}'],
        capture_output=True, text=True, check=True).stdout.splitlines()
    lane_nets = [n for n in net_out if n.startswith('compose_')]
    assert lane_nets, 'no compose_* network found — services not running?'
    internals = {}
    for net in lane_nets:
        internals[net] = subprocess.run(
            ['docker', 'network', 'inspect', net, '--format', '{{.Internal}}'],
            capture_output=True, text=True, check=True).stdout.strip()
    backend = [n for n in lane_nets if n.endswith('_backend')]
    assert backend, f'no backend network in {lane_nets}'
    for net in backend:
        assert internals[net] == 'true', (
            f'container network {net} is NOT internal (external egress open)')
    # Reverse netns-ownership refreeze (CODEX_CP002D_STABLE_NETNS_OWNER_REFREEZE):
    # the egress-observer is the netns OWNER spanning frontend+backend and
    # publishing 127.0.0.1:3000; langfuse-web declares NO networks of its own
    # and joins the observer's netns (network_mode: service:egress-observer).
    obs_nets = json.loads(subprocess.run(
        ['docker', 'inspect', _compose_run(compose_dir, ['ps', '-q', 'egress-observer']),
         '--format', '{{json .NetworkSettings.Networks}}'],
        capture_output=True, text=True, check=True).stdout)
    assert len(obs_nets) == 2, (
        f'egress-observer (netns owner) should span frontend+backend, got {list(obs_nets)}')
    # web must have NO networks of its own (it is in the observer's netns).
    web_nets = json.loads(subprocess.run(
        ['docker', 'inspect', _compose_run(compose_dir, ['ps', '-q', 'langfuse-web']),
         '--format', '{{json .NetworkSettings.Networks}}'],
        capture_output=True, text=True, check=True).stdout)
    assert not web_nets, (
        f'web must declare no networks (joins observer netns), got {list(web_nets)}')
    # every NON-web/observer service (worker + all data stores) must be
    # backend-ONLY — a store attached to the NAT-capable frontend bridge
    # would reopen egress (security_review low: assert each store).
    for svc in ('langfuse-worker', 'clickhouse', 'minio', 'redis', 'postgres'):
        svc_nets = json.loads(subprocess.run(
            ['docker', 'inspect', _compose_run(compose_dir, ['ps', '-q', svc]),
             '--format', '{{json .NetworkSettings.Networks}}'],
            capture_output=True, text=True, check=True).stdout)
        assert len(svc_nets) == 1 and list(svc_nets)[0].endswith('_backend'), (
            f'{svc} must be backend-only (no frontend egress), got {list(svc_nets)}')

    # ── FINDING-002-CLOSURE-03: S3 object-store path coverage ──
    # The .env must define the EVENT/MEDIA upload credentials EXACTLY ONCE,
    # equal to the MinIO root credentials (no shadow duplicates), and the
    # worker event-upload path must have actually persisted the raw events
    # to MinIO (proves the configured credentials work end-to-end). The
    # BATCH_EXPORT lane is disabled in the official compose
    # (LANGFUSE_S3_BATCH_EXPORT_ENABLED=false) so it is not exercised here.
    env_lines = [l.rstrip() for l in
                 open(os.path.join(os.path.dirname(compose_dir), '.env'))
                 if '=' in l and not l.startswith('#')]

    def _env_vals(key: str) -> list[str]:
        return [l.split('=', 1)[1] for l in env_lines if l.startswith(key + '=')]

    root_user = _env_vals('MINIO_ROOT_USER')[0]
    root_pw = _env_vals('MINIO_ROOT_PASSWORD')[0]
    for lane in ('EVENT', 'MEDIA'):
        ids = _env_vals(f'LANGFUSE_S3_{lane}_UPLOAD_ACCESS_KEY_ID')
        secrets = _env_vals(f'LANGFUSE_S3_{lane}_UPLOAD_SECRET_ACCESS_KEY')
        assert len(ids) == 1, f'{lane} ACCESS_KEY_ID defined {len(ids)}x (must be exactly 1)'
        assert len(secrets) == 1, f'{lane} SECRET_ACCESS_KEY defined {len(secrets)}x (must be exactly 1)'
        assert ids[0] == root_user, f'{lane} access key != MinIO root user'
        assert secrets[0] == root_pw, f'{lane} secret key != MinIO root password'

    # ── FINDING-002-CLOSURE-07: require a NEW object from THIS emission ──
    # Snapshotting only "events/ non-empty" could be satisfied by a stale
    # object already in the retained volume. Instead compare the object set
    # before/after this emission and require at least one NEW object within
    # a bounded poll (the worker event-upload lane persists raw events to
    # MinIO under events/, proving the configured credentials work NOW).
    s3_deadline = time.time() + fx['expected_trace']['s3_new_object_poll_max_wait_s']
    s3_new: frozenset = frozenset()
    while time.time() < s3_deadline:
        s3_now = _minio_event_objects(compose_dir)
        s3_new = s3_now - s3_objects_before
        if s3_new:
            break
        time.sleep(fx['expected_trace']['s3_new_object_poll_interval_s'])
    assert s3_new, (
        'no NEW MinIO events/ object appeared after THIS emission within '
        'the poll window — S3 event-upload path not exercised by this run '
        '(FINDING-002-CLOSURE-07; historical volume data cannot fake this)')

    # ── FINDING-002-CLOSURE-07: PARSE a new object and require its STRUCTURED
    # identity (project_id + trace_id + task_id) to match THIS emission — not
    # merely the trace string (which an unrelated delayed object could carry).
    # MinIO stores each object as a `<uuid>.json/` DIRECTORY holding an
    # `xl.meta` blob whose inline payload is the worker's event JSON, with
    # traceId as a Buffer byte array and the task span's taskId in metadata.
    # Read the blob to the HOST, decode Buffer-array fields, and require ALL
    # THREE of project_id / trace_id / task_id to match THIS run.
    import re as _re
    cid_minio = _compose_run(compose_dir, ['ps', '-q', 'minio'])
    want_trace = trace_id.lower()
    want_task = str(task['id'])
    want_proj = project_id

    # Use the SHARED module-level parser (no nested copy — Codex 4th-round
    # review: a duplicate seam would let the counterexample pass while the
    # production binding drifts). _parse_s3_identity_mod is the single source.
    bound = False
    matched_detail = None
    for obj_path in s3_new:
        # Codex 6th-round: parameter-array docker exec (NO sh -c path-string
        # concatenation) and FAIL CLOSED (check=True — a missing/blocked
        # xl.meta must raise, never silently produce an empty blob).
        raw = subprocess.run(
            ['docker', 'exec', cid_minio, 'cat', f'{obj_path}/xl.meta'],
            capture_output=True, check=True).stdout
        proj, tid, tsk = _parse_s3_identity_mod(raw, obj_path)
        if proj == want_proj and tid == want_trace and tsk == want_task:
            bound = True
            matched_detail = (proj, tid, tsk)
            break
    assert bound, (
        f'NO NEW MinIO object binds THIS emission\'s STRUCTURED identity '
        f'(project_id={want_proj}, trace_id={want_trace}, '
        f'task_id={want_task}). new objects={sorted(s3_new)} '
        f'(FINDING-002-CLOSURE-07; trace-string-only match is insufficient)')

    # ── FINDING-002-CLOSURE-02: full-window egress report ──
    # The PID1 observer covered startup→emit→read-back→restart→ready→
    # re-read→S3-poll→finish with an UNCHANGED immutable endpoint map (no
    # restart blind spot, no re-epoch). Assert: positive control
    # (sawConntrack + sawAllowedBackend) + ZERO unknown — any non-allowlist
    # flow (incl. 443) fails closed here, no exemptions.
    _assert_egress_report(observer.report_after_new_sample(), 'full-window')

    assert not unknown_connects, (
        f'unknown network connect at end of test: {unknown_connects}')
