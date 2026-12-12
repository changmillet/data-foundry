---
title: Foundry Delivery And Review History Archive
docType: reference
scope: repo
status: historical
authoritative: false
owner: tiangong-lca-data-foundry
language: en
whenToUse:
  - when looking up historical Issue/PR/Wave rationale, baseline metrics, or prior CI timing-refresh provenance migrated out of active contracts
whenToUpdate:
  - when archiving completed historical delivery narratives or superseded baseline measurements from active contracts
checkPaths:
  - docs/archive/delivery-review-history.md
lastReviewedAt: 2026-11-27
lastReviewedCommit: 921ac4898dc62873e5abf84e6435aa32ce907bff
lastReviewedNote: "R4.5: created historical delivery-review archive and migrated historical Issue/PR/Wave narratives and superseded baseline logs out of active state-of-the-world contracts."
related:
  - AGENTS.md
  - README.md
  - WORKFLOW.md
  - docs/architecture.md
  - docs/orchestration-module-contract.md
  - docs/foundry-ai-navigation.md
  - docs/package-distribution-contract.md
  - test/README.md
---

# Foundry Delivery And Review History Archive

> This document is **historical reference material (`status: historical`, `authoritative: false`)**. Current executable contracts, module budgets, commands, and navigation live in the active documents: `AGENTS.md`, `README.md`, `WORKFLOW.md`, `docs/architecture.md`, `docs/orchestration-module-contract.md`, `docs/foundry-ai-navigation.md`, `docs/package-distribution-contract.md`, `docs/public-runtime-contract.md`, and `test/README.md`.

## 1. Orchestration Decomposition Baseline And Real-Run Evidence (Issues #70–#83)

### Initial five-owner baseline (Issue #70)

Issue #70 started from five high-level orchestration owners totaling 16,680 lines:

| Command owner                       | Initial lines |                     Target |
| ----------------------------------- | ------------: | -------------------------: |
| `library-scope-workflow.ts`         |         2,810 |                     <= 500 |
| `bafu-leaf-classification-tasks.ts` |         2,343 |                     <= 500 |
| `bafu-auto-authoring.ts`            |         3,028 |                     <= 500 |
| `bafu-process-scope-e2e.ts`         |         2,204 |                     <= 500 |
| `bafu-batch-import-run.ts`          |         6,295 | <= 500 after CLI migration |

During Issue #70, `src/commands/bafu-batch-import-run.ts` was reduced to a 5-line facade over a 1,649–1,700-line `bafu-batch-command-runtime.ts` composition root, and CLI batch/receipt subpaths (`@tiangong-lca/cli/batch`, `@tiangong-lca/cli/auth-identity-receipt`) were first adopted on CLI 0.1.3 while removing 367 lines of duplicated local CommandSpec code.

### Historical ignored-runtime audit observations

An audit of local ignored runtime state (excluding credentials, receipt bodies, and data payloads) recorded approximately 252 GiB of historical state, including ~173 GiB of Worldsteel batch/pilot copies. One USLCI run produced 10,830 checkpoints across 1,358 scopes over six resume rounds (up to 50 snapshots per scope); of 75,400 historical artifact locators, 326 survived scratch cleanup. Identity preflight consumed ~39.4 cumulative hours, and one outage produced 129 retryable finalize timeouts that later cleared. These counts shaped the sanitized fixtures for 1,358-scope outage transitions and 34 Worldsteel pilot + 6×1,358 USLCI control-blob deduplication.

### Historical Issue #74–#83 milestones

