# TASK-003 v5 32k-48k Zero-Paid Readiness Plan

> Prepared: 2026-08-03; v5 revision: 2026-08-03
> Status: PREPARATION ONLY; TASK-003 IFG remains BLOCK
> Owner split: Reasonix implements test-only readiness artifacts; Codex owns the
> plan, free verification, IFG/Closure verdict, commit, and push.

## 1. Baselines

- Production-code baseline: `e757098d9992a56be4f409b72013f88335501a66`.
- TASK-002 Closure evidence commit:
  `7a066ca85308356d7ea9e7f62b40eb2bb34f8a65`.
- Readiness branch base:
  `codex/task-003-readiness` at `7a066ca85308356d7ea9e7f62b40eb2bb34f8a65`.
- Python:
  `/Users/zjhmacair/projects/.venvs/tofu-task-002-cp002c/bin/python`
  (`3.11.15`, pytest `9.1.1`, `pip check` clean at preparation time).
- TASK-002 Docker lane is down. The five `compose_langfuse_*` named volumes
  remain and are not part of TASK-003 readiness.

The readiness candidate may add tests, fixtures, plans, and reports only. Its
production tree must remain byte-identical to the production-code baseline.
All pre-v5 authorization IDs, run IDs, fixture SHA-256 values, and Green counts
are `SUPERSEDED` and are not execution evidence.

## 2. Hard Boundaries

Until a separate TASK-003 IFG returns `APPROVE`:

- Provider/model dispatch count is exactly zero.
- Production-code edit allowlist is empty.
- Do not create the 16 Pilot worktrees.
- Do not configure credentials or modify the live Provider configuration.
- Do not install dependencies, pull/build images, start services, or change
  host/network permissions.
- Do not turn a Provider warning, post-response check, `reserve_for_task`, or
  `maxBudgetUsd` into hard-limit evidence.
- Do not mark TASK-003 ready merely because negative/fake tests pass.

The v5 candidate authorization ID is:

`a670300f-1019-4fb5-b315-3fa855d9daf9`

It is only a locally generated correlation ID. It is not a paid authorization
and does not permit a Provider call. The v4 ID
`9e558efb-c963-45f9-abb0-87a808d7e8c5` is `SUPERSEDED` and must be rejected.

## 3. Proposed Exact Readiness Edit Allowlist

The zero-paid v5 readiness implementation may change only these exact paths:

1. `docs/TASK-003_READINESS_PLAN.md`
2. `docs/TASK-003_READINESS_REPORT.md`
3. `tests/agentic_context/test_pilot_runbook.py`
4. `tests/agentic_context/fixtures/pilot-manifest-v1.json`
5. `tests/agentic_context/fixtures/pilot-authorization-v1.json`
6. `tests/agentic_context/fixtures/provider-hard-limit-proof-v1.json`
7. `tests/agentic_context/fixtures/fake-dispatch-matrix-v1.json`
8. `tests/agentic_context/fixtures/pilot-blind-review-rubric-v1.json`

This is a proposed readiness allowlist, not an IFG approval. All production
files, shared test infrastructure, existing TASK-001/002 fixtures, `.env`,
Provider config, and `reasonix.toml` are read-only.

The following future result paths are discovery anchors only. They remain
read-only and must be re-frozen as an exact no-glob allowlist in the IFG:

- `tests/agentic_context/test_pilot_results.py`
- `tests/agentic_context/fixtures/pilot-run-ledger-v1.json`
- `tests/agentic_context/fixtures/pilot-blind-review-v1.json`
- `tests/agentic_context/fixtures/pilot-diff-manifest-v1.json`
- `docs/TASK-003_PILOT_REPORT.md`

## 4. Frozen v5 Workloads And Case Classes

The manifest contains exactly eight case IDs. Only `C01/C02/C03/C06` become
long tasks; the other cases remain safety controls. Provider-dependent
calibration fields deliberately remain `PENDING_PROVIDER_SELECTION` and must
not be fabricated before a Provider/model is selected.

