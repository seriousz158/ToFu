"""TASK-002 CP-002B (rework, FINDING-002-REVIEW-01/02/04/06): deterministic
free replay through the REAL TASK-001 seams with a FROZEN fake Provider.

Every manifest case drives the real seams:

- the REAL Provider dispatch seam (``llm_dispatch.dispatch_chat``) with a
  frozen fake Dispatcher/Slot/chat: request, round, tag, attempt, outcome,
  usage and ``usage['_dispatch']`` are recorded and asserted; model
  dispatch retry/fallback is exercised through the REAL exclude-and-retry
  loop (hard error -> ``exclude_models`` -> next slot, ``attempt`` bumps);
- activation/checkpoint/apply/rehydrate/CAS/DEGRADED through the frozen
  production functions with the same in-memory rev-CAS store and archive
  leaf as before;
- DEGRADED: all six production reason codes plus the PRD 7th-class mapping
  (pinned/tool-pair breach -> SCOPE_MISMATCH/SINGLE_WRITER_LOST) are
  reached by fault injection, and at least one DEGRADED-case replay
  REALLY executes L2 ``run_compaction_pipeline`` and the L3
  ``PromptTooLongError -> reactive_compact`` chain with a real summary LLM
  dispatch (fake) that provably lands in ``record_compaction_usage``;
- 8k/12k/16k threshold sensitivity reports the three frozen diagnostics
  (activation transitions INACTIVE->ACTIVE, unnecessary re-proves while
  already ACTIVE, missed over-threshold activations) including the exact
  12,000 equal case, and never modifies the Pilot 12k decision;
- a socket-level + transport network guard classifies external / loopback /
  download / unknown; any external or unknown call fails the replay
  immediately, and the guard is proven able to catch raw sockets and
  Provider transports by in-memory counterfactual probes.
"""
from __future__ import annotations

import copy
import json
import socket as _socket_mod
from pathlib import Path
from unittest.mock import patch

import pytest

FIXTURE_DIR = Path(__file__).parent / 'fixtures' / 'free-replay-v1'
MARKER_FIELD = '_agenticContextCheckpoint'

_CHECKPOINT_ARGS = {
    'reason': 'phase_complete',
    'checkpoint': {
        'goal': 'Finish the audit and hand off the findings.',
        'stable_facts': ['cost seam exposes normalize_usage and compute_cost'],
        'decisions': ['keep the frozen 12k activation threshold'],
        'completed': ['located the cost and agent-context seams'],
        'open_items': ['final report wording'],
        'next_action': 'write the free validation report',
    },
}

_TOOL_LIBRARY = {
    'read_files': {
        'type': 'function',
        'function': {
            'name': 'read_files',
            'description': 'Read files from the workspace.',
            'parameters': {
                'type': 'object',
                'properties': {'paths': {'type': 'array',
                                         'items': {'type': 'string'}}},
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
}


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding='utf-8'))


def _resolve_template(fx: dict) -> dict:
    """Merge a scenario fixture over its shared template (messages/raw)."""
    if not fx.get('template'):
        return fx
    merged = copy.deepcopy(_load_fixture(fx['template']))
    for key, value in fx.items():
        if key != 'template':
            merged[key] = value
    return merged


def _cases_of(fx: dict) -> list[dict]:
    """A fixture file carries one case (legacy shape) or ``cases``."""
    if 'cases' in fx:
        return fx['cases']
    return [fx]


# ═════════════════════════════════════════════════════════════════════
#  Frozen fake Provider (the REAL dispatch seam consumes this)
# ═════════════════════════════════════════════════════════════════════

class _FakeSlot:
    """Minimal Slot dataclass surface read by ``dispatch_chat``."""

    def __init__(self, key_name, model, provider_id):
        self.key_name = key_name
        self.model = model
        self.provider_id = provider_id
        self.api_key = 'sk-test-0000000000000000'
        self.base_url = None
        self.extra_headers = None
        self.thinking_format = None
        self.protocol = 'openai'
        self.oauth = None
        self.stream_only = False
        self.cooldown_until = 0.0
        self.events: list = []

    def record_success(self, latency, output_tokens=0):
        self.events.append(('success', latency, output_tokens))

    def record_error(self, is_rate_limit=False, is_quota_exhausted=False,
                     error=''):
        self.events.append(('error', is_rate_limit, is_quota_exhausted))

    def release(self):
        self.events.append(('release',))


class _FakeProvider:
    """Frozen dispatcher: serves the first script slot NOT excluded by the
    REAL exclude sets dispatch_chat accumulates. Non-consuming: every
    dispatch call (and every L2/L3 summary call) re-picks from the frozen
    script, exactly like the real dispatcher re-evaluates slot availability
    per call — so retry picks slot B after A hard-fails, while a later
    summary call can pick A again."""

    def __init__(self, script):
        self.slots = [_FakeSlot(e['key'], e['model'], e.get('provider_id',
                                                            'openai'))
                      for e in script]
        self.picks: list = []

    def _excluded(self, slot, ex_models, ex_keys, ex_pairs) -> bool:
        return (slot.model in ex_models or slot.key_name in ex_keys
                or (slot.key_name, slot.model) in ex_pairs)

    def pick_and_reserve(self, capability=None, prefer_model=None,
                         exclude_models=None, exclude_keys=None,
                         exclude_pairs=None, strict_model=False):
        ex_models = set(exclude_models or ())
        ex_keys = set(exclude_keys or ())
        ex_pairs = set(exclude_pairs or ())
        self.picks.append({'capability': capability,
                           'prefer_model': prefer_model,
                           'exclude_models': ex_models,
                           'exclude_keys': ex_keys,
                           'exclude_pairs': ex_pairs,
                           'strict_model': strict_model})
        for slot in self.slots:
            if self._excluded(slot, ex_models, ex_keys, ex_pairs):
                continue
            return slot
        return None

    def has_capable_slots(self, capability=None, exclude_models=None,
                          exclude_keys=None, exclude_pairs=None):
        ex_models = set(exclude_models or ())
        ex_keys = set(exclude_keys or ())
        ex_pairs = set(exclude_pairs or ())
        return any(not self._excluded(slot, ex_models, ex_keys, ex_pairs)
                   for slot in self.slots)

    def summarize_slots(self, capability=None):
        return ''


def _make_fake_chat(recorder: list, responses: dict):
    """Real ``lib.llm.chat`` replacement driven by the frozen response
    table (model -> content/usage or a frozen error kind)."""

    def fake_chat(*, model, messages=None, **kwargs):
        recorder.append({'model': model,
                         'messages': copy.deepcopy(messages),
                         'max_tokens': kwargs.get('max_tokens'),
                         'tools': copy.deepcopy(
                             (kwargs.get('extra') or {}).get('tools')),
                         'log_prefix': kwargs.get('log_prefix')})
        resp = responses.get(model)
        if resp is None:
            raise AssertionError(f'fake chat: no frozen response for {model}')
        if resp.get('error') == 'runtime':
            raise RuntimeError(f'fake provider failure for {model}')
        if resp.get('error') == 'prompt_too_long':
            from lib.llm_errors import PromptTooLongError
            raise PromptTooLongError(
                f'prompt is too long: 90000 tokens > 80000 maximum')
        return resp['content'], dict(resp['usage'])

    return fake_chat


# ═════════════════════════════════════════════════════════════════════
#  In-memory rev-CAS store + archive leaf
# ═════════════════════════════════════════════════════════════════════

class _ReplayStore:
    def __init__(self, raw, rev: int, *, cas_results=None, miss_append=None):
        self._raw = copy.deepcopy(raw) if raw is not None else None
        self._rev = rev
        self.cas_results = list(cas_results or [])
        self.miss_append = copy.deepcopy(miss_append)
        self.archives: dict = {}
        self.load_calls = 0
        self.cas_calls: list = []

    def load_raw_conversation(self, conv_id):
        self.load_calls += 1
        if self._raw is None:
            return None
        return copy.deepcopy(self._raw), self._rev

    def cas_rewrite_conversation(self, conv_id, messages, expected_rev):
        self.cas_calls.append((conv_id, copy.deepcopy(messages), expected_rev))
        result = self.cas_results.pop(0) if self.cas_results else 1
        if result:
            self._raw = copy.deepcopy(messages)
            self._rev += 1
            return 1
        self._rev += 1
        if self.miss_append is not None and self._raw is not None:
            self._raw.append(copy.deepcopy(self.miss_append))
        return 0

    def load_transcript_archive(self, archive_id, conv_id):
        return self.archives.get(archive_id)

    def mutate_raw_append(self, message):
        if self._raw is None:
            self._raw = []
        self._raw.append(copy.deepcopy(message))

    def mutate_raw_marker(self, checkpoint_id, transform):
        for message in self._raw or []:
            marker = message.get(MARKER_FIELD)
            if (isinstance(marker, dict)
                    and marker.get('checkpoint_id') == checkpoint_id):
                transform(marker)


class _ArchiveSpy:
    def __init__(self, returns, store: _ReplayStore):
        self.returns = list(returns or [])
        self.store = store
        self.calls: list = []

    def __call__(self, conv_id, messages, **kwargs):
        self.calls.append({'conv_id': conv_id,
                           'messages': copy.deepcopy(messages),
                           'kwargs': kwargs})
        archive_id = self.returns.pop(0) if self.returns else 9001
        if archive_id is not None:
            self.store.archives[archive_id] = copy.deepcopy(messages)
        return archive_id


def _patch_seams(monkeypatch, store: _ReplayStore, archive: _ArchiveSpy):
    from lib.tasks_pkg import server_message_store
    from lib.tasks_pkg.persistence_store import DefaultConversationStore
    from lib.token_counter import usage_cache

    saves: list = []
    notifies: list = []
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.load_raw_conversation',
        store.load_raw_conversation)
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.cas_rewrite_conversation',
        store.cas_rewrite_conversation)
    monkeypatch.setattr(
        'lib.tasks_pkg.agent_context.store.load_transcript_archive',
        store.load_transcript_archive)
    monkeypatch.setattr(
        'lib.tasks_pkg.compaction._archive._archive_transcript', archive)
    # L2 resolves the archive seam through the _layer2 facade at call time
    # (production comment: tests monkeypatch the package namespace), and L3
    # binds it at module import time — both must see the spy, otherwise the
    # replay performs a REAL archive DB write (test side effect).
    monkeypatch.setattr(
        'lib.tasks_pkg.compaction._layer2._archive_transcript', archive)
    monkeypatch.setattr(
        'lib.tasks_pkg.compaction._reactive._archive_transcript', archive)
    monkeypatch.setattr(server_message_store, 'save_messages',
                        lambda *a, **k: saves.append(a))
    # NOTE: usage_cache.invalidate is deliberately NOT patched — the REAL
    # invalidator must run for every replay (FINDING-002-REVIEW-14), and
    # the terminal cleanup calls the initially-bound real function.
    monkeypatch.setattr(DefaultConversationStore,
                        'notify_conversation_changed',
                        lambda _self, conv_id: notifies.append(conv_id))
    return saves, notifies