- **Issue #74**: Replaced raw-argv / fake-parallel execution in `dataset-process-scope-run` with artifact-bound `tiangong-foundry.command-spec.v1` and locked `@tiangong-lca/cli/batch` execution.
- **Issue #75**: Bound batch/process/flow resume authority to exact source/shared bytes, options, stage/CommandSpec policy, CLI package identity, and compact single-row incomplete-mutation state.
- **Issue #76**: Added SHA-256 immutable control-artifact retention, self-hashed receipts, hardlink/copy fallback, post-prune verification, and symlink-safe scratch pruning before verified-scope cleanup.
- **Issue #77**: Closed exact-name product-flow reuse bypass in `identity-equivalence.ts` so physical non-equivalence conflicts cannot be overridden by exact normalized name matches.
- **Issue #78**: Replaced lossy object coercion with lossless JSON cloning in `canonical-description.ts` across library decision apply, identity apply, reference rewrites, and BAFU carry-forward.
- **Issue #79**: Added closure-wide manual-review reporting (`category-map-report.ts`) returning `completed_with_manual_review` and nonzero exit whenever any emitted manual-review artifact is non-empty.
- **Issue #80**: Unified post-finalize recovery command dispatch and projection in `runProjectedArgvStage` (`post-finalize-recovery.ts`) so reported `{ executable, argv, display }` always matches exact execution.
- **Issue #81**: Shared structured `23505` same-id/version lost-success recovery classification (`same-identity-commit-recovery.ts`) across process and batch handoffs with readback-only resolution and zero replay.
- **Issue #82**: Toolchain-only package-manager compatibility alignment across `package.json`, `pnpm-lock.yaml`, and four-platform CI.
- **Issue #83**: Eliminated location-queue TOCTOU by binding `{ path, bytes, sha256 }` once in `location-task-queue.ts` and verifying before apply.

## 2. Historical Wave Rollout And CLI/Package Adoption Notes (W03–W10, Foundry #206–#298)

### Phased W03–W10 rollout summary

- **W03**: Task authorization (`docs/task-authorization-contract.md`, `src/lib/task-authorization.ts`) separated immutable task grants from declarative import profiles.
- **W04**: Explicit workspace runtime context, all-64 internal stage command disposition (`foundry-runtime-command-policy.ts`), exact CLI/TIDAS qualification, and derived execution admission.
- **W05**: Hierarchical public facade (`src/runtime-entry.ts`, `src/foundry-facade.ts`), deterministic request/revision store, strict operation envelopes, and read-only migration inventory.
- **W06**: Source-free installable `@tiangong-lca/foundry` npm candidate (`package-dist/`, `package-stage/`, `foundry-package-descriptor.json`) and installed-consumer qualification suite.
- **W08**: Four-platform release preparation, component aggregation, bootstrap lock, provenance signing, and Trusted Publishing workflow.
- **W10**: Explicit workspace migration transfer planning, staging, current-owner task adoption, v2 activation, and separate runtime read/write selection.

### Historical CLI adoption & release provenance notes

- **Foundry #215**: Adopted CLI `0.1.23` in source while retaining package version `0.1.13` (published `0.1.13` bundled CLI `0.1.22`); `#210` added terminal decision-recap test characterization.
- **CLI 0.1.27 source adoption**: Kept Foundry package version at `0.1.15` while published `0.1.15` retained CLI `0.1.24`, requiring a separate version-only release and four-platform publication before deployment adoption.
- **Current source baseline**: Pins `@tiangong-lca/cli@0.4.6` in `package.json` and `specs/release/runtime-inputs.json`, with retained compatibility predicates centralized in `src/lib/cli-compatibility-capabilities.ts` (`0.1.22`/`0.1.27`/`0.1.28` and `0.4.6`).

### Historical CI Windows/macOS shard-timing refresh provenance

- **Foundry #206**: Refreshed heavy Windows scenario weights from run `36003098891` (plus original run `34520209609` job `103015642293` and repair-successor run `35993959632`) across 368 test files.
- **Foundry #223**: Split preparation regressions into 10 registered-source cases and 14 installed managed cases locked by `unit/foundry-preparation-layout.test.mts`.
- **Foundry #252**: Retained 371 Windows timings from run `38849795312` and refreshed 379 file timings from run `38855272872` (414 measured files total, including the 1,167.642s quality-review suite and 5 unmeasured local helper/lint suites).
- **Foundry #260**: Refreshed 414 unchanged-source Windows timings from run `39011872241` attempts 1–2 and moved Windows CI to 10 shards under the `estimatedWallSeconds * 1.2 + 90 < 2400` planning allowance.
- **Foundry #296**: Added optional diagnostic-only `host_observation` (`tiangong-foundry.ci-test-host.v1`) on hosted Windows shard receipts.
- **Foundry #298**: Added exclusive Windows retained-suite scheduling backed by 441 whole-file observations from run `44603639659` (`ab115d56455377cd211b20653d47b0c8b09f3d5d`) in `specs/ci/windows-test-observations.json`, plus macOS 8-shard / Windows 10-shard splits informed by runs `43840188788`, `43858349736`, and `43852924546`.

