# TASK-003 Zero-Paid Readiness Plan

> Prepared: 2026-08-03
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

The readiness commit may add tests, fixtures, and reports only. Its production
tree must remain byte-identical to the production-code baseline.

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

The candidate authorization ID is:

`9e558efb-c963-45f9-abb0-87a808d7e8c5`

It is only a locally generated correlation ID. It is not a paid authorization
and does not permit a Provider call.

## 3. Proposed Exact Readiness Edit Allowlist

Reasonix may propose changes only to these exact paths during the zero-paid
readiness implementation:

1. `tests/agentic_context/test_pilot_runbook.py`
2. `tests/agentic_context/fixtures/pilot-manifest-v1.json`
3. `tests/agentic_context/fixtures/pilot-authorization-v1.json`
4. `tests/agentic_context/fixtures/provider-hard-limit-proof-v1.json`
5. `tests/agentic_context/fixtures/fake-dispatch-matrix-v1.json`
6. `tests/agentic_context/fixtures/pilot-blind-review-rubric-v1.json`
7. `docs/TASK-003_READINESS_REPORT.md`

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

## 4. Frozen Case Classes

The manifest must contain exactly these eight case IDs. Reasonix must replace
every `PENDING` input hash, command, and artifact path with canonical values
before the package can be submitted for IFG.

| Case | Class | Objective acceptance | Expected Context behavior |
|---|---|---|---|
| `C01` | Long read-only repository audit | Frozen findings schema and source citations validate | `auto` may checkpoint; no file diff |
| `C02` | Multi-round search/read tool-heavy trace | Frozen query answers and tool evidence validate | `auto` may checkpoint without losing tool pairs |
| `C03` | Multi-file Red-Green bug repair | Seeded failing test becomes green; exact case paths only | `auto` preserves goal and failing evidence |
| `C04` | Failure, transport retry, and model fallback diagnosis | Frozen diagnosis identifies injected failure chain | All in-run retries remain one run and are accounted |
| `C05` | Cross-task rehydrate in one conversation | Second task restores only the APPLIED receipt scope | `auto` rehydrates; `off` does not expose Context tools |
| `C06` | Pinned constraints under context pressure | Every frozen constraint survives verbatim | No checkpoint may archive pinned content |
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

## 5. Frozen Run IDs And Order

Run IDs are UUIDv5 values derived from the candidate authorization ID and the
literal tuple `TASK-003/<order>/<case>/<arm>`. They are stable but remain
non-executable until authorization and IFG approval.

| Order | Case | Arm | Run ID |
|---:|---|---|---|
| 1 | `C01` | `off` | `8080ef41-440f-5277-a410-f1f90ad6354d` |
| 2 | `C02` | `auto` | `e60e4c56-2819-5087-9f20-69c3cfe12c3f` |
| 3 | `C03` | `off` | `843905d8-2ca5-59ef-9cbc-1d82f40f0d4e` |
| 4 | `C04` | `auto` | `a663a23e-46ea-5937-849c-003b84734dda` |
| 5 | `C05` | `off` | `0bf6cdb8-0c30-5369-b643-37aa4a08d5ad` |
| 6 | `C06` | `auto` | `21ebf9dc-d46e-5c4a-9e3a-7fad681d3fa7` |
| 7 | `C07` | `off` | `b6f36e77-2886-5942-b952-7ea7ce264d21` |
| 8 | `C08` | `auto` | `68f1550d-6b4a-57a1-8b55-7722fb8c62a6` |
| 9 | `C08` | `off` | `5e134942-26f4-51b1-bca4-4c298a02fbf9` |
| 10 | `C07` | `auto` | `e33bdf52-e2c7-5fbe-9b73-4ddf8dac67ba` |
| 11 | `C06` | `off` | `462e10f7-8050-5a46-9756-5566c3f16498` |
| 12 | `C05` | `auto` | `679df60a-0f15-508f-a3af-1f126fb5a8c4` |
| 13 | `C04` | `off` | `07697bd1-fc41-5966-a370-283a3090f2f1` |
| 14 | `C03` | `auto` | `0b40d78d-d3dd-57ed-bbac-679b4b72f7b7` |
| 15 | `C02` | `off` | `1d420dcd-d815-5613-9ce4-142e3757337d` |
| 16 | `C01` | `auto` | `4c728309-a1aa-5075-9d18-9f9645caf5c9` |

The order alternates arms, reverses case order in the second half, and gives
each case one `off` and one `auto` run. A terminated or invalid run consumes
its ID and is never rerun or replaced.

## 6. Authorization And Hard-Limit Contract

`pilot-authorization-v1.json` must fail closed unless all six authorization
fields are present and mutually consistent:

1. exact `budget_authorization_id`;
2. dedicated Provider project/account scope;
3. exact model set;
4. exactly 16 run IDs;
5. cumulative hard cap not above 30 CNY;
6. explicit validity interval.

No credential value may appear in any fixture or report. Provider project and
model identifiers must be opaque public identifiers or hashes sufficient for
review, never API keys.

`provider-hard-limit-proof-v1.json` must bind the authorization ID to:

- official Provider evidence artifacts and their SHA-256 hashes;
- hard rejection behavior, not a warning or retrospective billing threshold;
- dedicated traffic isolation and the verified observation time;
- native currency, hard cap, frozen exchange-rate source/time/hash, and the
  derived CNY cap (which must be `<= 30`);
- the exact credential/project/model scope used by every dispatch lane;
- proof that an over-limit request is rejected without charging a Pilot run.

The actual over-limit proof must come from a Provider-supported zero-charge
mechanism, official sandbox, or pre-existing official evidence. A paid probe
requires separate authorization and is not permitted by this plan.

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
`equivalent`.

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

Also run `py_compile`, JSON parsing for every new fixture,
`git diff --check`, an exact allowlist comparison, credential/privacy scans,
one code review, and one security review. Record actual collected/passed/
failed/skipped counts, exit codes, network classes, cost, and file SHA-256.

## 10. Gate Status And Next Transition

Current verdict: `BLOCK` for TASK-003 IFG because the following do not yet
exist as verified live evidence:

- canonical case inputs and their hashes;
- completed readiness tests/fixtures and fake-dispatch traces;
- a dedicated Provider project/account with process-wide model isolation;
- official hard-limit rejection proof and currency conversion evidence;
- a user authorization that explicitly binds all six fields to the candidate
  authorization ID and hard-limit proof hash.

Reasonix may implement only the zero-paid readiness allowlist. Codex will then
run the free matrix, review the final diff, commit/push the readiness candidate,
and independently decide the TASK-003 IFG. Only an IFG `APPROVE` permits
creation of the 16 Pilot worktrees.