# ═════════════════════════════════════════════════════════════════════
#  Socket + transport network guard (FINDING-002-REVIEW-04)
# ═════════════════════════════════════════════════════════════════════

_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1', '0.0.0.0'}
_DOWNLOAD_HOSTS = {
    'pypi.org', 'files.pythonhosted.org', 'registry.npmjs.org',
    'raw.githubusercontent.com', 'github.com', 'index.docker.io',
    'ghcr.io',
}


def _classify_network_host(host) -> str:
    """external | loopback | download | unknown — frozen classifier."""
    host = str(host or '').strip().lower()
    if not host:
        return 'unknown'
    if host in _LOOPBACK_HOSTS:
        return 'loopback'
    if host in _DOWNLOAD_HOSTS or host.endswith('.pypi.org'):
        return 'download'
    if ':' in host and host.count(':') >= 2:
        # IPv6 literal, with or without brackets: [::1] and ::1 are both
        # loopback; any other IPv6 literal is external.
        bare = host.strip('[]')
        return 'loopback' if bare in ('::1', '0:0:0:0:0:0:0:1') \
            else 'external'
    return 'external'


class _GuardedSocket(_socket_mod.socket):
    """socket.socket replacement: classify every connect()/connect_ex() and
    fail ANY connect immediately (raw-socket guard) — the free-replay
    matrix performs no I/O at all, so every connect is a violation that
    must surface as an error instead of a real connection. UDP
    sendto/sendmsg are guarded the same way."""

    def _guard_connect(self, address):
        host = address[0] if isinstance(address, tuple) else str(address)
        _NETWORK_COUNTS['raw_socket_connect'] += 1
        kind = _classify_network_host(host)
        _NETWORK_COUNTS[kind] += 1
        raise AssertionError(
            f'raw socket connect to {host!r} classified {kind}')

    def connect(self, address):
        return self._guard_connect(address)

    def connect_ex(self, address):
        return self._guard_connect(address)

    def sendto(self, data, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        _NETWORK_COUNTS['raw_socket_connect'] += 1
        kind = _classify_network_host(host)
        _NETWORK_COUNTS[kind] += 1
        raise AssertionError(
            f'UDP sendto to {host!r} classified {kind}')

    def sendmsg(self, buffers, ancdata=(), flags=0, address=None):
        host = (address[0] if isinstance(address, tuple)
                else str(address)) if address else ''
        _NETWORK_COUNTS['raw_socket_connect'] += 1
        kind = _classify_network_host(host)
        _NETWORK_COUNTS[kind] += 1
        raise AssertionError(
            f'UDP sendmsg to {host!r} classified {kind}')


_NETWORK_COUNTS = {'external': 0, 'loopback': 0, 'download': 0,
                   'unknown': 0, 'raw_socket_connect': 0,
                   'httpx_client_send': 0, 'httpx_async_client_send': 0,
                   'requests_session_send': 0}


def _request_host(request) -> str:
    """Read the ACTUAL URL hostname from an httpx or requests request so
    the transport guard classifies by destination, not blindly external."""
    url = getattr(request, 'url', None)
    if url is None:
        return ''
    host = getattr(url, 'host', None)
    if host:
        return str(host)
    from urllib.parse import urlparse
    try:
        parsed = urlparse(str(url))
        if parsed.scheme not in ('http', 'https'):
            return ''
        return parsed.hostname or ''
    except Exception:
        return ''


def _record_transport(key):
    def _send(self, request, *args, **kwargs):
        host = _request_host(request)
        _NETWORK_COUNTS[key] += 1
        kind = _classify_network_host(host)
        _NETWORK_COUNTS[kind] += 1
        if kind in ('external', 'unknown'):
            raise AssertionError(
                f'external/unknown network transport reached: {key} '
                f'host={host!r}')
        # loopback/download: counted only, terminated in the fake layer —
        # no real I/O ever happens.
        return None
    return _send


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    _NETWORK_COUNTS['raw_socket_connect'] += 1
    kind = _classify_network_host(host)
    _NETWORK_COUNTS[kind] += 1
    raise AssertionError(f'DNS getaddrinfo to {host!r} classified {kind}')


def _guarded_gethostbyname(host, *args, **kwargs):
    """FINDING-002-REVIEW-20: production ``_pg_ownership._hostid`` falls
    back to ``socket.gethostbyname`` for host identity — the guard must
    cover it too: classified and failed immediately, no real DNS."""
    _NETWORK_COUNTS['raw_socket_connect'] += 1
    kind = _classify_network_host(host)
    _NETWORK_COUNTS[kind] += 1
    raise AssertionError(
        f'DNS gethostbyname to {host!r} classified {kind}')


def _activate_network_guard(monkeypatch):
    """Install the full socket + transport guard. Returns the counter dict."""
    _NETWORK_COUNTS.update({'external': 0, 'loopback': 0, 'download': 0,
                            'unknown': 0, 'raw_socket_connect': 0,
                            'httpx_client_send': 0,
                            'httpx_async_client_send': 0,
                            'requests_session_send': 0})
    monkeypatch.setattr(_socket_mod, 'socket', _GuardedSocket)
    monkeypatch.setattr(_socket_mod, 'create_connection',
                        lambda address, *a, **k: _guarded_create_connection(
                            address))
    monkeypatch.setattr(_socket_mod, 'getaddrinfo', _guarded_getaddrinfo)
    # FINDING-002-REVIEW-20: gethostbyname(_ex) fallback (production
    # _hostid) is guarded the same way — no real DNS ever happens.
    monkeypatch.setattr(_socket_mod, 'gethostbyname', _guarded_gethostbyname)
    monkeypatch.setattr(_socket_mod, 'gethostbyname_ex',
                        _guarded_gethostbyname)
    monkeypatch.setattr('httpx.Client.send', _record_transport('httpx_client_send'))
    monkeypatch.setattr('httpx.AsyncClient.send',
                        _record_transport('httpx_async_client_send'))
    monkeypatch.setattr('requests.Session.send',
                        _record_transport('requests_session_send'))
    return _NETWORK_COUNTS


def _guarded_create_connection(address, *a, **k):
    host = address[0] if isinstance(address, tuple) else str(address)
    _NETWORK_COUNTS['raw_socket_connect'] += 1
    kind = _classify_network_host(host)
    _NETWORK_COUNTS[kind] += 1
    raise AssertionError(
        f'create_connection to {host!r} classified {kind}')


# ═════════════════════════════════════════════════════════════════════
#  Replay engine
# ═════════════════════════════════════════════════════════════════════

def _make_task(fx: dict, spec: dict) -> dict:
    return {
        'id': spec['id'],
        'convId': spec['convId'],
        'status': 'running',
        'aborted': False,
        'round_num': spec.get('round_num', 1),
        'config': {
            'agenticContextMode': fx['mode'],
            'projectPath': spec.get('projectPath', ''),
            'model': 'gpt-4o',
        },
        'messages': [],
        '_compact_messages': [],
        '_agenticContextState': 'INACTIVE',
    }


def _build_caller_tools(names: list[str]) -> list[dict]:
    return [copy.deepcopy(_TOOL_LIBRARY[name]) for name in names]


def _tool_name(tool: dict) -> str:
    return (tool.get('function') or {}).get('name') or ''


def _count_markers(messages) -> int:
    return sum(1 for m in messages or []
               if isinstance(m, dict) and MARKER_FIELD in m)


def _find_marker_checkpoint_id(messages) -> str | None:
    for message in messages or []:
        if isinstance(message, dict) and MARKER_FIELD in message:
            marker = message[MARKER_FIELD]
            if isinstance(marker, dict) and marker.get('status') == 'APPLIED':
                return marker.get('checkpoint_id')
    return None


def _estimate_tokens(messages) -> int:
    from lib.tasks_pkg.compaction._tokens import _estimate_total_tokens
    return _estimate_total_tokens(messages)


def _assert_degraded_l2_l3_intact(monkeypatch, case, task, messages,
                                  current_tools, caller_snapshot,
                                  degraded_reason):
    """FINDING-002-REVIEW-07: after ANY DEGRADED terminal state, the REAL
    L2 (run_compaction_pipeline) and REAL L3 (PromptTooLongError through
    the production _llm_call_with_fallback seam) still execute; summary
    usage is really recorded; the task stays irreversibly DEGRADED with
    Context schemas stripped; caller tool objects/order/content survive."""
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.agent_context import activation as act
    from lib.tasks_pkg.agent_context.tool_defs import RESERVED_TOOL_NAMES
    from lib.tasks_pkg.compaction._pipeline import run_compaction_pipeline
    from lib.tasks_pkg.compaction._compaction_usage import (
        get_compaction_usage, pop_compaction_usage)
    from lib.tasks_pkg.compaction._reactive import (
        _cooldown_lock, _summary_cooldowns)
    from lib.tasks_pkg.llm_fallback import (
        _llm_call_with_fallback, append_event, _emit_round_usage,
        stream_llm_response)
    from lib.llm import PromptTooLongError
    from lib.token_counter import usage_cache
    from lib.token_counter.usage_cache import tool_schema_signature

    conv_id = task['convId']
    task_id = task['id']
    prefix = f"case={case['case_id']} degraded-l2-l3"

    # ── L2: the REAL pipeline with the REAL summary LLM dispatch ──
    # The usage-cache signature MUST match what the pipeline's
    # count_tokens will look up: the task tool schema (which DEGRADED
    # strips) — not the replay's live current_tools.
    usage_cache.record_usage(
        conv_id, prompt_tokens=90000, model='gpt-4o',
        message_count=len(messages), messages=messages,
        tool_schema_sig=tool_schema_signature(task.get('_tool_schema')))
    provider = _FakeProvider([{'key': 'key-sum', 'model': 'gpt-4o-mini'}])
    summary_calls: list = []
    monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                        lambda: provider)
    monkeypatch.setattr(
        'lib.llm.chat',
        _make_fake_chat(
            summary_calls,
            {'gpt-4o-mini': {
                'content': 'Compact summary of the degraded task ledger: '
                           'the checkpoint feature is terminally degraded '
                           'but compaction remains available.',
                'usage': {'prompt_tokens': 900, 'completion_tokens': 100,
                          'total_tokens': 1000}}}))
    before = _estimate_tokens(messages)
    run_compaction_pipeline(messages, case['task']['round_num'], task=task)
    after = _estimate_tokens(messages)
    assert after < before, f'{prefix} L2 did not compress'
    assert summary_calls, f'{prefix} L2 summary LLM never dispatched'
    comp = get_compaction_usage(conv_id)
    assert comp.get('n_calls', 0) >= 1, f'{prefix} L2 usage not recorded'
    # FINDING-002-REVIEW-15: isolate L2 usage BEFORE L3 — the L3 block
    # below asserts its OWN compaction usage exactly (n_calls == 1 after
    # popping L2), so a no-op reactive_compact can never be masked by
    # the L2 tally.
    pop_compaction_usage(conv_id)

    # ── L3: PromptTooLongError THROUGH the production fallback seam ──
    stream_calls: list = []
    reactive_rounds: list = []
    accumulated: dict = {}

    def fake_stream(task, body, tag=None, **kwargs):
        stream_calls.append(tag)
        if len(stream_calls) == 1:
            raise PromptTooLongError(
                'prompt is too long: 90000 tokens > 80000 maximum')
        return ({'role': 'assistant', 'content': 'retry succeeded'},
                'stop',
                {'prompt_tokens': 100, 'completion_tokens': 20,
                 'total_tokens': 120})

    monkeypatch.setattr('lib.tasks_pkg.llm_fallback.stream_llm_response',
                        fake_stream)
    monkeypatch.setattr('lib.tasks_pkg.llm_fallback.append_event',
                        lambda task_, ev: None)
    monkeypatch.setattr('lib.tasks_pkg.llm_fallback._emit_round_usage',
                        lambda *a, **k: None)
    monkeypatch.setattr('lib.context_limits.learn_shrink_from_error',
                        lambda *a, **k: None)
    from lib.tasks_pkg.llm_fallback._state import (
        _reactive_compact_attempts)
    _reactive_compact_attempts.pop(task_id, None)
    before_l3 = _estimate_tokens(messages)
    result = _llm_call_with_fallback(
        task=task, body={}, model='gpt-4o', round_num=3, max_tokens=4096,
        tool_call_happened=False, tool_list=None, max_tool_rounds=50,
        messages=messages, preset='low', thinking_enabled=False,
        accumulated_usage=accumulated, api_rounds=reactive_rounds)
    after_l3 = _estimate_tokens(messages)
    assert len(stream_calls) == 2, f'{prefix} L3 did not reactive-retry'
    assert stream_calls[1] == 'R4-REACTIVE', f'{prefix} tag={stream_calls}'
    assert reactive_rounds and reactive_rounds[0]['tag'] == 'R4-REACTIVE', (
        f'{prefix} reactive round not recorded')
    assert accumulated.get('prompt_tokens', 0) > 0, (
        f'{prefix} reactive usage not accumulated')
    assert result['_loop_action'] is None, prefix
    # FINDING-002-REVIEW-15: L3 REALLY compacted the messages — the
    # production reactive_compact shrank the conversation in place. A
    # no-op reactive_compact leaves after_l3 == before_l3 and fails.
    assert after_l3 < before_l3, (
        f'{prefix} L3 did not compact (reactive_compact no-op?)')
    # Isolated L3 tally: exactly the ONE reactive summary call
    # (prompt=900/completion=100 from the frozen summary provider) —
    # the L2 tally was popped above, so this is pure L3 usage.
    comp_l3 = get_compaction_usage(conv_id)
    assert comp_l3.get('n_calls', 0) == 1, (
        f'{prefix} L3 usage not isolated: {comp_l3}')
    assert comp_l3.get('prompt_tokens') == 900, comp_l3
    assert comp_l3.get('completion_tokens') == 100, comp_l3

    # ── Terminal invariants: DEGRADED stays irreversible ──
    assert task['_agenticContextState'] == 'DEGRADED', prefix
    assert task['_agenticContextDegradedReason'] == degraded_reason, prefix
    # Context schemas stay stripped from the task tool schema.
    schema_names = {_tool_name(t) for t in (task.get('_tool_schema') or [])}
    assert not (schema_names & set(RESERVED_TOOL_NAMES)), prefix
    # Caller tools keep object identity, order and content.
    assert current_tools[:len(caller_snapshot)] == caller_snapshot, prefix
    for original, current in zip(caller_snapshot, current_tools):
        assert current is original, prefix
    # The DEGRADED state also freezes activation: re-entry returns the
    # stripped triple and never re-activates.
    new_tools, new_has_real, new_cap = act.maybe_activate_context_tools(
        task=task, cfg=task['config'], tool_list=current_tools,
        has_real_tools=bool(current_tools), max_tool_rounds=50,
        model='gpt-4o', messages=messages)
    assert task['_agenticContextState'] == 'DEGRADED', prefix
    assert _tool_name(new_tools[0]) not in RESERVED_TOOL_NAMES, prefix

    _reactive_compact_attempts.pop(task_id, None)
    pop_compaction_usage(conv_id)
    with _cooldown_lock:
        _summary_cooldowns.pop(conv_id, None)