## 3. Systematic Refactoring Convergence (R0–R4)

- **R0 + R1**: Established the repo-wide 800-line default budget in `specs/module-budgets.json`, split repository build/CI/release tooling into `devops/{build,ci,release}/` (`0` `src/ -> devops/` imports), and converged the developer CLI (`src/dev-cli.ts`) to 15 flat diagnostic/offline-planner commands plus hierarchical `workspace`/`task` routing while keeping all 64 internal workflow stages intact in `src/lib/foundry-runtime-command-policy.ts`.
- **R2**: Eliminated the 3-module `import-curation/internal` authoring SCC (`allowed_cycles: []`), decomposed `src/foundry-facade.ts` (`<= 500` LOC) and the five >1,200-line command/finalize owners (`authoring-plan`, `bundle-sample-rows`, `incremental-change-set`, `topology-convergence`, `post-authoring`).
- **R3**: Retired 41 completed historical JS-to-TS migration scaffolding tests, added stat-guarded immutable digest caching and fast local test scripts (`test:fast`, `test:smoke:public`), introduced `test/unit/type-safety-ratchet.test.mts`, `src/lib/ajv2020-factory.ts`, and `src/lib/cli-compatibility-capabilities.ts`, and eliminated `as unknown as` casts across boundary owners.
- **R4**: Reduced `as never` and `as unknown as` casts to `0` across all `src/**/*.ts`, decomposed `bafu-batch-command-runtime.ts` (`1,702 -> <= 650` LOC) into generic `library-batch-*` strategy/helper/stage/reporting modules, decomposed all remaining debt-ceiling files (`24 -> 0`, `"debt_ceiling_lines": {}`), archived historical narratives here, and replaced blanket `src/**` Docpact triggers with domain-scoped rules.

## Platform-specific CI timing refresh (2026-12-12)

Foundry #380, coordinated by [workspace #2468](https://github.com/tiangong-lca/workspace/issues/2468), now limits the timing refresh to Linux. The original macOS planner and Windows planner/exclusive suites are retained. All platform inventories, process isolation, concurrency, two-macOS/16-other runner admission caps, 40-minute job limits and complete qualification gates remain unchanged.