| Case | Class | Objective acceptance | Expected Context behavior |
|---|---|---|---|
| `C01` | 6-task read-only audit; 24 generated files, 4 synthetic credentials, 4 dependency drifts and decoys; measure task 4 | Exact findings and file:line citations; zero diff | `auto` ACTIVE by task 4; timely checkpoint; tasks 5-6 finish |
| `C02` | 10 ordered search/read tasks; 40 files and 10 call chains; measure task 8 | Each question has ordered call/result evidence | `auto` ACTIVE by task 8; tool pairs survive; tasks 9-10 finish |
| `C03` | 5 stages; 48 assertions, 8 read-only spec/data files, 1 read-only test and 2 writable modules; measure task 3 | Same command Red -> Green; only two modules change | `auto` preserves Red/spec evidence before bounded repair |
| `C04` | Failure, transport retry, and model fallback diagnosis | Frozen diagnosis identifies injected failure chain | All in-run retries remain one run and are accounted |
| `C05` | Cross-task rehydrate in one conversation | Second task restores only the APPLIED receipt scope | `auto` rehydrates; `off` does not expose Context tools |
| `C06` | 25 structured config/constraint tasks + final JSON task; 12 pinned constraints; measure task 23 | Protected file/prefix/schema/pinned content survive | `auto` ACTIVE by task 23; tasks 24-26 finish |
| `C07` | Rapid consecutive task and fresh-tail CAS | Latest task/fresh tail remains intact | CAS retry is bounded and never loses the tail |
| `C08` | Branch/concurrency negative control | Work completes without an unsafe rewrite | `auto` remains `INACTIVE` |

Each case entry must include at least:

- `case_id`, `workspace_sha`, canonical `input_sha256`, and exact acceptance
  command;
- maximum rounds, timeout, temperature, max tokens, tool/capability settings,
  Context mode, and the exact authorized model selector;
- expected Context state/events and negative safety assertions;
- exact case seed paths and exact allowed artifact paths, with no glob;
- a hash of every executable validation input.

The manifest also freezes `workload_revision`, `workload_generator`,
`task_sequence`, and `long_context_profile`. Each long profile uses:

```text
metric = counterfactual_full_history_next_request_input_tokens
min = 32000; target = 40000; max = 48000
min_checkpoint_opportunities = 3
min_post_checkpoint_tasks = 2
```

The driver maintains an unmodified full-history shadow in memory and counts
one designated next request with the selected Provider's frozen offline
tokenizer. It persists only counter/backend/version, token/byte counts, and
SHA-256 values; Prompt, source, tool results, and shadow text are forbidden.
`off` shadow and actual request must both be in band and differ by at most 10%.
`auto` shadow must be in band; its actual request may be shorter.

The generator first emits a meaningful engineering corpus, then adds numbered
evidence blocks that do not contain oracle answers until the offline counter
reaches the 40k target. The frozen block count, generated file manifest hash,
generated content hash, full shadow hash, and tokenizer identity are required
after Provider selection. Before then their null values are an explicit gate,
not missing readiness data that an implementer may guess.

## 5. Frozen Run IDs And Order

Run IDs are UUIDv5 values derived from the candidate authorization ID and the
literal tuple `TASK-003/<order>/<case>/<arm>`. They are stable but remain
non-executable until authorization and IFG approval.

| Order | Case | Arm | Run ID |
|---:|---|---|---|
| 1 | `C01` | `off` | `01ba9d4d-7a63-59b1-a938-439a465c60de` |
| 2 | `C02` | `auto` | `ddb4ebd2-3a98-567e-bb61-34ff0a347398` |
| 3 | `C03` | `off` | `54879f6c-bbab-5822-8a95-60bd451b48b6` |
| 4 | `C04` | `auto` | `a052752c-8801-51e6-a483-5df90a01658c` |
| 5 | `C05` | `off` | `9b66141f-8d23-53af-b1ee-f8a0ead4ff4e` |
| 6 | `C06` | `auto` | `ad207b76-51a8-5fcd-8ec7-f93f13fdc27b` |
| 7 | `C07` | `off` | `98a6e7c3-732d-5da5-a029-fa4a3535770b` |
| 8 | `C08` | `auto` | `69fec385-090e-5fc4-b205-c876eafc36b6` |
| 9 | `C08` | `off` | `058add42-9261-57ac-b267-4e11ef918d97` |
| 10 | `C07` | `auto` | `3a42e235-8d07-5f49-b527-9c942dca765a` |
| 11 | `C06` | `off` | `01b9f7a2-dd44-56af-9f49-8d0a7cf4a80c` |
| 12 | `C05` | `auto` | `9e205b7c-f4d0-5fed-b609-eed5c54e57cd` |
| 13 | `C04` | `off` | `d3df02a7-7004-5366-911f-1a130fbc10eb` |
| 14 | `C03` | `auto` | `09f238b7-4140-5207-a0c5-1ff2e24ec375` |
| 15 | `C02` | `off` | `1e743fa4-7359-5972-9473-56daff31f86a` |
| 16 | `C01` | `auto` | `e6b775d0-a31d-50d6-87b3-36d6c824c472` |