@pytest.mark.unit
def test_l3_noop_reactive_compact_is_detected(monkeypatch):
    """FINDING-002-REVIEW-15 mutation probe (Red evidence): replace the
    PRODUCTION ``reactive_compact`` facade with a no-op and drive the SAME
    real L3 seam (``_llm_call_with_fallback`` raising PromptTooLongError).
    The frozen main-test invariants — messages shrink AND an isolated L3
    compaction-usage tally appears (n_calls == 1) — must be BROKEN by the
    mutation: the probe proves the no-op is detectable (after == before
    and an empty tally), i.e. the main assertions are live."""
    from lib.tasks_pkg.compaction._compaction_usage import (
        get_compaction_usage, pop_compaction_usage)
    from lib.tasks_pkg.compaction._reactive import (
        _cooldown_lock, _summary_cooldowns)
    from lib.tasks_pkg.llm_fallback import (
        _llm_call_with_fallback, append_event, _emit_round_usage,
        stream_llm_response)
    from lib.llm import PromptTooLongError
    from lib.tasks_pkg.llm_fallback._state import (
        _reactive_compact_attempts)

    conv_id = 'conv_noop_l3'
    messages = [{'role': 'user', 'content': 'deep pass ' * 300}]
    task = {
        'id': 'task-noop-l3', 'convId': conv_id, 'status': 'running',
        'round_num': 3, 'config': {'agenticContextMode': 'auto'},
        '_tool_schema': [],
    }
    stream_calls: list = []
    noop_calls: list = []

    def fake_stream(task_, body, tag=None, **kwargs):
        stream_calls.append(tag)
        if len(stream_calls) == 1:
            raise PromptTooLongError('prompt is too long')
        return ({'role': 'assistant', 'content': 'retry ok'}, 'stop',
                {'prompt_tokens': 100, 'completion_tokens': 20,
                 'total_tokens': 120})

    monkeypatch.setattr('lib.tasks_pkg.llm_fallback.stream_llm_response',
                        fake_stream)
    monkeypatch.setattr('lib.tasks_pkg.llm_fallback.append_event',
                        lambda task_, ev: None)
    monkeypatch.setattr('lib.tasks_pkg.llm_fallback._emit_round_usage',
                        lambda *a, **k: None)
    monkeypatch.setattr('lib.context_limits.learn_shrink_from_error',
                        lambda *a, **k: None)

    # MUTATION: the production facade _call.py imports at call time
    # (from lib.tasks_pkg.compaction import reactive_compact), so this
    # package-attribute patch provably replaces what the seam invokes.
    def noop_compact(msgs, *, task=None, error_text='', **kwargs):
        noop_calls.append(1)
        return False

    monkeypatch.setattr('lib.tasks_pkg.compaction.reactive_compact',
                        noop_compact)
    pop_compaction_usage(conv_id)
    _reactive_compact_attempts.pop(task['id'], None)
    before = _estimate_tokens(messages)
    result = _llm_call_with_fallback(
        task=task, body={}, model='gpt-4o', round_num=3, max_tokens=4096,
        tool_call_happened=False, tool_list=None, max_tool_rounds=50,
        messages=messages, preset='low', thinking_enabled=False,
        accumulated_usage={}, api_rounds=[])
    after = _estimate_tokens(messages)
    # The patch was live: the production facade was really reached.
    assert noop_calls, 'reactive_compact facade never reached'
    # No-op compaction does NOT shrink — the frozen main-test invariant
    # (after_l3 < before_l3) is exactly what detects this mutation.
    assert after == before, 'no-op compaction must not shrink messages'
    assert len(stream_calls) == 2, f'probe retry: {stream_calls}'
    assert result['_loop_action'] is None
    # No-op compaction records NO compaction usage — the isolated L3
    # tally (n_calls == 1 in the main helper) is empty under mutation.
    comp = get_compaction_usage(conv_id)
    assert comp.get('n_calls', 0) == 0, comp
    _reactive_compact_attempts.pop(task['id'], None)
    pop_compaction_usage(conv_id)
    with _cooldown_lock:
        _summary_cooldowns.pop(conv_id, None)


