# TASK-002 Free Validation Report

## Fifth Independent Review (2026-08-03) — SUPERSEDED by the Sixth-Round Repair Record below

**Verdict: BLOCK. Do not close TASK-002 or enter TASK-003.** The fourth-round
repair receipts and external review passes do not survive the independent
behavioral counterexamples below.

Candidate inputs independently hashed for this review:

- `test_langfuse_integration.py`: `f4162df06ff52b7bd83f12a3e8eb5c55005c11755dbcd42c089b864d3f2e8a87`
- `langfuse-self-hosted-v1.json`: `9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516`
- external `docker-compose.override.yml`: `238a945d1af39b61d585e97d452c45eaae66f93c8035f8a3a44c189e28c21398`
- external `.env`: `8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81`

Fresh independent evidence:

- Branch/HEAD remain `codex/task-002-dev` /
  `e757098d9992a56be4f409b72013f88335501a66`. Git reports 9 folded untracked
  status entries that expand to 17 individual untracked files; no tracked
  production change is present.
- Docker 29.1.5 is available. The Compose stack remains down (zero Compose
  containers) and the five `compose_langfuse_*` named volumes remain present.
  The current `compose_backend`/`compose_frontend` networks are absent; one
  empty legacy `compose_default` network (`internal=true`, zero attachments)
  remains and was not deleted. No service was started or restarted by this
  review.
- The official base Compose still hashes to
  `61da018f80685696f6ce7712ea46e57775b37b001a761a305a3f8e75597f716e`
  (8481 bytes). Merged static inspection confirms the approved observer
  capability/mount/netns/static-network shape. Local OCI labels independently
  confirm web and worker runtime version **4.1.0**, not 4.2.0.
- The delivered host-only target reproduces `7 passed, 5 deselected`; the
  usage/free-replay regression reproduces `16 passed`; default integration
  mode is `10 passed, 2 skipped`; collection contains exactly 12 test
  functions. These Greens do not prove mutation detection.

Blocking findings:

1. **CLOSURE-06 mutation tests have a proven false-Green seam.**
   `_drive_trace_row_set` stubs `_clickhouse_query` and returns caller-supplied
   rows without examining the SQL. An independent in-memory mutation inserted
   the actual `name IN (...)` regression into `_trace_row_set`; all five
   CLOSURE-06 tests still passed (`surviving_tests=5/5`). A second mutation
   inserted `LIMIT 1` into the taskId lookup; the same five tests again passed
   (`surviving_tests=5/5`). The current tests simulate already-filtered rows,
   but cannot detect either production SQL regression they claim to kill.
2. **CLOSURE-07 still accepts the forbidden fallback and is not a structural
   same-record binding.** `_parse_s3_identity_mod` explicitly accepts
   string-form `traceId` and bare `taskId` fallbacks. A pure string payload
   produced the exact expected `(project_id, trace_id, task_id)` triple
   (`STRING_FALLBACK_FALSE_GREEN=True`). A payload with the matching Buffer
   trace ID in one record and the matching task ID only in a different record
   also produced the exact triple (`CROSS_RECORD_FALSE_BIND=True`). Independent
   regex searches across the whole `xl.meta` blob therefore do not prove that
   one structured event binds all three identities.
3. **CLOSURE-02 remains incomplete against the frozen checklist.** The live
   sampler and tuple injection now share `classifyTuple`, and the injected
   wrong-port/UDP/public-443/IPv6 cases exist. However, there is still no
   persistent test that creates deliberately short TCP and UDP flows and
   proves the periodic observer retains/classifies them through conntrack.
   `sawConntrack` plus an arbitrary allowed backend flow is only a positive
   control; injected tuples do not test capture retention.

Required repair before re-entry:

1. Make CLOSURE-06 exercise the SQL text/behavior under test so the unchanged
   regression assertions actually fail with `name IN` and `LIMIT 1`, then
   restore and rerun Green with a source/hash residue check.
2. Remove trace/task string fallbacks. Decode the real object structure and
   require project, Buffer trace ID, and task ID from the same event/record;
   persist both string-fallback and cross-record Frankenstein negatives.
3. Add a deterministic live short-TCP and short-UDP retention test through the
   real observer seam. Then run a fresh startup -> emit -> read-back -> restart
   -> ready -> S3 -> finish lifecycle, the approved matrix, privacy/whitespace/
   SHA reconciliation, and the final no-`-v` teardown.

## Current Closure Gate - Thirteenth-Round Repair Record (2026-08-03)

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Twelfth Independent Review verdict: **BLOCK** — `CLOSURE-02` P1:
**in-flight sample false Green**. A sample that READ the conntrack BEFORE
the barrier can FINISH after it and write `sampleSeq = barrier + 1` while
still holding PRE-barrier content. The 12th-round reader accepted any
`sampleSeq > barrier`, so that stale report passed deterministically —
`sampleSeq > barrier` alone does NOT prove the sample STARTED after the
barrier.

### CLOSURE-02 thirteenth-round repair (barrier + 2)

- **Shared reader** `_wait_for_sample_seq_gt` now requires
  `sampleSeq >= barrier + min_advance` with `min_advance` defaulting to **2**
  and validated as a strict positive int (bool / 0 / negative / str / float
  rejected fail-closed BEFORE any polling). Rationale (kept in the
  docstring): at most ONE sample can be in flight when the barrier is read,
  and Node period callbacks are serial — so the SECOND completed sample
  necessarily STARTED after the barrier. `report_after_new_sample()` hard-
  codes `min_advance=2` (callers cannot forget); the docstring no longer
  claims one increment proves a post-barrier start.
- **Stub gate** (tests only, OFF by default, zero production surface):
  `STUB_GATE=1` holds the FIRST post-ready conntrack read AFTER it captured
  its content (marker `gate-saw-conntrack`, released via `gate-release`) —
  the sample completes with PRE-barrier content but a POST-barrier seq.
  `STUB_GATE=2` additionally blocks ALL later post-ready reads forever after
  release, stalling the seq exactly at barrier+1.
- Real Red first (REAL on-disk observer.js verbatim, full net/dgram stub,
  gate enabled, SHARED waiter used directly — no predicate masking):
  `2 failed` — `test_egress_report_inflight_sample_cannot_false_green`
  failed with `released sample wrote seq 1 with stale content: unknown={}`
  (the barrier+1 stale report was accepted), and
  `test_egress_report_stalled_sample_times_out` failed with `DID NOT RAISE
  TimeoutError` (the one-step waiter returned the barrier+1 report).
- Green after the fix: the SAME two nodes `2 passed`; the in-flight
  counterexample now returns at least barrier+2 and detects
  `tcp|1.1.1.1|443`; the stalled counterexample TimeoutErrors. All four
  timing counterexamples (12th-round injected / observer-stop + 13th-round
  in-flight / stalled) pass 5 consecutive runs. Review should-fix closed:
  the stalled barrier read was made race-free (both gate modes hold the
  first sample until release, so the barrier is read while the held sample
  is provably incomplete); re-reviewed pass.
- `min_advance` validation counterexamples: 6 parametrized bad values
  (True/False/0/-1/'2'/2.0) all rejected.

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit (final candidate, barrier+2 before-restart +
  full-window): **1 passed** (159.53s, full lifecycle).
- Whole `test_langfuse_integration.py` (explicit lane, final candidate):
  **61 passed** (178.18s) — 53 previous + 8 new nodes (2 counterexamples +
  6 min_advance parametrized).
- `tests/agentic_context` full suite (explicit lane, WITHOUT `-p
  no:logging`): **191 passed, 1 skipped** (184.00s).
- closure06: **5 passed**; cache: **2 passed**; off-baseline serial (alone,
  no other pytest): **78 passed, 1 skipped** (3.69s); default-mode whole
  file: **59 passed, 2 skipped**; new counterexamples alone: **2 passed**
  x3; all four timing counterexamples: **4 passed** x5 consecutive runs;
  retention + CLOSURE-06/07 + classifier focused: **33 passed, 1 skipped**.
- `py_compile` 3 test files: OK; 13 JSON fixtures: all valid; 17-file
  whitespace check: 0 errors; `docker compose config -q`: OK.
- Code review: **pass** (barrier+2 reasoning holds — serial Node callbacks;
  gate cannot reach production — STUB_GATE only in the test preload stub;
  fail-closed complete incl. min_advance strict-int check before polling;
  stalled-barrier race eliminated via marker/release gating; re-reviewed
  pass). Security review: **pass** (gate zero production hits, self-limiting
  sync waits 15s/120s with test kill guarantees, no fail-open, zero real
  sockets, no credential exposure).
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  live observer report `sampleSeq` advancing, `unknown={}`; `docker compose
  down` (no `-v`, user double-confirmed via ask) -> **0 containers, 5
  `compose_langfuse_*` volumes kept**. No `volume rm` / `prune`.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round
(`--pull never --no-build`). Host test lane real sockets: **0** (stubbed).
Unclassified: **0**. Cost: **0**.

### Credential / privacy scans

Same exact regex set and .env 21-key zero-leak proof as the twelfth round;
the only credential-pattern hits remain the KNOWN test canary
`sk-CANARY_OTEL_RESOURCE_CP002C` (test line 234) and its description in this
report; no unexpected hits. .env sensitive values are never printed.

### Runtime version note (unchanged environment fact)

Compose template source is **v4.2.0**; runtime langfuse-web / langfuse-worker
images actually run **v4.1.0** (FINDING-002-CLOSURE-05 version refreeze).
`sampledAt` is a COMPLETION-time audit field only — it cannot prove when a
sample STARTED and must never be used as a barrier substitute.

### Final five-file SHA (reconciliation target)