The order alternates arms, reverses case order in the second half, and gives
each case one `off` and one `auto` run. A terminated or invalid run consumes
its ID and is never rerun or replaced.

## 6. Provider, Budget, And Database Gates

The gate order is fixed:

1. verify official request-ledger capability;
2. select Provider/model and freeze >=64k context, offline tokenizer, and price snapshot;
3. calibrate workloads and complete fake-only rehearsal;
4. derive the worst-case cost envelope;
5. prove the dedicated Provider hard limit;
6. obtain the six-field user authorization;
7. obtain Codex IFG approval.

The official ledger must expose request ID/time, actual model, status,
input/output/cache-read/cache-write/reasoning usage, and charge status, with
exact Provider-request-ID to local-dispatch-ID correlation. Estimates,
Langfuse, fuzzy time windows, and partial pagination fail the gate.

`pilot-authorization-v1.json` must fail closed unless all six authorization
fields are present and mutually consistent:

1. exact `budget_authorization_id`;
2. dedicated Provider project/account scope;
3. exact model set;
4. exactly 16 run IDs;
5. cumulative hard cap equal to the frozen derived authorization cap;
6. explicit validity interval.

The price snapshot and request envelope must cover every staged task, maximum
output, cache semantics, authorized retry/fallback, and authorized L2/L3 call.
The only valid formula is:

```text
authorized_cap_cny = ceil_to_cent(worst_case_cost_cny * 1.20)
authorized_cap_cny <= 60.00
```

A Provider/model combination whose derived cap exceeds 60 CNY remains BLOCK.
The workload, fixed denominator, and model may not be shortened or swapped to
force it below the cap.

No credential value may appear in any fixture or report. Provider project and
model identifiers must be opaque public identifiers or hashes sufficient for
review, never API keys.

`provider-hard-limit-proof-v1.json` must bind the authorization ID to:

- official Provider evidence artifacts and their SHA-256 hashes;
- hard rejection behavior, not a warning or retrospective billing threshold;
- dedicated traffic isolation and the verified observation time;
- native currency, hard cap, frozen exchange-rate source/time/hash, and the
  derived CNY cap (which must be no greater than `authorized_cap_cny` and may
  not be rounded upward);
- the exact credential/project/model scope used by every dispatch lane;
- proof that an over-limit request is rejected without charging a Pilot run.

The actual over-limit proof must come from a Provider-supported zero-charge
mechanism, official sandbox, or pre-existing official evidence. A paid probe
requires separate authorization and is not permitted by this plan.

Every formal run has a fixed external state root:

```text
/Users/zjhmacair/projects/ToFu-task-003-pilot-state/<run_id>
  data/tofu.db
```

`preflight` requires all 16 realpaths to be distinct and absent. `execute`
atomically reserves the run ID/state root and rejects any DB, WAL, SHM,
evidence, or consumption residue. Before importing `lib.database`, the child
process receives `TOFU_DATA_DIR`, `TOFU_DB_PATH`, `TOFU_DB_BACKEND=sqlite`, and
`TOFU_REQUIRE_PG=0`. After initialization and before task 1, the actual backend
and `DB_PATH` must match the manifest exactly and `conversations`,
`task_results`, and `transcript_archive` must each have zero rows. Formal state
is retained through Closure; rehearsal uses temporary roots only.

## 7. Fake Dispatch Matrix

The matrix must execute real dispatch/orchestration seams with fake transports;
it must not duplicate their selection logic in the test. It must record every
attempt as `(lane, thread, provider_scope, model, slot, attempt, outcome)` and
fail closed on an unclassified call.

Required lanes:

1. main streaming dispatch (`dispatch_stream` -> `stream_chat`);
2. non-stream dispatch (`dispatch_chat` -> `chat`);
3. same-slot transport retry;
4. dispatcher slot retry/rotation;
5. explicit model fallback;
6. floor-retry byte-identical resend, or a frozen disabled state with an
   assertion that it cannot dispatch;
7. L2 summary `cheap` -> `text` fallback;
8. L3 reactive compaction -> L2 summary -> main retry;
9. advanced summary, either disabled with `advanced_steps=[]` and a no-call
   assertion or fully included in the authorized scope;
10. optional/background model paths: memory prefetch reranker, profile
    consolidation, and project summary must each be proven disabled by frozen
    configuration or included in the same process-wide Provider/model scope.

Provider pinning is thread-local and is not sufficient evidence for daemon or
background threads. The eventual Pilot process must load a dedicated Provider
configuration that exposes only the authorized project and exact model set, or
provide an equivalent process-wide fail-closed boundary. Tests must prove the
boundary from a fresh thread.