The first single-sample policy at `7b46af3d` replayed reference run [48706465820](https://github.com/tiangong-lca/foundry/actions/runs/48706465820) and projected 20.9%/19.8%/27.3% shorter macOS/Linux x64/Linux ARM64 critical shards. Those were training-set projections, not measured improvements. Actual candidate run [48923835537](https://github.com/tiangong-lca/foundry/actions/runs/48923835537) had effectively unchanged first-shard-start to last-shard-completion span: **2,437 → 2,439 seconds**. The native Windows qualification tail separately increased from about 285 to 510 seconds. Its change is outside the test partition policy. The first profile's claimed macOS 40→34-minute two-wave envelope is withdrawn.

`specs/ci/native-test-observations.json` v2 retains only the two Linux timing vectors from those runs, their exact executed merge sources (`c35c9aa6857b412e720516a896d2bcb420d953a8` and `6d589d6bcb8017926ad4551247ad57157cd22793`), source trees, artifact identities/event hashes, per-file seconds and normalized test source hashes. The candidate executed tree equals PR head `7b46af3d`; the head and executed merge SHA are distinct. Download each run's `foundry-test-shard-linux-*` artifacts, verify successful complete membership and `test_events_sha256`, and extract successful per-file `summary.duration_ms / 1000`. Tuple columns store one source hash and both Linux durations per file, avoiding repeated filename maps. `test-durations.json` binds the canonical parsed JSON digest. Malformed or incomplete configured evidence fails planning; changed/new files retain the existing fallback allowance.

The deterministic planner uses the earlier run's aggregate seconds over source-identical files as the normalization scale. It orders files by their worst normalized duration and selects the shard minimizing the worst resulting lexical worker queue across both scenarios (ties: accumulated risk, then shard index). The plan digest binds both raw scenarios, normalization and final membership. Exported wall estimates remain the maximum **raw** scenario estimate, not normalized seconds. No common observations means the original planner is used. Timing never qualifies another source or substitutes for successful receipts.

Two separate held-out timing vectors were not used for weights or placement. [48699065890](https://github.com/tiangong-lca/foundry/actions/runs/48699065890) and [48691318152](https://github.com/tiangong-lca/foundry/actions/runs/48691318152) each provide 398 test bodies proven identical by reference/current normalized hashes and the held-out Git trees. The [durable evaluation](../../specs/ci/native-scheduling-evaluation.json) retains those vectors, reference assignments, artifact facts and exact conditional calculations:

| Held-out run | Platform    | Original partition | Refined partition | Modeled reduction |
| ------------ | ----------- | -----------------: | ----------------: | ----------------: |
| 48699065890  | Linux x64   |          1,102.7 s |           939.3 s |             14.8% |
| 48691318152  | Linux x64   |            948.8 s |           919.4 s |              3.1% |
| 48699065890  | Linux ARM64 |            716.6 s |           629.0 s |             12.2% |
| 48691318152  | Linux ARM64 |            687.6 s |           613.4 s |             10.8% |

The same proposed policy worsened macOS on both held-out vectors (1,307→1,448 s and 1,427→1,534 s), so macOS was deliberately reverted. Its current 403-file plan is the original algorithm; small unit-file membership changes versus the historical 402-file run are not claimed as acceleration. Windows's complete 403-file plan is byte-equivalent to the reviewed prior PR plan. Per-file body hashes do not bind imported code or hardware. Fixed-vector replay holds timing values constant but retains their measured contention/host effects, so these remain conditional scheduling estimates. Fresh hosted source CI must observe actual critical paths, queue waits and full-run duration before any end-to-end speedup claim.

The production timing input increases from 138,119 to 166,820 bytes (+28,701; 20.8%). The separate evaluation input is not loaded by planning or included in the public package. Eight alternating warm full-plan loads over identical current test files on Node 24.19.0/macOS arm64 measured medians 85.11 ms before and 56.95 ms after; fewer active platforms and scoring each shard once offset the second scenario. This bounded local CPU observation is not a hosted CI timing result. No application/runtime/package behavior, release permission or publish retry is changed by this refinement.

[Failed npm run 48714009718](https://github.com/tiangong-lca/foundry/actions/runs/48714009718) ended with HTTP 404 approximately 204 seconds after publication/readback began. Its old log does not identify whether metadata, tarball or attestations failed; a more specific retrospective root cause is unproven. Read-only verification on 2026-12-12 independently verified `@tiangong-lca/foundry@0.1.22` against exact source `902b945fe5478786d55c4b1b65eb43019c500158`, including signed provenance and public tarball integrity. The same independent read-only check verified `0.1.21` against the canonical immutable tag source `e75eb72386bcc00440f31eb7e728c50f6bb793e7` (tarball SHA-256 `ba879e99e397ebfa2b5e569b306225b646ebdaf9142c53903bc8dcd5717ae6ec`). The new diagnostics distinguish those resource categories and include attempt/elapsed/wait/budget/outcome. The read-only verification command now uses the same four-minute retry policy as publisher readback. Integrity/provenance errors remain terminal, and no publisher invocation is retried. This session performed no publication or remote workflow rerun.

Local validation passed: 32 focused CI/release tests; the complete `pnpm prepush:gate` (11 toolchain checks, 1,593 unit/command tests, Golden comparison, surface audit, source/package builds and package verification, high-severity audit); and Docpact with no findings. Local validation used a task-only Git launcher to address pre-existing relative submodule worktree metadata without changing shared metadata. Hosted four-platform qualification and observed post-change timing remain pending a reviewed PR; no remote CI was started.