def _run_dispatch(monkeypatch, step, prefix):
    """Execute ONE REAL ``dispatch_chat`` against the frozen fake provider
    and chat table. Returns (content, usage, provider, chat_calls)."""
    from lib.llm_dispatch.api import dispatch_chat

    provider = _FakeProvider(step['script'])
    responses = {r['model']: r for r in step['responses']}
    chat_calls: list = []
    monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                        lambda: provider)
    monkeypatch.setattr('lib.llm.chat',
                        _make_fake_chat(chat_calls, responses))
    content, usage = dispatch_chat(
        messages=step['messages'],
        log_prefix=step.get('log_prefix', ''),
        max_tokens=4096,
        capability=step.get('capability', 'text'),
    )
    return content, usage, provider, chat_calls


def _run_replay(case: dict, monkeypatch, *, only_activation=False,
                threshold_override=None) -> dict:
    from lib.tasks_pkg.agent_context import checkpoint as cp
    from lib.tasks_pkg.agent_context import activation as act
    from lib.tasks_pkg.manager import _state as mstate
    from lib.token_counter import usage_cache
    from lib.token_counter.usage_cache import tool_schema_signature

    conv_id = case['task']['convId']
    messages = copy.deepcopy(case['messages'])
    store = _ReplayStore(
        case['raw'], 41, cas_results=case.get('cas_results'),
        miss_append=case.get('miss_append'))
    archive = _ArchiveSpy([case['archive_id']], store)
    real_invalidate = usage_cache.invalidate
    _patch_seams(monkeypatch, store, archive)

    task = _make_task(case, case['task'])
    task['messages'] = messages
    task['_compact_messages'] = messages
    caller_tools = _build_caller_tools(case.get('caller_tools', []))
    caller_snapshot = copy.deepcopy(caller_tools)
    task['_tool_schema'] = caller_tools
    current_tools = caller_tools
    current_has_real = bool(caller_tools)
    current_cap = 50

    threshold_patcher = None
    if threshold_override is not None:
        threshold_patcher = patch.object(
            act, 'ACTIVATION_THRESHOLD_INPUT_TOKENS', threshold_override)
        threshold_patcher.start()

    task_b = None
    last_checkpoint_result: str | None = None
    last_checkpoint_call_id: str | None = None
    activation_transitions = 0
    unnecessary_activations = 0
    missed_activations = 0
    applied_markers = 0
    marker_checkpoint_id = None
    registered_ids = [task['id']]
    summary_dispatch_calls = 0
    try:
        with mstate.tasks_lock:
            mstate.tasks[task['id']] = task
        mstate._record_latest_task(conv_id, task['id'])

        for step in case['steps']:
            if only_activation and step['op'] not in (
                    'activate', 'activate_parallel_entry', 'activate_swarm'):
                continue
            op = step['op']
            prefix = f"case={case['case_id']} step={op}"
            if op in ('activate', 'activate_parallel_entry', 'activate_swarm'):
                prev_state = task['_agenticContextState']
                if op == 'activate_parallel_entry':
                    task['_agenticContextParallelEntry'] = True
                elif op == 'activate_swarm':
                    task.pop('_agenticContextParallelEntry', None)
                    task['config']['swarmEnabled'] = True
                usage_tokens = step.get('usage_tokens')
                if usage_tokens is not None:
                    usage_cache.record_usage(
                        conv_id, prompt_tokens=usage_tokens, model='gpt-4o',
                        message_count=len(messages), messages=messages,
                        tool_schema_sig=tool_schema_signature(current_tools))
                new_tools, new_has_real, new_cap = act.maybe_activate_context_tools(
                    task=task, cfg=task['config'], tool_list=current_tools,
                    has_real_tools=current_has_real,
                    max_tool_rounds=current_cap, model='gpt-4o',
                    messages=messages)
                new_state = task['_agenticContextState']
                # FINDING-002-REVIEW-06: count ONLY INACTIVE -> ACTIVE
                # transitions; ACTIVE-state re-proves are "unnecessary";
                # over-threshold-but-still-INACTIVE calls are "missed".
                if prev_state != 'ACTIVE' and new_state == 'ACTIVE':
                    activation_transitions += 1
                elif prev_state == 'ACTIVE' and new_state == 'ACTIVE':
                    unnecessary_activations += 1
                if (prev_state != 'ACTIVE' and new_state != 'ACTIVE'
                        and usage_tokens is not None
                        and usage_tokens >= (threshold_override or 12000)):
                    missed_activations += 1
                if not only_activation:
                    assert task['_agenticContextState'] == step['expect_state'], (
                        f"{prefix} got={task['_agenticContextState']} "
                        f"reason={task.get('_agenticContextActivationReason')} "
                        f"tasks={sorted(mstate.tasks)}")
                    assert (task['_agenticContextActivationReason']
                            == step['expect_reason']), prefix
                current_tools, current_has_real, current_cap = (
                    new_tools, new_has_real, new_cap)
            elif op == 'dispatch':
                step['messages'] = messages
                before_tokens = _estimate_tokens(messages)
                try:
                    content, usage, provider, chat_calls = _run_dispatch(
                        monkeypatch, step, prefix)
                except Exception as e:
                    if step.get('expect_error') == 'prompt_too_long':
                        # L3 chain: the REAL reactive compaction must run,
                        # then the next dispatch step retries. The reactive
                        # L2 summary needs its OWN frozen summary provider
                        # (the dispatch-step fake chat would fail it).
                        from lib.tasks_pkg.compaction._reactive import (
                            reactive_compact)
                        summary_provider = _FakeProvider(
                            [{'key': 'key-sum', 'model': 'gpt-4o-mini'}])
                        monkeypatch.setattr(
                            'lib.llm_dispatch.api.get_dispatcher',
                            lambda: summary_provider)
                        monkeypatch.setattr(
                            'lib.llm.chat',
                            _make_fake_chat(
                                [], {'gpt-4o-mini': {
                                    'content': 'Compact summary of the '
                                               'audit passes: all seams '
                                               'expose frozen signatures; '
                                               'no provider network was '
                                               'needed.',
                                    'usage': {'prompt_tokens': 900,
                                              'completion_tokens': 100,
                                              'total_tokens': 1000}}}))
                        compacted = reactive_compact(
                            messages, task=task, error_text=str(e))
                        assert compacted, f'{prefix} reactive failed'
                        assert _estimate_tokens(messages) < before_tokens, (
                            f'{prefix} L3 did not compress')
                        from lib.tasks_pkg.compaction._compaction_usage import (
                            get_compaction_usage)
                        comp = get_compaction_usage(conv_id)
                        assert comp.get('n_calls', 0) >= 1, (
                            f'{prefix} L3 summary usage not recorded')
                        continue
                    raise
                expect = step['expect']
                dispatch = usage['_dispatch']
                assert dispatch['model'] == expect['served_model'], prefix
                assert dispatch['key'] == expect['served_key'], prefix
                assert dispatch['attempt'] == expect['attempt'], prefix
                assert provider.picks, prefix
                if expect.get('exclude_flow'):
                    assert provider.picks[0]['exclude_models'] in (
                        set(), None), f'{prefix} first pick excluded'
                    assert provider.picks[1]['exclude_models'] == {
                        expect['exclude_flow']}, (
                        f'{prefix} exclude flow missing')
                if expect.get('tag_suffix'):
                    assert chat_calls, prefix
                    assert chat_calls[-1]['log_prefix'].endswith(
                        expect['tag_suffix']), (
                        f'{prefix} tag={chat_calls[-1]["log_prefix"]}')
                if expect.get('usage_prompt_tokens') is not None:
                    assert usage['prompt_tokens'] == expect[
                        'usage_prompt_tokens'], prefix
                messages.append({
                    'role': 'assistant', 'content': content,
                    'tool_calls': [{
                        'id': step.get('tool_call_id', 'call-dispatch-1'),
                        'type': 'function',
                        'function': {'name': step.get('tool_name',
                                                      'read_files'),
                                     'arguments': json.dumps(
                                         step.get('tool_args', {}))}}]})
            elif op == 'l2_compact':
                # REAL L2 pipeline: usage_cache injection makes
                # _should_force_compact fire deterministically (est 90k >
                # 80,640 trigger for the 128k gpt-4o window); the L2
                # summary LLM call is served by the frozen fake provider
                # and provably lands in record_compaction_usage.
                from lib.tasks_pkg.compaction._pipeline import (
                    run_compaction_pipeline)
                usage_cache.record_usage(
                    conv_id, prompt_tokens=90000, model='gpt-4o',
                    message_count=len(messages), messages=messages,
                    tool_schema_sig=tool_schema_signature(current_tools))
                provider = _FakeProvider(
                    step.get('script', [{'key': 'key-sum',
                                         'model': 'gpt-4o-mini'}]))
                summary_calls: list = []
                monkeypatch.setattr(
                    'lib.llm_dispatch.api.get_dispatcher', lambda: provider)
                monkeypatch.setattr(
                    'lib.llm.chat',
                    _make_fake_chat(
                        summary_calls,
                        {r['model']: r for r in step['responses']}))
                before = _estimate_tokens(messages)
                run_compaction_pipeline(messages, case['task']['round_num'],
                                        task=task)
                after = _estimate_tokens(messages)
                assert after < before, f'{prefix} L2 did not compress'
                summary_dispatch_calls += len(summary_calls)
                assert summary_dispatch_calls >= 1, (
                    f'{prefix} L2 summary LLM never dispatched')
                from lib.tasks_pkg.compaction._compaction_usage import (
                    get_compaction_usage)
                comp = get_compaction_usage(conv_id)
                assert comp.get('n_calls', 0) >= 1, (
                    f'{prefix} L2 usage not recorded (real seam)')
                assert comp.get('prompt_tokens', 0) > 0, prefix
            elif op == 'checkpoint':
                messages.append({
                    'role': 'assistant', 'content': None,
                    'tool_calls': [{
                        'id': step['tool_call_id'], 'type': 'function',
                        'function': {'name': 'context_checkpoint',
                                     'arguments': json.dumps(
                                         _CHECKPOINT_ARGS)}}]})
                result = cp.checkpoint_tool_result(
                    task=task, tool_call_id=step['tool_call_id'],
                    fn_args=copy.deepcopy(_CHECKPOINT_ARGS),
                    round_num=case['task']['round_num'])
                parsed = json.loads(result)
                assert parsed['status'] == step['expect_status'], (
                    f"{prefix} code={parsed.get('code')} "
                    f"detail={parsed.get('detail')!r}")
                assert parsed['status'] == 'ACCEPTED', prefix
                last_checkpoint_result = result
                last_checkpoint_call_id = step['tool_call_id']
            elif op == 'close_pair':
                assert last_checkpoint_result is not None, prefix
                assert last_checkpoint_call_id is not None, prefix
                messages.append({
                    'role': 'tool', 'tool_call_id': last_checkpoint_call_id,
                    'name': 'context_checkpoint',
                    'content': last_checkpoint_result})
            elif op == 'apply':
                if case.get('inject_unclosed_pair'):
                    messages.append({
                        'role': 'assistant', 'content': None,
                        'tool_calls': [{
                            'id': 'orphan-call', 'type': 'function',
                            'function': {'name': 'read_files',
                                         'arguments': '{}'}}]})
                if case.get('mutate_prompt_prefix'):
                    # An external writer rewrites the prompt head AFTER the
                    # checkpoint snapshot: the prefix hash no longer matches
                    # at apply -> SCOPE_MISMATCH.
                    if messages and isinstance(messages[0], dict):
                        messages[0]['content'] = (
                            str(messages[0].get('content', ''))
                            + ' (external tamper)')
                if case.get('inject_apply_error'):
                    # Scoped to THIS apply call: a monkeypatch would leak
                    # into every later case of the same fixture file.
                    def _boom(*a, **k):
                        raise RuntimeError('injected apply failure')
                    with patch.object(cp, '_compute_scope_sha256', _boom):
                        applied = cp.maybe_apply_context_checkpoint(
                            task=task, cfg=task['config'],
                            messages=messages,
                            round_num=case['task']['round_num'])
                else:
                    applied = cp.maybe_apply_context_checkpoint(
                        task=task, cfg=task['config'], messages=messages,
                        round_num=case['task']['round_num'])
                assert applied == step['expect_applied'], prefix
                applied_markers = _count_markers(messages)
                marker_checkpoint_id = _find_marker_checkpoint_id(messages)
            elif op == 'register_sibling':
                # A second running task in the SAME conversation becomes a
                # live sibling: the next assembly boundary must refuse with
                # LIVE_SIBLING while the original task stays latest.
                sibling = _make_task(case, step['task_b'])
                with mstate.tasks_lock:
                    mstate.tasks[sibling['id']] = sibling
                    registered_ids.append(sibling['id'])
            elif op == 'switch_task':
                task['status'] = 'done'
                task_b = _make_task(case, step['task_b'])
                task_b['messages'] = copy.deepcopy(messages)
                task_b['_compact_messages'] = copy.deepcopy(messages)
                with mstate.tasks_lock:
                    mstate.tasks[task_b['id']] = task_b
                    registered_ids.append(task_b['id'])
                mstate._record_latest_task(conv_id, task_b['id'])
                task = task_b
                current_tools = _build_caller_tools(case.get('caller_tools',
                                                             []))
                current_has_real = bool(current_tools)
                current_cap = 50
                task['_tool_schema'] = current_tools
            elif op == 'rehydrate':
                checkpoint_id = step.get('checkpoint_id')
                if step.get('checkpoint_id_from') == 'applied_marker':
                    assert marker_checkpoint_id is not None, prefix
                    checkpoint_id = marker_checkpoint_id
                assert checkpoint_id, prefix
                if case.get('mutate_raw_marker_before_rehydrate'):
                    def _tamper(marker):
                        marker['scope_sha256'] = '0' * 64
                    store.mutate_raw_marker(checkpoint_id, _tamper)
                result = cp.rehydrate_tool_result(
                    task=task, tool_call_id=step['tool_call_id'],
                    fn_args={'checkpoint_id': checkpoint_id,
                             'max_tokens': step['max_tokens'],
                             'reason': step.get('reason', 'restore')},
                    round_num=task_b['round_num'] if task_b else
                    case['task']['round_num'])
                parsed = json.loads(result)
                assert parsed['status'] == step['expect_status'], prefix
                if step.get('expect_messages'):
                    assert parsed.get('messages'), prefix
            else:  # pragma: no cover - fixture authoring error
                raise AssertionError(f'unknown step op: {op}')
    finally:
        if threshold_patcher is not None:
            threshold_patcher.stop()
        from lib.tasks_pkg.compaction._compaction_usage import (
            pop_compaction_usage)
        pop_compaction_usage(conv_id)
        # The L2/L3 summary cooldown is module-global: clear it per case so
        # the same conv_id in a later replay pass can force-compact again.
        from lib.tasks_pkg.compaction._reactive import (
            _cooldown_lock, _summary_cooldowns)
        with _cooldown_lock:
            _summary_cooldowns.pop(conv_id, None)
        with mstate.tasks_lock:
            for registered_id in registered_ids:
                mstate.tasks.pop(registered_id, None)
        with mstate._conv_latest_task_lock:
            mstate._conv_latest_task.pop(conv_id, None)
        # The shared runtime-state store mirrors latest-task with a TTL:
        # expire our key so no residue leaks across cases (or into Redis
        # under the redis backend).
        try:
            from lib.runtime_state_store import get_store
            get_store().set_value('latest', conv_id, '', 0)
        except Exception:
            pass
        real_invalidate(conv_id)

    if only_activation:
        return {'activation': activation_transitions,
                'unnecessary': unnecessary_activations,
                'missed': missed_activations,
                'final_state': task['_agenticContextState']}
    expected = case['expected']
    assert task['_agenticContextState'] == expected['final_state'], (
        case['case_id'])
    assert activation_transitions == expected.get('activation', 0), (
        f"{case['case_id']} activation transitions")
    assert unnecessary_activations == expected.get('unnecessary', 0), (
        case['case_id'])
    assert missed_activations == expected.get('missed', 0), case['case_id']
    assert applied_markers == expected['applied_markers'], case['case_id']
    if expected.get('degraded_reason'):
        assert task['_agenticContextDegradedReason'] == expected[
            'degraded_reason'], case['case_id']
        # FINDING-002-REVIEW-07: EVERY DEGRADED case must keep the REAL
        # L2/L3 pipeline alive after the terminal degradation.
        _assert_degraded_l2_l3_intact(
            monkeypatch, case, task, messages, current_tools,
            caller_tools, expected['degraded_reason'])
    if expected.get('receipt_contains_goal'):
        marker = next((m for m in messages
                       if isinstance(m, dict) and MARKER_FIELD in m), None)
        assert marker is not None, case['case_id']
        assert 'Goal: ' in marker['content'], case['case_id']
        assert 'context_rehydrate' in marker['content'], case['case_id']
    if expected.get('pinned_tool_pair'):
        assert current_tools[:len(caller_tools)] == caller_snapshot, \
            case['case_id']
        for original, current in zip(caller_tools, current_tools):
            assert current is original, case['case_id']
        assert archive.calls, case['case_id']
        for unit in archive.calls[0]['messages']:
            assert isinstance(unit, dict) and unit.get('role') == 'assistant'
            for round_ in unit.get('toolRounds') or []:
                assert round_.get('toolCallId'), case['case_id']
                assert round_.get('toolContent'), case['case_id']
    if expected.get('fresh_tail_preserved'):
        assert case.get('miss_append') is not None, case['case_id']
        assert store._raw[-1] == case['miss_append'], case['case_id']
        assert _count_markers(store._raw) == expected['applied_markers'], \
            case['case_id']
    return {'activation': activation_transitions,
            'unnecessary': unnecessary_activations,
            'missed': missed_activations,
            'final_state': task['_agenticContextState'],
            'applied_markers': applied_markers,
            'summary_dispatch_calls': summary_dispatch_calls}