```
f5def694568052012ec20b8f981bf6158c3c146b94c8b0ae79a26da5616a493a  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
425771631316f3df542aa43680afeed76367ec337f10ac2f5786ef36906d380a  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-13th-round, i.e. end of round twelve)
75570ec4eacd68d1a21353524ec6fe791684dc1e383ff5e0f69934ff91213910  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Twelfth-round hashes (test `34cfdfdf...`,
override `75570ec4...`) are SUPERSEDED by the values above; fixture/env
unchanged. observer.js (embedded in the override) was NOT modified this round.

## Twelfth-Round Repair Record (2026-08-03) — SUPERSEDED by the Thirteenth-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Eleventh Independent Review verdict: **BLOCK** — `CLOSURE-02` P1: the
PERIODIC report has a deterministic TAIL BLIND SPOT. `writeReport()` carried
no sample sequence/time, the observer samples only once per second, the test
reader returned the last snapshot directly, and the before-restart /
full-window assertions never proved that one more complete sample() happened
AFTER the last business operation. Reproduced by Codex on the real on-disk
observer: an unknown flow injected right after ready is invisible to the
immediate snapshot (`immediateUnknown={}`, `immediateValidatorAccepted=true`)
and only appears 1.25s later — so ~1s of unknown egress before the final read
could deterministically false-green.

### CLOSURE-02 twelfth-round repair (sampleSeq barrier + tail-blind-spot closure)

- **observer.js**: a strict-integer `sampleSeq` is incremented after EVERY
  completed `sample()` (and only there), `sampledAt = Date.now()` is written
  alongside, `writeReport()` includes both fields, and the periodic interval
  is `SAMPLE_INTERVAL_MS` (env-overridable, production default 1000ms).
  Fail-closed bootstrap paths write the report with `sampleSeq` still 0
  (never completed a sample — readers fail closed on it).
- **test reader**: `_read_sample_seq()` requires a strict int (missing /
  None / str / float / bool fail closed); `_wait_for_sample_seq_gt()` polls
  READ-ONLY until `sampleSeq > barrier` (an optional `predicate` further
  gates acceptance so a sample that started before an injection cannot land
  first with stale content); timeout / non-advancing seq raise
  `TimeoutError`. `_EgressObserver.report_after_new_sample()` applies the
  barrier at both the before-restart (line 2284) and full-window (line 2480)
  boundaries — the barrier is read AFTER the last business operation, so the
  awaited fresh sample is provably later than it.
- Real Red first (REAL on-disk observer.js verbatim under the full stub):
  `2 failed` — the tail-window injection counterexample failed with
  `sampleSeq missing or not a strict int: None` (no sequence → the
  barrier-aware reader cannot prove a fresh sample, fail closed) and the
  observer-stop counterexample failed because the stale report was accepted
  without error (no `TimeoutError`).
- Green after the fix: the SAME node selection `2 passed`; stable across 5
  consecutive runs. The pre-injection snapshot assertion proves the blind
  spot exists (injection lands strictly between two 250ms samples); the
  post-barrier report MUST contain the injected `tcp|1.1.1.1|443` unknown.
- Review should-fix closed: `_wait_for_sample_seq_gt` gained the `predicate`
  gate (kills the 1-2% race where the first fresh-seq report still holds
  pre-injection content) and the injected-samples test asserts `sampledAt`
  is a strict int timestamp; re-reviewed pass (ship as-is).

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit (final candidate, barrier-aware before-restart +
  full-window): **1 passed** (159.05s, full lifecycle).
- Whole `test_langfuse_integration.py` (explicit lane, final candidate):
  **53 passed** (172.58s) — 51 previous + 2 new counterexamples.
- `tests/agentic_context` full suite (explicit lane, WITHOUT `-p
  no:logging`): **183 passed, 1 skipped** (179.21s).
- closure06 + cache: **5 passed**; usage + free_replay + off-baseline
  serial: **94 passed, 1 skipped** (16 + 78); default-mode whole file:
  **51 passed, 2 skipped**; new counterexamples alone: **2 passed** x5
  consecutive runs; CLOSURE-06/07/classifier focused: **26 passed, 1
  skipped** (Codex's 23 baseline + new); retention: **7 passed**.
- `py_compile` 3 test files: OK; 13 JSON fixtures: all valid; 17-file
  whitespace check: 0 errors; `docker compose config -q`: OK.
- Code review: **pass** (barrier semantics correct — fresh sample provably
  later than the last business op; fail-closed complete incl. bool⊂int
  trap; kill race closed by re-anchoring the barrier after the kill;
  should-fix predicate + sampledAt closed, re-reviewed pass). Security
  review: **pass** (no false-green surface — seq written only by the PID1
  observer into its own tmpfs; no env-injection widening; no fail-open;
  tests created zero real sockets).
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  live observer report: `sampleSeq=171` (advancing), `sampledAt` int
  timestamp, `unknown={}`, READY `tcpClosed/udpClosed: true`. `docker
  compose down` (no `-v`, user double-confirmed via ask) -> **0 containers,
  5 `compose_langfuse_*` volumes kept**. No `volume rm` / `prune`.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round
(`--pull never --no-build`). Host test lane real sockets: **0** (stubbed).
Unclassified: **0**. Cost: **0**.

### Credential / privacy scans

Same exact regex set and .env 21-key zero-leak proof as the eleventh round;
the only credential-pattern hits remain the KNOWN test canary
`sk-CANARY_OTEL_RESOURCE_CP002C` (test line 234) and its description in this
report; no unexpected hits.

### Final five-file SHA (reconciliation target)

```
34cfdfdfa08546a9ed0dd1a7292df8c20d55516eb3f0040a5e3adde01d70dfd0  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
fb5135cb9493b61323733b9bb33f36f90d6957b31de740775e6b8df566318e62  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-12th-round, i.e. end of round eleven)
75570ec4eacd68d1a21353524ec6fe791684dc1e383ff5e0f69934ff91213910  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Eleventh-round hashes (test `958b6cbc...`,
override `6ac53c22...`) are SUPERSEDED by the values above; fixture/env
unchanged (no production code touched).

## Eleventh-Round Repair Record (2026-08-03) — SUPERSEDED by the Twelfth-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Tenth Independent Review verdict: **BLOCK** — `CLOSURE-02` two P1s:

1. **Deadline bypasses the double-close gate**: `probeShortFlows()` resolved
   on the 15s deadline and bootstrap then unconditionally re-parsed
   conntrack — with live probe tuples in conntrack, `observer.ready` was
   produced even though neither probe socket had closed (deterministic false
   Green, reproduced on the real on-disk observer with never-closing fake
   sockets: `fakeCloseEventsEmitted=0`, `readyExists=true`).
2. **Host-only retention tests leaked REAL socket attempts**: the preload
   stub replaced `/proc` + DNS only — the extracted observer still used the
   real `net`/`dgram`, attempting a real non-loopback connect to
   `172.30.250.11:6379` / UDP send to `127.0.0.11:53`; the "unknown network
   0" evidence did not hold.

### CLOSURE-02 eleventh-round repair (explicit probe success + zero real sockets)

- `probeShortFlows()` now returns an EXPLICIT success/failure result: the
  deadline resolves `false` (NEVER success), retention parsing happens ONLY
  after BOTH probe sockets emitted close, and `resolve(true)` requires BOTH
  close events AND both flows retained in real conntrack original tuples.
- Bootstrap: only an explicit `probeOk === true` may proceed to the normal
  parse/sweep + ready path; any failure writes a fail-closed report (flags
  false) and `process.exit(1)` — no later parse can ever mark retention.
- `READY` now records `tcpClosed: true, udpClosed: true`; the lifecycle test
  strictly asserts both are `true`.
- `PROBE_TIMEOUT_MS` (env-overridable, production default 15000ms) lets the
  host-only tests use a short 800ms deadline.
- The preload stub now ALSO replaces `net.connect`/`createConnection`,
  `dgram.createSocket` (fake EventEmitters that NEVER call the original
  implementations — zero real sockets), plus `http`/`https` request/get and
  `net.createServer` stubs that record `escape:<api>` (review MEDIUM: the
  escape assertion is now meaningful). All probe calls and close events are
  recorded to `stub-events.json`; the tests assert no real socket escape.
- Real Red first (REAL on-disk observer.js verbatim under the upgraded
  stub): `3 failed, 4 passed` — `stuck-open-both` / `tcp-only-close` /
  `udp-only-close` all failed with `shortTcpSeen=True but expected False`
  (deadline bypass produced ready + flags); the 10th-round proc-only /
  half-source regressions and the positive control stayed green.
- Green after the fix: the SAME node selection `7 passed` (8.85s with the
  800ms test deadline); stable across repeated runs.

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit: **1 passed** (156.63s, full lifecycle; READY
  `tcpClosed/udpClosed` asserted true).
- Whole `test_langfuse_integration.py` (explicit lane): **51 passed**
  (165.79s) — 48 previous + 3 new stuck-open/one-sided-close negatives.
- `tests/agentic_context` full suite (explicit lane, WITHOUT `-p
  no:logging`, final candidate incl. the review MEDIUM stub fix):
  **181 passed, 1 skipped** (170.60s).
- usage + free_replay + cache: **30 passed**; off-baseline serial: **78
  passed, 1 skipped**; default-mode whole file: **49 passed, 2 skipped**
  (46 previous + 3 new).
- `py_compile` 3 test files: OK; 13 JSON fixtures: all valid; 17-file
  whitespace check: 0 errors; `docker compose config -q`: OK.
- Code review: **pass** (deadline has no bypass — the only resolve paths are
  deadline->false and double-close+double-flag->true; zero real-socket
  escape; ready gating complete; lifecycle READY assertions; review MEDIUM
  escape-assertion made meaningful via http/https/createServer stubs,
  re-reviewed closed). Security review: **pass** (deadline never succeeds,
  bootstrap ordering fail-closed, stub injection surface: path whitelist +
  fake EventEmitters with no fds, no unknown-classification weakening, no
  permission/map/PID changes).
- Network audit (11th-round): host-only test processes created ZERO real
  sockets (net/dgram/http/https/createServer stubbed; recorded events
  asserted); Docker lane: Provider 0, image/download 0, unknown 0
  (`unknown={}` throughout), loopback counted separately. Cost: 0.
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  observer report `unknown={}`, READY `{"mapHash":"16d8dd68c2939732", ...,
  "shortTcpSeen":true,"shortUdpSeen":true,"tcpClosed":true,"udpClosed":true}`;
  `docker compose down` (no `-v`, user double-confirmed via ask) -> **0
  containers, 5 `compose_langfuse_*` volumes kept**. No `volume rm` /
  `prune`.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round