The initial Pilot config should freeze `memoryEnabled=false`,
`preferencesEnabled=false`, and `compaction.advanced_steps=[]`. Project summary
and any other async dispatch must be independently tested; do not assume the
main task's Provider pin propagates.

## 8. Blind Review Contract

The rubric must freeze:

- anonymous pair IDs unrelated to arm or execution order;
- objective acceptance and safety results as separate inputs;
- quality labels exactly `better`, `equivalent`, or `worse`;
- dimensions for correctness, completeness, constraint retention, evidence
  quality, and unnecessary churn;
- deterministic tie handling and a required rationale;
- a material-generation check that rejects any arm, Token, cost, Context event,
  Provider, model, trace, run-order, or worktree-path leak.

`ValidSaving` is computed only after the blind label is frozen, and only when
objective acceptance and safety both pass and `auto` is `better` or
`equivalent`. `ValidTokenSaving` for `C01/C02/C03/C06` additionally requires a
valid 32k-48k single-request exposure, `auto=ACTIVE` at measurement, at least
three checkpoint opportunities, an APPLIED checkpoint no later than the
measurement task, and at least two completed later tasks.

Result states are frozen as follows:

- shadow below 32k: `INCONCLUSIVE_INSUFFICIENT_CONTEXT`;
- shadow above 48k or generator/hash/counter drift: `INVALID_WORKLOAD_DRIFT`;
- no APPLIED checkpoint: `VALID_NO_CHECKPOINT`, valid run but no saving;
- checkpoint too late or fewer than two later tasks:
  `INCONCLUSIVE_LATE_CHECKPOINT`;
- C08 emits only `NEGATIVE_CONTROL_PASS` and never enters saving aggregates.

All states consume their run IDs and may not be rerun.

## 9. Readiness Verification

All commands must run with external Provider/model network blocked and counted.
At minimum:

```bash
PY=/Users/zjhmacair/projects/.venvs/tofu-task-002-cp002c/bin/python
PYTHONPATH="$PWD" _TOFU_ENV_REEXEC=1 "$PY" -m pytest \
  tests/agentic_context/test_pilot_runbook.py -q

PYTHONPATH="$PWD" _TOFU_ENV_REEXEC=1 "$PY" -m pytest \
  tests/agentic_context -q

PYTHONPATH="$PWD" _TOFU_ENV_REEXEC=1 "$PY" -m pytest \
  tests/test_cache_prefix_byte_identity.py tests/test_cache_replay.py -q
```

The off-byte lane must run alone, with no other pytest process:

```bash
PYTHONPATH="$PWD" _TOFU_ENV_REEXEC=1 "$PY" -m pytest \
  tests/agentic_context/test_off_byte_baseline.py::test_off_byte_identity_with_context_and_langfuse_flags -q
```

The mutation Red set must reject missing profiles, bool-as-int token fields,
cumulative-token substitution, generator/task/hash/counter drift, off input
outside the band or >10% from shadow, inactive auto, fewer than three
opportunities, no/late checkpoint mislabeled as saving, raw shadow persistence,
pre-v5 IDs, missing prices, wrong 20% arithmetic, cap >60, and hard-limit/auth
mismatch.

Also run `py_compile`, duplicate-key and hash checks across the 26 frozen JSON
surfaces (fixtures plus embedded JSON documents),
`git diff --check`, an exact allowlist comparison, credential/privacy scans,
one code review, and one security review. Record actual collected/passed/
failed/skipped counts, exit codes, network classes, cost, and file SHA-256.

## 10. Gate Status And Next Transition

Current verdict: `BLOCK` for TASK-003 IFG because the following do not yet
exist as verified live evidence:

- selected Provider/model and frozen >=64k context/tokenizer/price evidence;
- calibrated 32k-48k workloads, block counts, generated corpus/shadow hashes,
  and fake rehearsal evidence;
- a machine-recomputed worst-case cost envelope and <=60 CNY derived cap;
- a dedicated Provider project/account with process-wide model isolation;
- an official request ledger with exact per-request correlation;
- official hard-limit rejection proof and currency conversion evidence;
- a user authorization that explicitly binds all six fields to the candidate
  authorization ID and hard-limit proof hash.

The current zero-paid work may modify only the eight-file readiness allowlist.
Commit, push, Provider configuration, credentials, hard-limit changes, service
startup, IFG approval, worktree creation, and paid execution each require their
own explicit authorization. Only a later IFG `APPROVE` permits creation of the
16 Pilot worktrees and formal state roots.