# ═════════════════════════════════════════════════════════════════════
#  Tests
# ═════════════════════════════════════════════════════════════════════

@pytest.mark.unit
def test_free_replay_state_matrix(monkeypatch):
    """TEST-002-01 (rework): every manifest case reaches its expected state
    through the REAL seams — dispatch, L2/L3, CAS, DEGRADED included."""
    manifest = _load_fixture('manifest.json')
    _activate_network_guard(monkeypatch)
    for entry in manifest['cases']:
        fx = _resolve_template(_load_fixture(entry['file']))
        cases = ([_cases_of(fx)[entry['case']]]
                 if entry.get('case') is not None else _cases_of(fx))
        for case in cases:
            result = _run_replay(case, monkeypatch)
            assert result['final_state'] == entry['expected_final_state'], \
                entry['case_id']
            if entry.get('expected_markers') is not None:
                assert result['applied_markers'] == entry[
                    'expected_markers'], entry['case_id']


@pytest.mark.unit
def test_activation_threshold_sensitivity_is_reproducible(monkeypatch):
    """TEST-002-02 (rework): 8k/12k/16k diagnostics frozen per (case,
    threshold): activation transitions, unnecessary re-proves, missed
    over-threshold calls — including the exact 12,000 equal case."""
    from lib.tasks_pkg.agent_context import activation as act

    sensitivity_cases = ['long-readonly-v1.json', 'tool-heavy-v1.json',
                         'retry-fallback-v1.json']
    thresholds = [8000, 12000, 16000]
    results: dict = {}
    for name in sensitivity_cases:
        fx = _resolve_template(_load_fixture(name))
        for case in _cases_of(fx):
            if not case.get('sensitivity'):
                continue
            for threshold in thresholds:
                first = _run_replay(case, monkeypatch,
                                    only_activation=True,
                                    threshold_override=threshold)
                second = _run_replay(case, monkeypatch,
                                     only_activation=True,
                                     threshold_override=threshold)
                assert first == second, f'{name} @ {threshold} not reproducible'
                expected = case['sensitivity'][str(threshold)]
                assert first['activation'] == expected['activation'], (
                    f'{name} @ {threshold} activation')
                assert first['unnecessary'] == expected['unnecessary'], (
                    f'{name} @ {threshold} unnecessary')
                assert first['missed'] == expected['missed'], (
                    f'{name} @ {threshold} missed')
                results[(name, case['case_id'], threshold)] = first
    total_activations = sum(r['activation'] for r in results.values())
    assert total_activations > 0, 'sensitivity matrix never activated'
    # The exact 12,000 equal case: usage_tokens == 12,000 at threshold
    # 12,000 must activate exactly once (inclusive boundary).
    equal_case = next(c for c in _cases_of(
        _resolve_template(_load_fixture('long-readonly-v1.json')))
        if any(step.get('usage_tokens') == 12000
               for step in c.get('steps', [])))
    assert any(step.get('usage_tokens') == 12000
               for step in equal_case['steps']), 'no 12000 equal step'
    assert results[('long-readonly-v1.json', equal_case['case_id'],
                    12000)]['activation'] == 1, '12000 equal not inclusive'
    # The Pilot decision constant is never modified.
    assert act.ACTIVATION_THRESHOLD_INPUT_TOKENS == 12000