(`--pull never --no-build`). Host test lane real sockets: **0** (stubbed).
Unclassified: **0**. Cost: **0**.

### Credential / privacy scans

Same exact regex set and .env 21-key zero-leak proof as the tenth round; the
only credential-pattern hits remain the KNOWN test canary
`sk-CANARY_OTEL_RESOURCE_CP002C` (test line 234) and its description in this
report; no unexpected hits.

### Final five-file SHA (reconciliation target)

```
958b6cbc8d64cfdceb8c0d6b9f0dd8a527ee5d0377abcef5b4691ecfc98c1058  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
7d8fe666a4f28c0ea75819d58c375dfc113bb183281cfd11eefc7a98476e6632  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-11th-round, i.e. end of round ten)
6ac53c22b278ab11248e8c1c314e59792e2396e4d462e72d90bc61986be7c5ba  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Tenth-round hashes (test `4b7c3b6d...`,
override `977c25c3...`) are SUPERSEDED by the values above; fixture/env
unchanged (no production code touched).

## Tenth-Round Repair Record (2026-08-03) — SUPERSEDED by the Eleventh-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Ninth Independent Review verdict: **BLOCK** — `CLOSURE-02` P1:
`shortTcpSeen` / `shortUdpSeen` were set inside the generic `classify()`, which
is called by BOTH `parseConntrack()` and `sweepProcNet()`. Exact probe tuples
visible ONLY as live `/proc/net/tcp|udp` sockets could therefore set both
retention flags even when neither probe appears in conntrack — the resulting
report passed the shared validator (deterministic false Green).

### CLOSURE-02 tenth-round repair (retention only from conntrack original tuples)

- `classify()` is now PURE classification (dedup + bucket + bump); the
  retention-flag assignments were removed from it. `sweepProcNet()` therefore
  can NEVER mark retention (a live /proc/net socket cannot fake conntrack
  retention anymore).
- `parseConntrack()` is now the ONLY path that marks retention, and only from
  a REAL conntrack original tuple matching the EXACT probe flow — proto, SELF
  source IP (`endpointMap.self.includes(src)`), fixed source port (41321 /
  41322), destination IP and destination port.
- `probeShortFlows()` now begins retention polling ONLY AFTER BOTH probe
  sockets have fully closed (`tcpClosed` / `udpClosed` flags), and the polling
  reads CONNTRACK ONLY (never `sweepProcNet`); a 15s deadline still resolves
  so the bootstrap fail-closed check (`process.exit(1)` when a probe is
  missing) keeps working.
- Review should-fix: REPORT/READY paths are overridable via
  `EGRESS_REPORT_DIR` (default `/tmp` — byte-identical production behavior),
  so parallel test runs never race on a shared /tmp path.
- Real Red first (REAL on-disk observer.js extracted VERBATIM from the
  override heredoc and executed under a /proc/net + DNS read stub — no copied
  classify/parse logic): `3 failed, 1 passed` —
  `test_egress_report_retention_flags_require_conntrack` proc-only-both /
  tcp-proc-udp-conntrack / tcp-conntrack-udp-proc all failed with
  `shortTcpSeen/shortUdpSeen=True but conntrack has probe=False (proc-socket
  false Green)`; the conntrack-positive control passed.
- Green after the fix: the SAME node selection `4 passed` (46s — the three
  negative scenarios wait out the 15s probe deadline then exit 1); stable
  across repeated runs (5 consecutive 4-passed runs).

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit (final candidate, observer recreated with the final
  override): **1 passed** (157.06s, full lifecycle).
- Whole `test_langfuse_integration.py` (explicit lane, final candidate):
  **48 passed** (204.32s) — 44 previous + 4 new retention tests.
- `tests/agentic_context` full suite (explicit lane, WITHOUT `-p
  no:logging`): **178 passed, 1 skipped** (209.83s).
- usage + free_replay + cache: **30 passed**; off-baseline serial: **78
  passed, 1 skipped**; default-mode whole file: **46 passed, 2 skipped**
  (twice, stable); CLOSURE-02/06/07 focused selection: **43 passed**.
- `py_compile` 3 test files: OK; 13 JSON fixtures: all valid; 17-file
  whitespace check: 0 errors; `docker compose config -q`: OK.
- Code review: **pass** (classify pure, conntrack-exclusive five-tuple
  retention, double-close gate, fail-closed exit 1, stub does not copy
  logic; should-fix EGRESS_REPORT_DIR re-reviewed closed). Security review:
  **pass** (no injection surface in the preload stub — path whitelist +
  utf8, dns pin fail-closed; /proc/net data only classified; no unknown
  weakening, no permission/map/PID changes).
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  observer report: `shortTcpSeen=true`, `shortUdpSeen=true`, `unknown={}`,
  `mapHash=16d8dd68c2939732`, probe flows observed through CONNTRACK
  (`backend|172.30.250.11|6379`, `docker-dns|127.0.0.11|53`); `docker
  compose down` (no `-v`, user double-confirmed via ask) -> **0 containers, 5
  `compose_langfuse_*` volumes kept**. No `volume rm` / `prune`.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round
(`--pull never --no-build`). Unclassified: **0**. Cost: **0**.

### Credential / privacy scans

Same exact regex set and .env 21-key zero-leak proof as the ninth round; the
only credential-pattern hit remains the KNOWN test canary
`sk-CANARY_OTEL_RESOURCE_CP002C` (test_langfuse_integration.py:234); no
unexpected hits. .env actual sensitive values: zero occurrences in the 17
delivery files (key names + hit counts only, values never printed).

### Final five-file SHA (reconciliation target)

```
4b7c3b6d13398dddd58ecb66b3dc9c2e5809dec2dfdf37634c3624e4d5c89cd7  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
2861d5568514dbdd2feed76de2a3e1d2974b23679c601313bf880d902b48e3a2  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-10th-round, i.e. end of round nine)
977c25c3672b280593e6286d2e4923f4787ec7e9a300f7235d7c511d854c23f9  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Ninth-round hashes (test `939fe604...`,
override `73688364...`) are SUPERSEDED by the values above; fixture/env
unchanged (no production code touched).

## Ninth-Round Repair Record (2026-08-03) — SUPERSEDED by the Tenth-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Eighth Independent Review verdict: **BLOCK** — `CLOSURE-02`: the egress
report validator had a deterministic false Green via
`unknown = seg.get('unknown') or {}`, which normalizes missing / `None` /
`[]` / `0` / `''` to an empty dict; truthy NON-BOOLEAN status flags
(`sawConntrack=1`, `sawAllowedBackend="true"`) were also accepted.

### CLOSURE-02 ninth-round repair (strict egress-report schema)

- The nested lifecycle validator was mechanically extracted (behavior
  unchanged) to a module-level shared seam `_assert_egress_report`; both
  lifecycle assertions (`before-restart` and `full-window`) now call the
  SAME seam the persistent counterexamples exercise.
- The shared validator now enforces the EXACT schema:
  - report must be a `dict`;
  - `sawConntrack is True`, `sawAllowedBackend is True`, `shortTcpSeen is
    True`, `shortUdpSeen is True` (strict booleans — truthy non-bool fails);
  - `'unknown' in report` (key MUST exist);
  - `unknown` must be a `dict`;
  - only `unknown == {}` passes.
  No `get(...) or {}` normalization remains.
- Real Red first (shared seam, pre-fix code): `8 failed` —
  `test_egress_report_rejects_malformed_schema` 7 parametrized variants
  (missing-unknown, unknown-None, unknown-empty-list, unknown-zero,
  unknown-empty-string, sawConntrack-truthy-int, sawAllowedBackend-truthy-
  string) plus `test_egress_report_rejects_non_dict_report` (None/[]/str).
  All failed with DID NOT RAISE on the target defect; the 5 control tests
  (strict positive control + 4 non-empty-unknown negatives: public-443 /
  198.18.* / wrong backend port / IPv6) passed already.
- Green after the fix: the SAME node selection `13 passed` (8 negatives +
  positive control + 4 non-empty-unknown negatives); full unit
  `42 passed, 2 skipped`.

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit: **1 passed** (156.38s, full lifecycle; the strict
  validator passed against the REAL observer report).
- Whole `test_langfuse_integration.py` (explicit lane): **44 passed**
  (155.80s) — 31 previous + 13 new egress-report tests, actual pytest count.
- `tests/agentic_context` full suite (explicit lane, WITHOUT `-p
  no:logging`): **174 passed, 1 skipped** (162.37s).
- usage + free_replay + cache: **30 passed** (16 + 14).
- off-baseline serial (no concurrent pytest): **78 passed, 1 skipped**.
- CLOSURE-06 mutation A/B: **2 passed**; CLOSURE-07 selection: **21 passed**;
  default-mode whole file: **42 passed, 2 skipped**.
- `py_compile` 3 test files: OK; 13 JSON fixtures: all valid; 17-file
  whitespace check: 0 errors.
- Code review: **pass** (extraction had no behavior drift; strict schema
  matches the requirement verbatim; 3 non-blocking nits). Security review:
  **pass** (no bypass: truthy non-bool rejected by `is True`, iterator/
  None/[]/0/'' rejected by isinstance, non-dict report rejected;
  `report()` returning `{}` on read failure also fails closed; only the
  test file changed — observer.js remains the 6th-round version).
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  observer short-flow probes true (`shortTcpSeen=true`, `shortUdpSeen=
  true`, `unknown={}`, `mapHash=16d8dd68c2939732`); `docker compose down`
  (no `-v`, user double-confirmed via ask) -> **0 containers, 5
  `compose_langfuse_*` volumes kept**. No `volume rm` / `prune`.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round
(`--pull never --no-build`). Unclassified: **0**. Cost: **0**.

### Credential-signature scan (exact, this round)

- Regexes: `sk-[A-Za-z0-9]{10,}`; `AKIA[0-9A-Z]{16}`; `Bearer
  [A-Za-z0-9._-]{20,}`; `BEGIN [A-Z]+ PRIVATE KEY`; `password[=:][^ "]{8,}`;
  `secret[=:][^ "]{8,}`.
- Raw hits across the 17 delivery files: exactly ONE —
  `test_langfuse_integration.py:234` `secret=sk-CANARY_OTEL_RESOURCE_CP002C`
  — a KNOWN TEST CANARY (deliberate fake value injected by
  `test_serialized_otlp_payload_contains_no_canary`, prefix `CANARY_`), not a
  real credential.
- After excluding that known canary: **0 unexpected hits**.
- `.env` actual sensitive values (21 keys: SALT, ENCRYPTION_KEY,
  NEXTAUTH_SECRET, POSTGRES_PASSWORD, CLICKHOUSE_PASSWORD,
  MINIO_ROOT_PASSWORD, LANGFUSE_INIT_PROJECT_*_KEY,
  LANGFUSE_INIT_USER_PASSWORD, LANGFUSE_S3_*_ACCESS_KEY_ID /
  *_SECRET_ACCESS_KEY, LANGFUSE_ADMIN_API_KEY, LANGFUSE_PUBLIC_KEY,
  LANGFUSE_SECRET_KEY) were scanned value-by-value in memory against the 17
  delivery files: **zero occurrences** (key names + hit counts only; values
  never printed).

### Final five-file SHA (reconciliation target)

```
939fe60410f013b58f8fde6d12f414baaad221f7f65c15bdc573042e3084986a  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
57f5e15ab30edcbe0922e5771c594e2455148184a77af2e328a69de42c8e1a62  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-9th-round, i.e. end of round eight)
736883644dad7944162bdbd35b2025b9ad0c767bf4de7ed72963dba4f029f897  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Eighth-round hashes (test
`3b772c0f...`) are SUPERSEDED by the values above; fixture/override/env
unchanged (no production code touched).

## Eighth-Round Repair Record (2026-08-03) — SUPERSEDED by the Ninth-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Seventh Independent Review verdict: **BLOCK** — `CLOSURE-07` still had
two deterministic false Greens:

1. `metadata_names` / `metadata_values` both present but of UNEQUAL length —
   the parser ignored the stray elements and accepted the leading attributes
taskId (`DUPLICATE_ATTRIBUTE_FALSE_GREEN`-family);
2. a taskId AnyValue carrying a legal `stringValue` PLUS another OTLP value
   arm (`boolValue`/`intValue`/`doubleValue`/`arrayValue`/`kvlistValue`/
   `bytesValue`) was still accepted on `stringValue` alone.

### CLOSURE-07 eighth-round repair (even parallel metadata + single-arm AnyValue)

- New shared helper `_anyvalue_string(value)`: accepts a dict whose
  `stringValue` is a string AND which carries NONE of the six known non-string
  OTLP value arms (key-existence check — a present-but-empty arm still fails
  closed). Both the attributes path and the parallel-metadata dict path use
  the SAME helper, so neither representation is stricter/laxer than the
  other. Parallel metadata additionally still accepts a RAW string value.
- `_same_record_task_id` now checks BEFORE reading parallel values:
  one-sided presence, non-list containers and `len(metadata_names) !=
  len(metadata_values)` all return `None` immediately (the old code skipped
  non-`taskId` names / extra values and false-Greened on the attributes hit).
- Real Red first (top-level `_parse_s3_identity_mod` seam, old code):
  `4 failed` — `test_closure07_parallel_metadata_extra_value_fail_closed`,
  `test_closure07_parallel_metadata_missing_value_for_unrelated_name_fail_closed`,
  `test_closure07_attribute_anyvalue_multiple_arms_fail_closed`,
  `test_closure07_parallel_metadata_anyvalue_multiple_arms_fail_closed`.
  All four failed on the target defect (parser returned a triple instead of
  `None`); no config/syntax/fixture errors.
- Green after the fix: the SAME four node IDs `4 passed`; full CLOSURE-07
  unit selection `21 passed` (incl. the new 4-variant parametrized POSITIVE
  control — attributes-stringValue / parallel-raw-string /
  parallel-stringValue / flat `metadata.taskId` — each still parsing to the
  full triple).

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit: **1 passed** (156.90s, full lifecycle).
- Whole `test_langfuse_integration.py` (explicit lane): **31 passed**
  (157.18s) — 23 previous + 4 negatives + 4 positive variants, actual pytest
  count.
- Default-mode whole file (self-hosted env vars unset): **29 passed,
  2 skipped** (0.30s).
- `tests/agentic_context` full suite (explicit lane, WITHOUT `-p no:logging`):
  **161 passed, 1 skipped** (163.53s).
- A/B regression: **16 passed**; cache regression: **14 passed**;
  off-baseline serial (no concurrent pytest): **78 passed, 1 skipped**;
  CLOSURE-06 mutation A/B (real SQL text mutations): **2 passed**.
- `py_compile` 3 test files: OK; 13 JSON fixtures: all valid; 17-file
  whitespace check: 0 errors; credential-signature scan: 0 hits; .env
  high-sensitivity value leakage scan: zero hits.
- Code review: **pass** (fail-closed completeness, negative/positive pairing;
  2 out-of-scope nits not changed). Security review: **pass** (key-existence
  arm rejection with no bypass, length check before indexing, raw_decode
  parses without code execution, parameter-array `docker exec`, no widened
  injection surface).
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  observer short-flow probes true (`shortTcpSeen=true`, `shortUdpSeen=true`,
  `unknown={}`, `mapHash=16d8dd68c2939732`); final `docker compose down`
  (no `-v`, user double-confirmed via ask) -> **0 containers, 5
  `compose_langfuse_*` volumes kept**. No `volume rm` / `prune`.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round
(`--pull never --no-build`). Unclassified: **0**. Cost: **0**.

### Final five-file SHA (reconciliation target)

```
3b772c0fce8fbcc86e758f597f9c62cbfb87b0d4f5774bd895e201d08d5174b3  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
944d919f89ec32b40283a18ab25bcc824953c1ceeea28ca8f04b20aa12c69fdf  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-8th-round, i.e. end of round seven)
736883644dad7944162bdbd35b2025b9ad0c767bf4de7ed72963dba4f029f897  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Seventh-round hashes (test
`036cf3fc...`) are SUPERSEDED by the values above; fixture/override/env
unchanged (no production code touched).

## Seventh-Round Repair Record (2026-08-03) — SUPERSEDED by the Eighth-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Codex Sixth Independent Review verdict: **BLOCK** — `CLOSURE-07` still had a
deterministic false Green:
`DUPLICATE_ATTRIBUTE_FALSE_GREEN=True`, `CONFLICTING_SHAPES_FALSE_GREEN=True`
(`_same_record_task_id` returned the FIRST legal taskId and ignored later
conflicting values in the same record / other supported representations), and
a path without `/otel/<project>/` returned `(None, trace_id, task_id)`.

### CLOSURE-07 seventh-round repair (unambiguous same-record candidate)

- `_same_record_task_id` rewritten: it now collects EVERY supported occurrence
  in the record — all `attributes` entries, parallel `metadata_names`/
  `metadata_values` and the flat `metadata.taskId` key — with NO source or
  ordering priority. It returns the string only when there is EXACTLY ONE
  well-formed candidate; zero, multiple, duplicated, conflicting or any
  malformed supported candidate (present key without a valid stringValue)
  returns `None` (fail closed).
- `_parse_s3_identity_mod` now returns `None` immediately when the object
  path has no `/otel/<project>/` segment — `None` is never placed into a
  candidate triple.
- Real Red first (top-level `_parse_s3_identity_mod` seam, old code):
  `5 failed` — `test_closure07_conflicting_attributes_fail_closed`,
  `test_closure07_attribute_parallel_metadata_conflict_fail_closed`,
  `test_closure07_duplicate_same_taskid_fail_closed`,
  `test_closure07_malformed_after_valid_fail_closed`,
  `test_closure07_missing_project_path_fail_closed` (the correct value was
  placed FIRST in every conflicting pair to prove the old first-hit logic
  false-Greens).
- Green after the fix: the same five tests `5 passed`; all CLOSURE-07 tests
  `12 passed`; full unit `20 passed, 2 skipped`.