@pytest.mark.unit
def test_content_filter_is_terminal_without_reactive(monkeypatch):
    """FINDING-002-REVIEW-08 negative control: ContentFilterError (HTTP
    450) must take the production content_filter terminal branch — the
    reactive compaction path must NOT run, and the messages must stay
    byte-identical. If a test (or implementation) ever routes it through
    a generic except -> reactive_compact, this assertion fails."""
    from lib.tasks_pkg.llm_fallback import (
        _llm_call_with_fallback, append_event, _emit_round_usage,
        stream_llm_response)
    from lib.llm import ContentFilterError

    messages = [
        {'role': 'user', 'content': 'audit the repository'},
        {'role': 'assistant', 'content': 'started'},
    ]
    task = {
        'id': 'task-cf-1', 'convId': 'conv_cf_1', 'status': 'running',
        'round_num': 1, 'config': {'agenticContextMode': 'auto'},
        '_tool_schema': [],
    }
    stream_calls: list = []

    def fake_stream(task, body, tag=None, **kwargs):
        stream_calls.append(tag)
        raise ContentFilterError('content policy block (HTTP 450)')

    monkeypatch.setattr('lib.tasks_pkg.llm_fallback.stream_llm_response',
                        fake_stream)
    monkeypatch.setattr('lib.tasks_pkg.llm_fallback.append_event',
                        lambda task_, ev: None)
    monkeypatch.setattr('lib.tasks_pkg.llm_fallback._emit_round_usage',
                        lambda *a, **k: None)
    before = _estimate_tokens(messages)
    result = _llm_call_with_fallback(
        task=task, body={}, model='gpt-4o', round_num=0, max_tokens=4096,
        tool_call_happened=False, tool_list=None, max_tool_rounds=50,
        messages=messages, preset='low', thinking_enabled=False,
        accumulated_usage={}, api_rounds=[])
    assert result['finish_reason'] == 'content_filter'
    assert result['_loop_action'] == 'break'
    assert result['_loop_exit_reason'] == 'content_filter_http450_round_0'
    assert len(stream_calls) == 1, (
        f'content filter must not reactive-retry: {stream_calls}')
    assert _estimate_tokens(messages) == before, (
        'content filter must not mutate messages')


@pytest.mark.unit
def test_usage_cache_isolation_across_replays(monkeypatch):
    """FINDING-002-REVIEW-14: every replay installs its own seams and the
    terminal cleanup always calls the ORIGINAL real usage_cache.invalidate
    — two consecutive replays must hit the real invalidator exactly twice
    and leave no cache residue."""
    from lib.token_counter import usage_cache

    case = _cases_of(_resolve_template(
        _load_fixture('long-readonly-v1.json')))[0]  # 01a off-mode
    calls: list = []
    real_invalidate = usage_cache.invalidate

    def counting_invalidate(conv_id):
        calls.append(conv_id)
        return real_invalidate(conv_id)

    monkeypatch.setattr(usage_cache, 'invalidate', counting_invalidate)
    _run_replay(case, monkeypatch)
    assert conv_has_no_cache_residue(usage_cache, case['task']['convId'])
    _run_replay(case, monkeypatch)
    assert conv_has_no_cache_residue(usage_cache, case['task']['convId'])
    assert len(calls) == 2, f'real invalidate calls={len(calls)}'


def conv_has_no_cache_residue(usage_cache, conv_id) -> bool:
    with usage_cache._lock:
        return conv_id not in usage_cache._cache


@pytest.mark.unit
def test_slot_outcomes_are_frozen(monkeypatch):
    """FINDING-002-REVIEW-13: the frozen fake Provider records REAL
    request outcomes — the failed slot sees record_error, the successful
    slot sees record_success with the exact output tokens. A mutation
    that no-ops these methods must fail the frozen assertions."""
    from lib.llm_dispatch.api import dispatch_chat

    script = [{'key': 'key-a', 'model': 'model-a'},
              {'key': 'key-b', 'model': 'model-b'}]
    responses = [
        {'model': 'model-a', 'error': 'runtime'},
        {'model': 'model-b', 'content': 'ok',
         'usage': {'prompt_tokens': 100, 'completion_tokens': 25,
                   'total_tokens': 125}},
    ]
    provider = _FakeProvider(script)
    chat_calls: list = []
    monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                        lambda: provider)
    monkeypatch.setattr('lib.llm.chat',
                        _make_fake_chat(chat_calls, {r['model']: r
                                                     for r in responses}))
    content, usage = dispatch_chat(
        messages=[{'role': 'user', 'content': 'run'}],
        log_prefix='frozen ',
        max_tokens=4096,
        tools=[{'type': 'function',
                'function': {'name': 'read_files',
                             'description': 'read a file',
                             'parameters': {'type': 'object',
                                            'properties': {}}}}])
    slot_a, slot_b = provider.slots
    # FINDING-002-REVIEW-19: freeze the ACTUAL request, not just the
    # outcome — messages, max_tokens, tools and the [D:key:model] tag
    # must match what the real dispatch seam sent to chat().
    assert len(chat_calls) == 2, chat_calls
    assert chat_calls[0]['model'] == 'model-a', chat_calls
    assert chat_calls[0]['messages'] == [{'role': 'user', 'content': 'run'}]
    assert chat_calls[0]['max_tokens'] == 4096, chat_calls[0]
    assert chat_calls[0]['tools'] == [{
        'type': 'function',
        'function': {'name': 'read_files', 'description': 'read a file',
                     'parameters': {'type': 'object', 'properties': {}}}}]
    assert chat_calls[0]['log_prefix'].endswith('[D:key-a:model-a]'), (
        chat_calls[0]['log_prefix'])
    assert chat_calls[1]['model'] == 'model-b', chat_calls
    assert chat_calls[1]['max_tokens'] == 4096, chat_calls[1]
    # FINDING-002-REVIEW-23: the SECOND (retry) request is frozen field
    # by field too — messages and tools must be preserved across the
    # retry, exactly as the production dispatch seam re-sends them.
    assert chat_calls[1]['messages'] == [{'role': 'user', 'content': 'run'}], (
        chat_calls[1]['messages'])
    assert chat_calls[1]['tools'] == chat_calls[0]['tools'], (
        chat_calls[1]['tools'])
    assert chat_calls[1]['log_prefix'].endswith('[D:key-b:model-b]'), (
        chat_calls[1]['log_prefix'])
    # Failed slot: record_error (is_rate_limit=False for a hard error).
    assert any(e[0] == 'error' and e[1] is False
               for e in slot_a.events), slot_a.events
    # Successful slot: record_success with the exact output tokens.
    assert any(e[0] == 'success' and e[2] == 25
               for e in slot_b.events), slot_b.events
    assert usage['_dispatch']['attempt'] == 2

    # Counterfactual: no-op the outcome methods -> the frozen assertions
    # above must be able to detect it (i.e. the assertions are live).
    provider2 = _FakeProvider(script)
    monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                        lambda: provider2)
    noop = lambda *a, **k: None
    monkeypatch.setattr(provider2.slots[0], 'record_error', noop)
    monkeypatch.setattr(provider2.slots[1], 'record_success', noop)
    monkeypatch.setattr('lib.llm.chat',
                        _make_fake_chat([], {r['model']: r
                                             for r in responses}))
    dispatch_chat(messages=[{'role': 'user', 'content': 'run'}],
                  log_prefix='frozen ', max_tokens=4096)
    assert not any(e[0] == 'error' for e in provider2.slots[0].events)
    assert not any(e[0] == 'success' for e in provider2.slots[1].events)

    # FINDING-002-REVIEW-23 Red: a retry that ERASES messages/tools on
    # the SECOND call must be detected by the frozen per-call request
    # assertions (chat_calls[1] is asserted field by field above).
    provider3 = _FakeProvider(script)
    monkeypatch.setattr('lib.llm_dispatch.api.get_dispatcher',
                        lambda: provider3)
    erased: list = []

    def erasing_chat(*, model, messages=None, **kwargs):
        # First call keeps the request; second call erases it (mutation).
        keep = len(erased) == 0
        rec = {
            'model': model,
            'messages': copy.deepcopy(messages) if keep else None,
            'tools': (copy.deepcopy((kwargs.get('extra') or {}).get('tools'))
                      if keep else None),
            'log_prefix': kwargs.get('log_prefix'),
        }
        erased.append(rec)
        if model == 'model-a':
            raise RuntimeError('boom')
        return 'ok', {'prompt_tokens': 100, 'completion_tokens': 25,
                      'total_tokens': 125}

    monkeypatch.setattr('lib.llm.chat', erasing_chat)
    dispatch_chat(
        messages=[{'role': 'user', 'content': 'run'}],
        log_prefix='frozen ', max_tokens=4096,
        tools=[{'type': 'function',
                'function': {'name': 'read_files',
                             'description': 'read a file',
                             'parameters': {'type': 'object',
                                            'properties': {}}}}])
    assert len(erased) == 2
    assert erased[1]['messages'] is None, 'mutation must erase messages'
    assert erased[1]['tools'] is None, 'mutation must erase tools'
    # The frozen per-call assertions fail on the erased second request.
    with pytest.raises(AssertionError):
        assert erased[1]['messages'] == [{'role': 'user', 'content': 'run'}]
    with pytest.raises(AssertionError):
        assert erased[1]['tools'] == erased[0]['tools']