**Post-review micro-fix (2026-08-03, after this round's code review):**
- One-sided parallel metadata (`metadata_names` present without a
  `metadata_values` list, or malformed containers) and a non-list
  `attributes` key now fail closed too — added
  `test_closure07_onesided_parallel_metadata_fail_closed` with a REAL Red:
  the counterexample combines a VALID attributes taskId with one-sided
  `metadata_names`; temporarily reverting the one-sided check made the test
  FAIL (old first-hit code bound the record), restoring it made the test
  pass again (`1 failed` -> `21 passed, 2 skipped`). Final re-verified:
  whole file (explicit lane) `23 passed` (156.87s), 0 containers / 5
  volumes after the authorized no-`-v` down. The test hash below reflects
  the micro-fixed file.

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit: **1 passed** (156.71s, full lifecycle).
- Whole `test_langfuse_integration.py` (explicit lane): **22 passed**
  (157.47s) — 17 previous + 5 new counterexamples, actual pytest count.
- `tests/agentic_context` full suite (explicit lane): **152 passed,
  1 skipped** (150 + 2 caplog tests re-run without `-p no:logging`).
- A/B regression: **16 passed**; cache regression: **14 passed**;
  off-baseline serial: **78 passed, 1 skipped**; default-mode integration:
  **20 passed, 2 skipped**.
- `py_compile` 3 test files: OK; 13 JSON files: all valid; 17-file whitespace
  check: 0 errors; privacy scan: zero sensitive hits.
- Docker: compose up `--pull never --no-build` -> 7 containers Up/Healthy,
  observer short-flow probes true; final `docker compose down` (no `-v`, user
  double-confirmed) -> **0 containers, 5 `compose_langfuse_*` volumes kept**.

### Network classes and cost

Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
counted separately. Dependency/image downloads: none this round. Unclassified:
**0**. Cost: **0**.

### Final five-file SHA (reconciliation target)

```
036cf3fc6205876508c896145a05d84e6ec558ae37e270eccc678e020a08a36f  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
ae00f62a2e7d19f9925d49ebe29657c6927b6aab1bdea27222a137c8875477df  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-update hash of this file)
736883644dad7944162bdbd35b2025b9ad0c767bf4de7ed72963dba4f029f897  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally. This file's hash chain for the seventh round (audit trail):
`ae00f62a...` (pre-7th-round, i.e. end of round six) ->
`696ca20c...` (7th-round record + §6/§10 first pass) ->
`91c24682...` (after the one-sided-metadata micro-fix) ->
`632d1371...` (after the Red-capable counterexample rework). The final
hash of THIS update is NOT self-declared here — Codex reconciles it
externally against the on-disk file. Sixth-round hashes (test
`3483a4ba...`) are SUPERSEDED by the values above; fixture/override/env
unchanged (no production code touched).

## Sixth-Round Repair Record (2026-08-03) — SUPERSEDED by the Seventh-Round Repair Record above

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Fifth Independent Review verdict: **BLOCK** (CLOSURE-02/06/07, see the section
below which is kept verbatim as the review truth). All three blocking findings
were repaired in this round within the five-file allowlist; no production code,
no commit/push, no TASK-003 entry.

### CLOSURE-06 — real SQL-text mutation (false-Green seam closed)

- `_drive_trace_row_set` rewritten: `fake_query` is now a SQL-OBSERVING fake
  ClickHouse. It parses the REAL SQL text (exact taskId value, `trace_id`,
  `name IN (...)`, `LIMIT n`, GROUP BY) and derives every result from a fixed
  FULL database (`db_tasks`, `db_spans`) — pre-filtered caller rows are
  rejected (the 5th-round seam). Unparseable SQL raises (fail closed).
- `_mutate_trace_row_set` recompiles `_trace_row_set` source with the mutation
  injected into its REAL SQL text (`name IN ('generation','compaction',
  'task')` for Mutation A; `LIMIT 1` on the taskId lookup for Mutation B);
  `_restore_trace_row_set` restores the ORIGINAL function object; residue
  check asserts object identity + on-disk file SHA unchanged.
- The SAME invariant assertion is RED under each mutation (the SQL-level fake
  observes the predicate and masks the extra span / collapses the two traces)
  and GREEN after restore. Persistent extra-span / split-trace /
  reshuffled+duplicate regressions kept.
- Red: initial rewrite had `3 failed` (fake taskId rows unpack bug — the real
  Red exposed it); fixed then `5 passed`. Full unit `15 passed, 2 skipped`.

### CLOSURE-07 — structured same-record binding (fallbacks deleted)

- `_parse_s3_identity_mod` rewritten: `json.JSONDecoder.raw_decode` extracts
  inline event JSON deterministically (NO cross-blob regex hunting); string-
  form `traceId` and bare `taskId` fallbacks DELETED; `_buffer_trace_id`
  accepts ONLY `{"type":"Buffer","data":[...]}` with exactly 16 bytes each
  0..255; `_same_record_task_id` reads metadata.taskId from the SAME record
  (attributes array / parallel metadata arrays / flat key); multiple or
  conflicting candidates, missing or malformed fields -> None (fail closed).
- `_mk_s3_blob` rebuilt as a realistic resourceSpans/scopeSpans/spans tree
  with per-span `_mk_s3_span` (traceId/taskId independently optional) to build
  the cross-record Frankenstein negatives.
- New Red counterexamples: pure string fallback, bare taskId, cross-record
  Frankenstein (both same-task and wrong-trace variants), malformed Buffer
  (15/17 bytes, 256, -1, non-integer), wrong project, unrelated delayed
  object (wrong trace / wrong task), historical object — 7 passed; integration
  and counterexamples share the same module-level parser.
- End-to-end xl.meta read changed to parameter-array `docker exec cat`
  (`check=True`, no `sh -c` path concatenation, no stderr swallow).

### CLOSURE-02 — real short TCP/UDP conntrack retention

- observer.js now fires deterministic probes at bootstrap with FIXED source
  ports: short TCP to redis `172.30.250.11:6379` (sport 41321, connect then
  destroy) and short UDP to Docker DNS `127.0.0.11:53` (sport 41322, one
  datagram then close). After the sockets close, `classify()` sets
  `shortTcpSeen`/`shortUdpSeen` ONLY from a real conntrack ORIGINAL tuple
  matching the exact probe flow (fixed sport + allowed dst ip:port) — never
  set directly, never via `classifyTuple` alone. The observer refuses to write
  the ready file unless BOTH flows are observed (fail closed).
- Report gains `shortTcpSeen`/`shortUdpSeen`; `_assert_egress` asserts both
  are `true` persistently (before-restart and full-window segments). Existing
  fail-closed counterexamples (wrong port, UDP backend, 443, 198.18, public,
  IPv6) and observer ID/PID/StartedAt/netns/mapHash restart invariants kept.
- Real evidence (docker exec read): `{"sawConntrack":true,"sawAllowedBackend":true,
  "shortTcpSeen":true,"shortUdpSeen":true,...,"unknown":{}}` with
  `mapHash=16d8dd68c2939732`; compose up `--pull never --no-build` -> 7
  containers Up/Healthy, observer healthy only after the short flows.

### This-round real runs (all executed, no pre-filled counts)

- TEST-002-07 explicit: **1 passed** (156s, full lifecycle startup -> emit ->
  read-back -> restart -> ready -> S3 -> finish).
- Whole `test_langfuse_integration.py` (explicit lane): **17 passed** (157s).
- A/B regression (`test_usage_accounting.py` + `test_free_replay.py`):
  **16 passed**.
- `tests/agentic_context` full suite (explicit lane): **147 passed, 1 skipped**
  (2 caplog errors in the first run were caused by `-p no:logging` disabling
  the logging plugin; re-run without it: 2 passed).
- cache regression: **14 passed**; off-baseline serial: **78 passed, 1 skipped**.
- `py_compile` 3 test files: OK; 13 JSON files: all valid; 17-file whitespace
  check: 0 errors; privacy scan: zero sensitive hits (no PASSWORD/SECRET/KEY/
  SALT/ENCRYPTION value from CONFIG_ROOT/.env appears in any deliverable; the
  only matches are public identifiers `proj-tofu-cp002d`/`postgres`/
  `clickhouse`).

### Network classes and cost

- Provider/model network: **0**. Langfuse loopback: local only (127.0.0.1:3000),
  counted separately. Dependency/image downloads: none this round (existing
  frozen digests, `--pull never --no-build`). Unclassified: **0**. Cost: **0**.

### Final five-file SHA (reconciliation target)

```
036cf3fc6205876508c896145a05d84e6ec558ae37e270eccc678e020a08a36f  tests/agentic_context/test_langfuse_integration.py
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516  tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
9a546bd446e0f69032c33fb314abbbb80364a14db00cde818c7c64dca5cf010b  docs/TASK-002_FREE_VALIDATION_REPORT.md  (pre-update hash of this file)
736883644dad7944162bdbd35b2025b9ad0c767bf4de7ed72963dba4f029f897  /Users/zjhmacair/projects/.tofu-task-002-cp002d/compose/docker-compose.override.yml
8ec7920275b64fc71e7ab3de852247996b48ba50735bac4a35bcab86fdd02d81  /Users/zjhmacair/projects/.tofu-task-002-cp002d/.env
```

The report's own updated hash is NOT self-declared here — Codex reconciles it
externally. The Fifth-Review hashes (test `f4162df0...`, override `238a945d...`)
are SUPERSEDED by the values above; fixture/env unchanged.

**Post-review micro-fixes (2026-08-03, after this round's code review):**
- `_assert_egress` now called on the BEFORE-restart segment too
  (`observer.report()`, label `before-restart`) — the comment/documentation
  claimed both segments; the full-window call remains.
- observer fail-closed branch (`shortTcpSeen || shortUdpSeen` missing) now
  `process.exit(1)` instead of a silent return, so a missing probe can never
  exit 0 and masquerade as a healthy observer.
- Re-verified after the micro-fixes: TEST-002-07 **1 passed** (157s),
  whole file **17 passed** (157s) — same lane, fresh runs. The two hashes
  above (test/override) reflect the micro-fixed files.

## Historical Attempt Record

## Fourth-Round Repair Record (2026-08-02) — CLOSURE-02/06/07 Architecture Reset

**Status: repair complete, evidence below. Codex Closure APPROVE has NOT been
issued — this is a repair record, not a self-declared Closure.**

Following Codex's `CODEX_CP002D_OBSERVER_PID1_REDESIGN` and
`CODEX_CP002D_STATIC_ENDPOINT_REFREEZE` rulings, the entire CLOSURE-02
observation path was rebuilt from scratch (the earlier reclassify/epoch
patch line was abandoned — Codex's BLOCK of it stands).

### CLOSURE-02 — PID1 observer + static endpoints (NEW architecture)

- **PID1 observer**: `egress-observer` runs the REAL Node conntrack observer
  as PID 1 (bootstrap `sh -c` heredocs the inline source into tmpfs then
  `exec node`; no `sleep infinity`, no pytest `docker exec` injection). The
  observer is the STABLE netns OWNER (frontend+backend, publishes
  `127.0.0.1:3000`); `langfuse-web` joins its netns
  (`network_mode: service:egress-observer`) and `depends_on` its health, so
  observation covers web FIRST startup (observer `readyAt` asserted strictly
  earlier than web `StartedAt`).
- **Static endpoints** (`STATIC_ENDPOINT_REFREEZE`): pinned subnets
  `172.30.250.0/24` (backend, `internal: true`) + `172.30.251.0/24`
  (frontend), per-service `ipv4_address` (postgres .10 / redis .11 /
  clickhouse .12 / minio .13 / worker .20 / observer .2 backend + .2
  frontend), `extra_hosts` pinning service-name → static IP (prevents
  198.18 synthetic mapping). Verified subnets free of Docker-network and
  host-route conflicts before apply. This eliminated the observed restart
  IP swap (postgres 172.21.0.5↔172.21.0.4 Red).
- **Immutable exact endpoint map** `(service, protocol, ip, port)`, built
  once after DNS cross-check against the pinned IPs, hashed (`mapHash`);
  conntrack ORIGINAL-direction tuple classification only, reply tuple kept
  as same-flow evidence and never re-classified; sanitized recording
  (proto/ip/port/count only). NO IP-union / gateway blanket / RFC1918
  blanket / 198.18 blanket. `mapHash` asserted unchanged across restart.
- **443 closed**: the only observed public-443 egress was Prisma's
  `checkpoint-client` update check at `prisma migrate deploy` boot.
  `CHECKPOINT_DISABLE=1` (supported config) eliminates it — `unknown: {}`
  and no 443 after fresh up.
- **Deterministic classifier counterexamples**: `observer.js` exposes a
  `testClassify` seam (SAME endpoint map + classify logic, tuple-injected,
  no network). 9 counterexamples Green, including the real bug found and
  fixed: backend UDP was wrongly classified allowed (backend map is
  TCP-only — added a `proto==='tcp'` check). Coverage: backend IP+wrong
  port→unknown, backend UDP→unknown, self→gateway→unknown,
  gateway→self:3000→allowed host-loopback-in, gateway→self:9000→unknown,
  valid backend TCP→allowed, web→198.18:443→unknown, Docker DNS
  UDP→allowed, loopback→allowed.
- **Endpoint-drift fail-closed**: `_WebEgressObserver` (test side) only
  READS the periodically-and-atomically-written report (never kills the
  observer); asserts observer identity/netns/mapHash unchanged across
  restart, backend container ID+IP unchanged, StartedAt ADVANCED
  (restart re-spawn proof, not relaxed).

### CLOSURE-06 — persistent split/extra-span + Mutation A/B

3 persistent counterexample tests prove `_trace_row_set`'s exact frozenset
comparison (NO `name IN` pre-filter) DETECTS: extra HTTP/DB span→fail,
split trace→fail, reshuffled order still matches (order-insensitive) but
duplicate span→fail. Mutation A/B is embedded: the same test asserts the OLD
`name IN` pre-filter would have MASKED the extra span (Mutation A sanity:
`old==expected` proves masking, `new!=expected` proves detection). 3 passed.

### CLOSURE-07 — full path + fail-closed + trace_id binding

`_minio_event_objects`: no `|| true`, no `2>/dev/null` (fail-closed
`check=True`); reconstructs FULL object paths from `ls -R` directory
headers. Discovered MinIO stores each object as a `<uuid>.json/` DIRECTORY
holding an `xl.meta` binary blob (not plain JSON). Binding: read the blob to
the host, decode the `{"type":"Buffer","data":[...]}` traceId byte array to
hex, and require it to equal THIS emission's trace_id. Buffer decode
verified correct. TEST-002-07 explicit 1 passed.

### Fourth-round matrix (all real runs, this turn)

- TEST-002-07 explicit: **1 passed** (fresh up clean window, 151-156s)
- Full integration file: **12 passed** = 12 test functions (1 TEST-002-07 +
  1 classifier-counterexample test [11 cases inside] + 5 CLOSURE-06
  production-grade Mutation tests + 2 CLOSURE-07 counterexamples + 3 CP-002C
  tests; rerun after the production-grade Mutation A/B fix — 12 passed in
  156.77s)
- A/B (usage + free_replay): **16 passed**
- agentic_context full (minus integration): **130 passed, 2 skipped**
- cache regression (settle/mid_anchor/ttl/prefix_byte_identity): **67 passed**
- off-byte serial: **78 passed, 1 skipped**
- 17 individual files `git diff --no-index --check`: **whitespace_errors=0**
- Privacy scan of delivered files: **zero real-secret hits**
- Cleanup: `docker compose down` (no `-v`), all 7 containers + both networks
  removed, 5 `compose_langfuse_*` named volumes retained.

### Fourth-round BLOCK fixes (Codex 4th review)

1. **Classifier seam unified**: extracted ONE pure `classifyTuple(m, proto,
   src, dst, dport)` used by BOTH the live conntrack path AND the injected
   `testClassify` seam (testClassify no longer a hand copy; `classifyTuple`
   exported for direct test use). Added IPv6 counterexamples (tcp6 public →
   unknown; `::1` loopback → allowed — found+fixed `::1` src misclassified
   as unknown:inbound). 11 counterexamples Green.
2. **CLOSURE-06 real Mutation A/B (production-grade mutation execution,
   Codex 5th-round fix)**: `_drive_trace_row_set` monkeypatches ONLY the
   ClickHouse transport and drives the REAL `_trace_row_set`. Mutation A
   simulates the ClickHouse result of a PRODUCTION SQL defect (span query
   still carrying `name IN` pre-filter) → the production path ACCEPTS the
   extra-span trace (false Green Red); `monkeypatch.undo()` + full row set →
   the SAME function detects it (restore Green). Mutation B simulates a
   `LIMIT 1` taskId lookup (multiple traces collapse to one) → the
   production cardinality check is bypassed (false Green Red); restore with
   both trace rows → the SAME function returns None (rejects split/
   multi-trace). Mutations act on the production code path via the stubbed
   transport, NOT on re-derived test data. 5 tests passed.
3. **CLOSURE-07 structured binding**: `_parse_s3_identity_mod` (SHARED
   module-level parser — no nested copy, fixing the duplicate-seam pattern
   flagged in review) binds the (project_id from object path
   `/otel/<proj>/`, trace_id from Buffer byte array, task_id from OTLP
   `metadata.taskId` stringValue) triple — not the trace string alone. Both
   the integration binding AND the counterexamples drive this SAME
   module-level function. Historical-object counterexample (before-set
   object excluded from diff) + unrelated-delayed-object counterexample
   (different trace_id OR task_id not bound; only exact triple bound).
   2 tests passed.

Candidate SHA after these fixes:
- `test_langfuse_integration.py`: `f4162df06ff52b7bd83f12a3e8eb5c55005c11755dbcd42c089b864d3f2e8a87`
- `langfuse-self-hosted-v1.json`: `9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516`
- `docker-compose.override.yml`: `238a945d1af39b61d585e97d452c45eaae66f93c8035f8a3a44c189e28c21398`

### Changed files (allowlist only)

- `tests/agentic_context/test_langfuse_integration.py`
- `tests/agentic_context/fixtures/langfuse-self-hosted-v1.json`
- `docs/TASK-002_FREE_VALIDATION_REPORT.md`
- `$CONFIG_ROOT/compose/docker-compose.override.yml` (PID1 observer + static
  endpoints + extra_hosts + CHECKPOINT_DISABLE)
- `$CONFIG_ROOT/.env` (unchanged this round)

No production code changed; no commit/push/pull/build/install; no new
images/volumes/mounts; no TASK-003 entry.

- Worktree: `/Users/zjhmacair/projects/ToFu-task-002-dev`
- Branch: `codex/task-002-dev`
- HEAD: `e757098d9992a56be4f409b72013f88335501a66` (TASK-001 CP-001D Closure commit; **未 commit、未 push**)
- 生成时间: 2026-08-02 (local)
- 验证环境: `/Users/zjhmacair/projects/.venvs/tofu-task-002-cp002c/bin/python` (Python 3.11.15; langfuse==4.14.2, OTel SDK 1.44.0 冻结)
- 外部配置: `$CONFIG_ROOT`（本机外部配置目录; .env 权限 600, 值不在此报告; 真实路径见 CONFIG_ROOT 环境约定）

## 1. REQ -> AC -> TEST 覆盖

| REQ | AC | TEST | 状态 |
|---|---|---|---|
| REQ-002-01 | AC-002-01 | TEST-002-01 (test_free_replay::test_free_replay_state_matrix) | ✅ 覆盖于 7 passed |
| REQ-002-02 | AC-002-02 | TEST-002-02 (test_free_replay::test_activation_threshold_sensitivity_is_reproducible) | ✅ 覆盖于 7 passed |
| REQ-002-03 | AC-002-03 | TEST-002-03 (test_usage_accounting::test_provider_token_normalization_and_run_sum) | ✅ 覆盖于 9 passed |
| REQ-002-04 | AC-002-04 | TEST-002-04 (test_usage_accounting::test_cost_and_generation_reconcile_to_tofu_truth) | ✅ 覆盖于 9 passed |
| REQ-002-05 | AC-002-05 | TEST-002-05 (test_free_replay::test_network_classes_report_zero_provider_calls) | ✅ 覆盖于 7 passed |
| REQ-002-06 | AC-002-06 | TEST-002-06 (test_langfuse_integration::test_serialized_otlp_payload_contains_no_canary) | ✅ 3 passed (含反例 + fail-open) |
| REQ-002-07 | AC-002-07 | TEST-002-07 (test_langfuse_integration::test_self_hosted_langfuse_restart_preserves_trace) | ✅ 1 passed (显式模式) |

## 2. 命令与计数 (实际输出, 无预填)

所有命令: `cd /Users/zjhmacair/projects/ToFu-task-002-dev && export PYTHONPATH=$PWD _TOFU_ENV_REEXEC=1`; `PY=/Users/zjhmacair/projects/.venvs/tofu-task-002-cp002c/bin/python`。

| # | 命令 | exit | passed | failed | skipped |
|---|---|---|---|---|---|
| 1 | `$PY -m pytest tests/agentic_context/test_usage_accounting.py -q` | 0 | 9 | 0 | 0 |
| 2 | `$PY -m pytest tests/agentic_context/test_free_replay.py -q` | 0 | 7 | 0 | 0 |
| 3 | `$PY -m pytest tests/agentic_context/test_langfuse_integration.py -q` | 0 | 3 | 0 | 1 |
| 4 | `$PY -m pytest tests/agentic_context -q` | 0 | 133 | 0 | 2 |
| 5 | `$PY -m pytest tests/test_cache_prefix_byte_identity.py tests/test_cache_replay.py -q` | 0 | 14 | 0 | 0 |
| 6 | `$PY -m pytest tests/agentic_context/test_off_byte_baseline.py::test_off_byte_identity_with_context_and_langfuse_flags -q` (独立串行) | 0 | 1 | 0 | 0 |
| 7 | `$PY -m py_compile <3 个 TASK-002 Python 文件>` | 0 | — | — | — |
| 8 | `$PY -m json.tool <13 个 TASK-002 JSON fixtures>` | 0 | 13 valid | 0 | 0 |
| 9 | `git diff --no-index --check /dev/null <f>` × 17 untracked 文件 | 0 | — | — | whitespace_errors=0（普通 `git diff --check` 不检查 untracked，Codex 独立复验一致） |
| 10 | `git status --short --untracked-files=all` | 0 | 9 个折叠 status 条目，展开为 17 个 individual untracked files | — | — |
| 11 | `sha256sum <16 个交付文件>` | 0 | 见 §6 | — | — |
| 12 | 隐私扫描 (protobuf/JSON/日志/报告) | 0 | 零命中 | — | — |
| 13 | TEST-002-07 显式模式: `TOFU_CP002D_SELFHOSTED=1 ... $PY -m pytest tests/agentic_context/test_langfuse_integration.py -q` | 0 | 4 | 0 | 0 |

TEST-002-07 显式模式运行前置: `set -a && . <CONFIG_ROOT>/.env && set +a` + `TOFU_CP002D_SELFHOSTED=1` + `TOFU_CP002D_COMPOSE_DIR=<CONFIG_ROOT>/compose` + `LANGFUSE_BASE_URL=http://127.0.0.1:3000`。

## 3. CP-002D 环境证据

- 官方 Compose: 模板来源 Langfuse **v4.2.0** (peeled commit `314804b5c68d42bc742505c7b2552298bfe0ca88`)；**运行时镜像实际 4.1.0**（FINDING-002-CLOSURE-05 / Codex CP002D_VERSION_REFREEZE：Docker Hub `langfuse:4` 当前仅发布 4.1.0，OCI `org.opencontainers.image.version=4.1.0`、revision `54f3748a1fe1b6c79eb2aefbfcf7cae8a8b9a412`，已核对 web/worker 两镜像一致）
- Compose SHA-256 (字节不变): `61da018f80685696f6ce7712ea46e57775b37b001a761a305a3f8e75597f716e` (8481 bytes)
- 服务: `langfuse-web` / `langfuse-worker` / `clickhouse` / `minio` / `redis` / `postgres`, 全部 `restart: always`
- image RepoDigests (pull 后锁定, digest-pinned override):

| image | digest |
|---|---|
| docker.io/langfuse/langfuse:4 | sha256:cff59a366f9773f9e1d7060655cc63441b1e4ad27e8ad40ebdaebe2151a014cb |
| docker.io/langfuse/langfuse-worker:4 | sha256:61e9f83f5f1e5b6f8745215db193f5d201b4cba9ed543e539104552c1b3dc106 |
| docker.io/clickhouse/clickhouse-server:25.12 | sha256:8a790dd3468db22b1d4e7b18a176f378ff5ff6053b9c48dd4ea1fa71a24c5ba6 |
| cgr.dev/chainguard/minio (latest) | sha256:82253cf7ef17ca975187a938245bec6be17576a037556b0adb72d8e13c426360 |
| docker.io/redis:7 | sha256:595cc6f2bb3af6e03347b90deb6123c6aa2c81dea05ce08128de8a174b6ac67b |
| docker.io/postgres:17 | sha256:a426e44bac0b759c95894d68e1a0ac03ecc20b619f498a91aae373bf06d8508d |

- 端口绑定 (compose config 与运行时 docker ps 均证明, 全部 `127.0.0.1`, 无 0.0.0.0/::):
  `3000->3000` (web), `3030->3030` (worker), `8123/9000` (clickhouse), `9090->9000`, `9091->9001` (minio), `5432` (postgres), `6379` (redis)。官方文件 `3000:3000` 与 `9090:9000` 未绑定 loopback, 已由 override `!override` 强制替换为 127.0.0.1。
- 遥测已禁用 (经 CONFIG_ROOT/.env 的 TELEMETRY_ENABLED 开关配置; 该布尔值非敏感, 此处不展开)。
- 健康: `/api/public/health?failIfDatabaseUnavailable=true` → 200; `/api/public/ready` → 200。
- 安全配置: 全部 CHANGEME 凭据随机化 (openssl rand)。EVENT/MEDIA 上传 S3 凭据在 .env 中**各定义恰好一次且 == MinIO root**（FINDING-002-CLOSURE-03 返修：删除了与 root 偏离的 3 个重复 `*_SECRET_ACCESS_KEY` 影子定义）；BATCH_EXPORT lane 官方默认 disabled，不在此 exercise。`ADMIN_API_KEY` 经 override 注入 (v4 读取 `ADMIN_API_KEY` 无前缀); 凭据仅存 CONFIG_ROOT/.env (600), 未打印/未入仓库/未入报告。
- 网络隔离 (FINDING-002-CLOSURE-02 容器侧): override 拆分双网络——`backend`(`internal: true`, worker+clickhouse+minio+redis+postgres, 无外连/无网关) 与 `frontend`(普通 bridge, 仅 langfuse-web, 因 Docker 不在 internal 网络绑定已发布 host 端口); web 同时加入 backend 以达数据存储, 并设 `HOSTNAME=0.0.0.0` 使其对发布的 127.0.0.1:3000 可达。实测: backend 容器外连/DNS 均 BLOCKED, 容器间互达正常, 宿主经 loopback 可达 web。

## 4. named volumes 重启证据

5 个 named volumes (docker volume ls):

```
compose_langfuse_clickhouse_data
compose_langfuse_clickhouse_logs
compose_langfuse_minio_data
compose_langfuse_postgres_data
compose_langfuse_redis_data
```

TEST-002-07 内 `_volume_identity` = sha256 over 排序后的 `<name>=<Driver>/<Mountpoint>` 行; **restart 前后 identity 一致** (断言通过)。重启使用 `docker compose restart`, 无重建、无 `down -v`/`volume rm`/`prune`。

## 5. 网络分类与费用

| 类别 | 计数 |
|---|---|
| Provider/模型 | **0** (无任何 Provider 调用; TEST-002-07 断言 loopback connect > 0 且 unknown == 0) |
| Langfuse loopback | TEST-002-07 实测 > 0 次 (真实 SDK OTLP 导出 → 127.0.0.1:3000; socket 监控计数) |
| 依赖/镜像下载 | 已单独授权记录: PyPI 依赖安装 (CP-002C venv) + Docker 官方镜像 pull (CP-002D) |
| 未分类网络 | **0** — FINDING-002-CLOSURE-02 返修后为**双层**: (a) 宿主进程 `socket.socket.connect` **fail-closed**——非 loopback 目标记录后 `raise OSError` 阻断(不放行), 主线程于 emit 后/restart 后/测试末尾三处复查; (b) 容器侧 `backend` 网络 `internal: true`(无外连/无网关, 实测 egress+DNS 均 BLOCKED), web 经 `frontend` 普通 bridge 仅发布 127.0.0.1:3000。 |

费用: **0** (无付费调用)。

## 6. 交付文件 SHA-256

```
12afdd719af90f669caf7d3e6b9b986017641393a332dc7a7ebaeea120e1ec67 tests/agentic_context/test_usage_accounting.py
f911ffbfcd68613be91a15a49d8e7c6cedaeed01a8092b2a05e6346550a49bd1 tests/agentic_context/test_free_replay.py
f5def694568052012ec20b8f981bf6158c3c146b94c8b0ae79a26da5616a493a tests/agentic_context/test_langfuse_integration.py
dd8fb4eb7938c58ed2179ec6c9df14d2f3559a41ed13bb5d39549d5d9b2ee763 tests/agentic_context/fixtures/cost-reconcile-v1.json
33a97c59c2f030c996893df95bf4aaa454b8a610617bcab709dbda8e21a0fdc4 tests/agentic_context/fixtures/provider-usage-v1.json
f489ab7fec2919f4c8582dbda1710b492b1f4ba9cf3b7ebedaa249bfd7ef4fe5 tests/agentic_context/fixtures/otlp-envelope-v1.json
9bd10c74eb36bfd6ec4d8d2f93cad3f79bbe1d787140d5cc8a3d15bb5328a516 tests/agentic_context/fixtures/langfuse-self-hosted-v1.json
1db9d69bddf8cd6df87d4465b41d118cfffc2810405eef60e747d06e1542184d tests/agentic_context/fixtures/free-replay-v1/manifest.json
f7747706a8140c18e22d45b15c76fcdae96201b9317b6710e8aff06654811eb2 tests/agentic_context/fixtures/free-replay-v1/branch-swarm-negative-v1.json
281bcf63d2c8554bd7d98508906cd702cb94391e5748909ed0a90e71736e97eb tests/agentic_context/fixtures/free-replay-v1/cross-task-rehydrate-v1.json
c1ff08e504a0c3fa2944b51116493589a2ebb1338866fd92c4af37fe2df60a95 tests/agentic_context/fixtures/free-replay-v1/long-readonly-v1.json
eddcb9f3f40e495feeaf09b006eb4122d81238bb8b9cc1851226ca0d77bc405e tests/agentic_context/fixtures/free-replay-v1/pinned-tool-pair-v1.json
46f2b6aa79fb5faea3c3ba490a09569190db10afe05b08013034cde4c44a5f7c tests/agentic_context/fixtures/free-replay-v1/rapid-tail-cas-v1.json
eeed1747d45c92fe29539af098f132783c1bd2281b0f22ce8951b8a016a367ca tests/agentic_context/fixtures/free-replay-v1/red-green-v1.json
3c60e5a0f64fd8611176bcf4db585ce6aac38d963a0631be5edd30bc965611f3 tests/agentic_context/fixtures/free-replay-v1/retry-fallback-v1.json
7f975c8477d9a9ca20a28bfaa99c2d0f9fbe6b53cb4cdc858ee00b3ed08cdede tests/agentic_context/fixtures/free-replay-v1/tool-heavy-v1.json
```

最终 diff: `git status --short` 折叠显示 9 个 untracked 条目；展开后为 §6 的 16 个交付文件 + 本报告，共 17 个 individual untracked files。无生产文件改动，17 文件逐一 `git diff --no-index --check` 通过。

## 7. Payload canary 扫描

- TEST-002-06: 9 个 TASK-001 源 canary + 6 个 runtime canary (含 `sk-test-cp002c` 密钥值、OTEL/LANGFUSE 环境回退) 在 protobuf 二进制 + JSON 双表示中**零命中**; 反例测试证明扫描器对故意泄漏必然报错 (非 no-op)。
- 隐私扫描 (grep 密钥/路径/CANARY 模式) 于 TASK-002 交付文件与 docker 服务日志: **零命中**; 仓库内无 `.env`; 密钥仅存 CONFIG_ROOT (600)。

## 8. Review / Security verdict

- code review (sa_20260801_173922 + 聚焦续审): **ship ✅**, 无阻塞级 P1/P2; P2-1 (后台线程 fail 被吞, 假绿面) 已修复, P2-2/P2-3 已加固; 防假绿三层兜底 (loopback count > 0 / rows 非空 / since_ts 微秒过滤) 确认; 非阻塞 P2-4 见 §9 Deferred。
- security review (sa_20260801_174150): **pass, no security issues found**; subprocess 无注入 (参数列表, 无 shell), SQL 面不可利用 (lane 自有 env), 无密钥泄漏, unknown 网络监控有效, volume 操作干净。
- **Codex Closure 复审 (2026-08-02): 初判 BLOCK → 4 findings 全部修复**（见 §8.1）；**复审 2 再判 BLOCK (CLOSURE-05/02/06/07) → 作者报告全部修复**（见 §8.1/§8.2）。**第五轮独立复审 (2026-08-03) 仍为 BLOCK**：CLOSURE-06 两个真实 SQL mutant 均存活、CLOSURE-07 fallback/跨记录反例假绿、CLOSURE-02 缺短 TCP/UDP retention 证据（见报告顶部 Current Closure Gate）。

### 8.1 Closure BLOCK findings 返修闭环

| Finding | 级别 | 问题 | 修复 |
|---|---|---|---|
| FINDING-002-CLOSURE-01 | P1 | TEST-002-07 只 sum count + 比 trace-id 列表, 分裂/重排 trace 可假绿 | `_trace_row_set` 按唯一 `taskId`(metadata 数组精确匹配)定位唯一 trace, 冻结 `(name,type,count)` 行集, restart 前后行集+trace_id 完全一致 |
| FINDING-002-CLOSURE-02 | P1 | unknown 网络记录后仍放行真实 connect; 首次 assert 在 restart 前, 末尾无复查; 容器网络 `internal=false`; 复审 2：web 容器接 `frontend`(NAT 网关 172.22.0.1)有出站路径, 宿主 socket guard 不覆盖容器出站 | 宿主侧 fail-closed(非 loopback `raise OSError` 阻断)+末尾三处复查; 容器侧 override 拆 `backend`(`internal: true`)+`frontend`(web 普通 bridge, 仅因 Docker 不在 internal 网络绑定已发布 host 端口), 非 web 5 服务逐一断言 backend-only; **Codex CP002D_EGRESS_EVIDENCE_REFREEZE 验收**: web 容器内 node `/proc/net/tcp` 全窗口观测器(ESTABLISHED/SYN_SENT 远端地址分类, allowed=RFC1918/loopback/docker-DNS, unknown=公网 IP, 只记 IP:port 计数无 payload), restart 前后两段窗口各做正向控制(须见 established + allowed web→backend/loopback 流)且 unknown==0, 合取覆盖全窗口; 无需 sudo/特权/新镜像/防火墙修改 |
| FINDING-002-CLOSURE-05 | P1 | override 固定的 web/worker digest 实际版本为 4.1.0(非冻结 4.2.0), 报告以 compose 来源版本冒充运行镜像版本 | Codex CP002D_VERSION_REFREEZE 接受 4.1.0 为实际服务端版本: 区分 compose **模板来源 v4.2.0** 与 **运行时镜像 4.1.0**; 报告 §2/fixture/测试 docstring 全部如实区分, 不再以模板版本冒充运行版本; 已核对 web/worker 两镜像 OCI version 一致(4.1.0, revision 54f3748) |
| FINDING-002-CLOSURE-06 | P2 | `_trace_row_set` 用 `name IN (...)` 预过滤, 同 trace 多出 HTTP/DB/其他 span 仍返回预期三行假绿 | 去掉 `name IN` 预过滤, 查询该 trace **全部行**再与预期三行集**精确比较**(frozenset 相等), 额外 span → 集合不匹配 → fail; split-trace 由 taskId 唯一绑定+行集精确比较闭合, extra-span 由全行比较闭合 |
| FINDING-002-CLOSURE-07 | P2 | S3 断言只查 `events/` 顶层非空, 历史 volume 旧对象可假绿 | 改为 emit **前后**对象集合比较: `_minio_event_objects` 用 `ls -R` 抓 `events/otel/.../*.json` 全路径 frozenset, 要求在有界轮询(fixture `s3_new_object_poll_max_wait_s=900`, worker 上传有分钟级批延迟)内出现**本轮新对象**; 历史数据因不在差集内无法假绿 |
| FINDING-002-CLOSURE-03 | P1 | .env 中 EVENT/MEDIA/BATCH_EXPORT SECRET 各重复 2 次且值偏离 MinIO root, "凭证对齐"不成立, 对象存储路径无覆盖 | 删除 3 个影子定义, 凭据各定义 1 次且 == MinIO root; 测试断言每 lane 凭据唯一且 == root + MinIO `events/` 前缀非空(事件上传路径真实 exercise); BATCH_EXPORT 官方 disabled 不 exercise |
| FINDING-002-CLOSURE-04 | P2 | 报告 §1 REQ→TEST 映射与冻结目录不符 | §1 已按 TASK-002.md:111-117 更正 (01/02→test_free_replay, 03/04→test_usage_accounting, 05→test_free_replay, 精确到 test 函数) |

返修范围严格限定: `test_langfuse_integration.py`、`docs/TASK-002_FREE_VALIDATION_REPORT.md`、`CONFIG_ROOT/.env`、`CONFIG_ROOT/compose/docker-compose.override.yml`; 未改生产代码, 未进入 TASK-003。

返修后复验（全部真实运行）: TEST-002-07 显式 **1 passed**（含 CLOSURE-02 两段 egress 观测正向控制 + CLOSURE-07 S3 新对象轮询, 77s）、全文件 **4 passed**、A/B **16 passed**、默认 skip 模式 **3 passed 1 skipped**、agentic_context 全量 **133 passed 2 skipped**、cache **14 passed**、off-byte 串行 **1 passed**、py_compile 3 文件 OK、`git diff --no-index --check /dev/null <17 个新文件>` **whitespace_errors=0**、隐私扫描零命中。

### 8.2 第二轮 Closure BLOCK (CLOSURE-05/02/06/07) 返修

本轮 BLOCK 复审于 2026-08-02 复审 2 给出, 四项修复全部落地于 §8.1 表格（CLOSURE-05 版本修订、CLOSURE-02 egress 观测证据、CLOSURE-06 全行精确比较、CLOSURE-07 S3 新对象差集）。改动文件: `test_langfuse_integration.py`、`fixtures/langfuse-self-hosted-v1.json`、`docs/TASK-002_FREE_VALIDATION_REPORT.md`; 未改生产代码, 未改 override.yml 拓扑（CLOSURE-02 经 Codex EGRESS_EVIDENCE_REFREEZE 接受 web frontend+backend, 仅新增容器内观测）, 未进入 TASK-003。复验: TEST-002-07 显式 **1 passed**、全文件 **4 passed**（均真实运行, 本 turn）。

## 9. Deferred Findings (非阻塞)

- P2-4: `_volume_identity` 按卷名后缀匹配, 同 daemon 存在其他项目同名后缀卷时可能假红 (非假绿); 当前环境唯一 compose 项目, 无实际影响。
- low: clickhouse SQL 中 `project_id` 单引号拼接无转义 (输入源为 lane 自有 env); 建议 `--param_project_id` 参数化。
- low: socket 监控未覆盖 `connect_ex` (stdlib http.client/OTel 栈实际不使用); 建议补 patch 闭合理论缺口。
- low: `n += 1` 计数非原子 (仅影响计数精度, 不影响断言方向)。
- CP-002C 既有 Deferred: connect_ex 未拦、可变 spans 引用、importorskip 子模块粒度、SDK 构造契约依赖。

## 10. 未验证项 / 阻塞 / 下一步

- 未验证: 无新项。第十三轮修复后的完整批准矩阵已在最终候选上重跑（TEST-002-07 1 passed（159.53s）、integration 显式 61 passed（178.18s）、默认模式 59 passed + 2 skipped、agentic_context 全量 191 passed + 1 skipped（184.00s，无 -p no:logging）、closure06 5 passed、cache 2 passed、off-baseline 串行 78 passed + 1 skipped）；最终五文件 SHA 与报告 §6 对账见报告顶部 Thirteenth-Round Repair Record（报告自身更新后 SHA 由 Codex 独立复核）。
- v4 API 限制 (环境事实, 非缺陷): events_only 模式下 legacy `GET /api/public/traces` 返回 404, `GET /api/public/v2/observations` 需 organization key (v4 权限模型); TEST-002-07 读取证据采用官方 compose 的 clickhouse events 存储直查 (`docker exec clickhouse-client`), 更强且独立可审计。
- 阻塞: 无实施阻塞。唯一等待项为 Codex 第十三轮独立 Closure 复审（不自行宣告 Closure，不进入 TASK-003）。
- 下一步: 若 Codex 再 BLOCK，按新 verdict 的 CLOSURE 编号在五文件 allowlist 内限定返修（最小改动 + Red/Green + SHA 对账）；若 APPROVE，由 Codex 走 Closure 流程。

## 11. 状态声明

- **未 commit**: 9 个折叠 status 条目，展开为 17 个 individual untracked files，全部 untracked。
- **未 push / merge / deploy**: 无任何远程或部署操作。
- volumes: 全部保留 (`docker compose down` 不含 `-v`); 复验配置保留于 CONFIG_ROOT。