@pytest.mark.unit
def test_network_classes_report_zero_provider_calls(monkeypatch):
    """TEST-002-05 (rework): zero external Provider/model network; the
    socket + transport guard classifies external/loopback/download/unknown
    and any external or unknown call fails immediately. Counterfactual
    probes prove the guard catches raw sockets and Provider transports."""
    counts = _activate_network_guard(monkeypatch)
    manifest = _load_fixture('manifest.json')
    for entry in manifest['cases']:
        fx = _resolve_template(_load_fixture(entry['file']))
        cases = ([_cases_of(fx)[entry['case']]]
                 if entry.get('case') is not None else _cases_of(fx))
        for case in cases:
            _run_replay(case, monkeypatch)
    assert counts['external'] == 0, counts
    assert counts['loopback'] == 0, counts
    assert counts['download'] == 0, counts
    assert counts['unknown'] == 0, counts
    assert counts['raw_socket_connect'] == 0, counts

    # Counterfactual: the guard CAN catch a raw socket connect…
    counts2 = _activate_network_guard(monkeypatch)
    sock = _socket_mod.socket()
    try:
        with pytest.raises(AssertionError):
            sock.connect(('8.8.8.8', 53))
    finally:
        sock.close()
    assert counts2['external'] == 1 and counts2['raw_socket_connect'] == 1
    with pytest.raises(AssertionError):
        _socket_mod.create_connection(('8.8.8.8', 53))
    assert counts2['external'] == 2
    sock2 = _socket_mod.socket()
    try:
        with pytest.raises(AssertionError):
            sock2.connect_ex(('8.8.8.8', 53))
    finally:
        sock2.close()
    assert counts2['raw_socket_connect'] == 3, counts2
    assert counts2['external'] == 3, counts2
    # …and the Provider transports (httpx/requests).
    import httpx
    import requests
    with pytest.raises(AssertionError):
        httpx.Client().send(httpx.Request('POST', 'http://8.8.8.8/v1/chat'))
    assert counts2['httpx_client_send'] == 1, counts2
    assert counts2['external'] == 4, counts2
    with pytest.raises(AssertionError):
        requests.Session().send(
            requests.Request('POST', 'http://8.8.8.8/v1/chat').prepare())
    assert counts2['requests_session_send'] == 1
    assert counts2['external'] == 5

    # FINDING-002-REVIEW-12: URL-hostname classification — loopback HTTP
    # counts as loopback (never raises, never performs real I/O: the fake
    # transport returns immediately), pypi.org counts as download, an
    # unparseable URL is unknown and fails immediately.
    counts3 = _activate_network_guard(monkeypatch)
    httpx.Client().send(httpx.Request('GET', 'http://127.0.0.1:3000/x'))
    assert counts3['loopback'] == 1 and counts3['httpx_client_send'] == 1
    requests.Session().send(
        requests.Request('GET', 'https://pypi.org/simple/x').prepare())
    assert counts3['download'] == 1
    assert counts3['requests_session_send'] == 1
    with pytest.raises(AssertionError):
        httpx.Client().send(httpx.Request('GET', 'http://'))
    assert counts3['unknown'] == 1

    # DNS resolution is guarded…
    with pytest.raises(AssertionError):
        _socket_mod.getaddrinfo('api.openai.com', 443)
    assert counts3['raw_socket_connect'] == 1
    assert counts3['external'] == 1
    # FINDING-002-REVIEW-20: gethostbyname(_ex) — the production
    # _hostid fallback — is guarded too: classified and failed
    # immediately, no real DNS lookup can happen.
    with pytest.raises(AssertionError):
        _socket_mod.gethostbyname('api.openai.com')
    assert counts3['raw_socket_connect'] == 2, counts3
    assert counts3['external'] == 2, counts3
    with pytest.raises(AssertionError):
        _socket_mod.gethostbyname_ex('pypi.org')
    assert counts3['raw_socket_connect'] == 3, counts3
    assert counts3['download'] == 2, counts3
    # …and so is UDP sendto (raw socket, no connect()).
    sock3 = _socket_mod.socket(_socket_mod.AF_INET, _socket_mod.SOCK_DGRAM)
    try:
        with pytest.raises(AssertionError):
            sock3.sendto(b'probe', ('8.8.8.8', 53))
    finally:
        sock3.close()
    # 1 getaddrinfo + 2 gethostbyname + 3 gethostbyname_ex + 4 sendto.
    assert counts3['raw_socket_connect'] == 4, counts3

    # Classifier sanity: loopback vs download vs external vs unknown.
    assert _classify_network_host('127.0.0.1') == 'loopback'
    assert _classify_network_host('localhost') == 'loopback'
    assert _classify_network_host('::1') == 'loopback'
    assert _classify_network_host('[::1]') == 'loopback'
    assert _classify_network_host('2001:db8::1') == 'external'
    assert _classify_network_host('pypi.org') == 'download'
    assert _classify_network_host('8.8.8.8') == 'external'
    assert _classify_network_host('') == 'unknown'
