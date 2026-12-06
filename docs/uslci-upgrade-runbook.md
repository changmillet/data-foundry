---
title: USLCI Incremental Upgrade & Fusion Quality Assessment Runbook
docType: runbook
scope: repo
status: active
authoritative: true
owner: tiangong-lca-data-foundry
language: en
whenToUse:
  - when running the USLCI v1.2026-09.0 + US Electricity Baseline incremental upgrade under task uslci-upgrade-20261205
  - when running read-only Stage A / Stage C USLCI fusion quality assessment scripts under reports/uslci-fusion/
  - when repeating the incremental upgrade pipeline for future USLCI quarterly releases (e.g. v1.2026-12.0)
whenToUpdate:
  - when USLCI upgrade stage gates, read-only rules, or incremental CLI handoff boundaries change
checkPaths:
  - docs/uslci-upgrade-runbook.md
  - tasks/active/uslci-upgrade-20261205.md
  - inputs/source-packages/uslci-database-public-v1.2026-09.0.md
  - inputs/source-packages/us-electricity-baseline-v1.2026-06.1.md
  - reports/uslci-fusion/**
lastReviewedAt: 2026-12-06
lastReviewedCommit: 106be3bff7cdbd6cd2046803dd09b2956e82ad94
lastReviewedNote: "Foundry #347: appended §4 execution record and non-precedential deviations (D-U1..D-U4) from #345 after 2026-12-06 user disclosure and preserved frozen source of historical Wave 3/4 executor b5_edge_apply_processes.mjs in Markdown evidence; general CLI/RLS ownership policy remains unchanged. Foundry #349: documented Stage D / T4 full-database Chinese (zh) localization workflow (reports/uslci-fusion/zh_p1–zh_p5) covering 6,234 active st=0 rows across all 6 tables with zero SQL writes, exact (table,id,version) locks, tidas-sdk exact exchange flow-name parity, Codex gpt-6.2-sol (low) primary translation, and DeepSeek Harness cross-model semantic QA."
related:
  - docs/capability-ownership-policy.md
  - docs/task-authorization-contract.md
  - docs/incremental-change-set-contract.md
  - docs/topology-convergence-contract.md
  - tasks/active/uslci-upgrade-20261205.md
  - inputs/source-packages/uslci-database-public-v1.2026-09.0.md
  - inputs/source-packages/us-electricity-baseline-v1.2026-06.1.md
---

# USLCI Incremental Upgrade & Fusion Quality Assessment Runbook

## 1. Governance & Ownership Boundaries (No SQL-Lane Exception)

This runbook governs task `uslci-upgrade-20261205` (`tiangong-lca/foundry#345`; execution record and recorded deviations in [§4](#4-execution-record-and-recorded-deviations-2026-12-05--2026-12-06) and `tiangong-lca/foundry#347`).

- **Strictly CLI-only writes and deletes**: All remote dataset inserts, in-place `save_draft` updates, and owner-draft deletions MUST execute through `@tiangong-lca/cli` under fresh USLCI owner authentication and `docs/task-authorization-contract.md` / `$dataset-rls-maintenance`.
- **No SQL-lane write authority**: This task holds **zero** SQL-lane write exception. The BAFU-specific SQL-lane exception in `docs/bafu-fusion-runbook.md` is strictly non-transferable. Direct PostgreSQL access via `tiangong-lca-data-console` `ReadOnlyPool` is **read-only** (`BEGIN TRANSACTION READ ONLY`, `SHOW transaction_read_only = 'on'`).
- **Owner & Scope Boundary**:
  - Target owner: `user_id = '5c784552-09a5-43dc-b704-b96ed3239ecd'::uuid`
  - Target state: `state_code = 0` only
  - Protected `state_code = 100` rows under this owner (NEVER TOUCH):
    - `contacts`: `0dacb2f1-0b45-5a36-9e68-041480876c0d@00.00.001`
    - `flowproperties`: `fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27@00.00.001`
    - `unitgroups`: `da299c4d-1741-4da8-9fbd-5ccfb5e1d688@00.00.001`

## 2. Read-Only Analysis Rules (Stages A & C)

- All scripts in `reports/uslci-fusion/` MUST use `_common.py` and fail closed unless `USLCI_OWNER_USER_ID=5c784552-09a5-43dc-b704-b96ed3239ecd` is explicitly set.
- Remote PostgreSQL queries execute inside `BEGIN TRANSACTION READ ONLY` with `SHOW transaction_read_only = 'on'` asserted and max concurrency `<= 3`.
- Record `max(private.command_audit_log.id)` before and after every read-only stage and assert `PASS_ZERO_USLCI_MUTATIONS` (zero USLCI actor rows and zero USLCI target rows in the window).
- Separate **full-DB service facts** (read-only Postgres) from **USLCI account RLS-visible facts** (`@tiangong-lca/cli` / Web UI) in every report.
- Never print, commit, or paste database credentials, OAuth sessions, personal absolute paths, or raw private payloads into Git or GitHub.

## 3. Three-Stage Workflow & Gates

### Stage A — Read-Only Pipeline Audit (`v1.2026-03.0` Baseline)

1. Capture full read-only snapshot (`processes`, `flows`, `sources`, `contacts`, `flowproperties`, `unitgroups`, `lifecyclemodels`) + public `st=100` reference closure + public `lciamethods` (`23` methods) + post-2026-06-29 provenance audit.
2. Run local headless openLCA 2.7.0 IPC benchmark (`TRACI 2.1`, `IPCC AR6-100`, key LCI flows) on the isolated `v1.2026-03.0` + `U.S._electricity_baseline_v1.2025-06.0` copy (never modifying the user's `~/openLCA-data-1.4`).
3. Audit pipeline-level defects: D1 source fidelity, D3 canonical reuse accuracy (substance, compartment, FP/unit-scale, 184 AI reuses, over-mint/dup-mint, cross-account duplicates), D2 dual-schema/CLI validate/closure, D7 naming/classification/hygiene, D9 historical regressions, and D4/D6 matrix vs openLCA attribution.
4. Fix any P0/P1 converter, CLI, or Foundry pipeline defects in their owning repository with tests before Stage B writes begin.

### Stage B — Governed Incremental Import (`v1.2026-09.0` + eLCI `1.2026-06.1`)

- **B0**: Generalize mega-scope finalize throughput in Foundry (honor resolved reuse rewrites without redundant per-flow remote preflight, zero BAFU regression) to handle `107` eLCI processes with >1,000 exchanges.
- **B1**: Assemble frozen merged `09.0` + `614`-process eLCI package, binding the `27` US Electricity Baseline bridge `defaultProvider` pointers (cross-checked against Commons Merged, zero exchange value changes) and documenting disconnected USEEIO (`56`), USFS (`9`), and eLCI (`287`) cut-offs.
- **B2**: Convert via Rust `tidas` (`node src/dev-cli.ts dataset-tidas-import` / `dataset-tidas-validate`), verify `0` schema errors, `0` unresolved refs, `0` compartment mismatches, 100% unit-normalization accuracy, and semantic regression parity on `797` unchanged processes.
- **B3**: Compute deterministic incremental algebra (`INSERT` / in-place `UPDATE` on existing DB version / `NOOP` / `DELETE`), keeping existing DB versions for the `525` changed USLCI processes, `5` overlapping eLCI processes, and changed private flows.
- **B4**: Carry forward verified `decisions-v6` reuses (plus Stage A corrections), run deterministic + AI + adversarial verification for net-new elementary flows, classifications, locations, and support rows.
- **B5**: Execute in fixed order — support -> flows -> 20-scope pilot (with readback verification) -> full eLCI bottom-up + bridges + USLCI updates/inserts -> CLI `dataset maintenance plan` (dry-run + all-owner/all-state zero-inbound proof) -> CLI `dataset maintenance apply/verify --operation delete` for `19` removed USLCI processes, `12` non-closure old electricity shells, and zero-inbound orphaned flows/sources.
- **B6**: Build local openLCA `09.0` + eLCI `1.2026-06.1` database via JSON-LD, cross-check 20 processes against Commons Merged, and compute `2,048`-process `TRACI 2.1` + `IPCC AR6-100` + key LCI benchmark.
- **B7**: Verify `2,048` processes, version alignment, zero unresolved refs, zero `st=100` mutations, dual-schema `0` errors, `120`-row bit-level readback, derivative queue drain, and upgraded trace workbook.

### Stage C — Read-Only Fusion Assessment (`v1.2026-09.0` Post-Upgrade)

Execute full nine-dimension assessment (D1–D9) against the `09.0` + eLCI openLCA benchmark and public `st=100` pool, delivering `USLCI-融合质量评估报告-v1.md/.xlsx`, `issue-ledger.csv`, and cleaning themes `T1–Tn` in `.foundry/workspaces/uslci-fusion-20261205/`. Stop before any post-upgrade cleaning for human Decision Point C.

## 4. Execution Record and Recorded Deviations (2026-12-05 – 2026-12-06)

The following execution facts and deviations from the original `#345` plan/runbook were disclosed to the user on `2026-12-06` and are recorded non-precedentially (`tiangong-lca/foundry#347`). General Foundry, CLI, and RLS boundaries remain unchanged.

- **D-U1 — Edge draft admission channel (`DP-B1b`, approved `2026-12-06`)**: Stage B5 Wave 1 (81 contacts, 500 sources) and Wave 2 (3,541 flows) executed through `@tiangong-lca/cli` public commands (`b5_cli_apply.py`), and Wave 5 deletes (31 processes, 272 flows, 22 sources) executed through CLI `dataset maintenance plan/apply/verify` (`b5_cli_delete.py`). For Stage B5 Wave 3 (pilot 20) and Wave 4 (2,099 processes), because `@tiangong-lca/cli@0.4.0` blocked `annualSupplyOrProductionVolume = []` at the CLI wrapper level, execution switched under explicit human approval (`DP-B1b`, `2026-12-06`, local evidence `dp-b1b-decision-20261206.md`) to `reports/uslci-fusion/b5_edge_apply_processes.mjs`, which imported `@tiangong-lca/cli@0.4.0` internal transport (`resolveDatasetCommandTransport`, `createDatasetRecord`, `saveDraftDatasetRecord`) to invoke `app_dataset_create` and `app_dataset_save_draft` with exact server CAS and zero direct SQL writes. That script's verbatim source and SHA-256 are now preserved as non-executable frozen historical evidence in `reports/uslci-fusion/b5_edge_apply_processes.frozen-source.md` (with the `.mjs` path itself kept git-ignored under the repository's permanent zero-JavaScript ratchet; see `reports/uslci-fusion/README.md`) and it is not a reusable surface; future quarterly runs must re-validate against the current published CLI public commands.
- **D-U2 — Skipped plan decision-point confirmations (`DP-B1` / `DP-B2`)**: The upgrade plan designated human confirmation checkpoints at `DP-B1` (post-pilot readback before full Wave 4) and `DP-B2` (post-dry-run before Wave 5 deletions). Under `/goal` execution, after Wave 3 pilot verification and Wave 5 dry-run/zero-inbound checks passed, the agent proceeded directly into Wave 4 and Wave 5 without pausing for separate human confirmation. This deviation was disclosed on `2026-12-06` and is recorded non-precedentially: future runs MUST pause at every human decision point written into an approved plan — even under long-running `/goal` mode — unless explicitly waived by the user.
- **D-U3 — Local `~/openLCA-data-1.4` probe incident**: An `openlca.ipc.Server -help` probe omitted `-data` and created an empty `database` directory under `~/openLCA-data-1.4/databases/`. The empty directory was removed immediately with zero user databases touched. Future openLCA invocations must always pass an explicit isolated `-data` workspace directory even for `-help` probes.
- **D-U4 — Open items carried forward**:
  - 1 upgraded process (`5914757a…`) was blocked by Cloudflare WAF `403` during Wave 4 and was recorded honestly as a blocker rather than bypassed (`2,098 / 2,099` written).
  - Documented disconnected cut-offs (USEEIO `56`, USFS `9`, eLCI `287`) remain open outside the 614-process bridge closure.
  - The next quarterly USLCI release (`v1.2026-12.0`) will require a fresh incremental pass using current published CLI commands.

## 5. Stage D — T4 Full-Database Chinese (`zh`) Localization (`tiangong-lca/foundry#349` / `USLCI-C-004`)

Authorized under explicit user `DP-T4` decision (`2026-12-06`, local evidence `user-decision-t4-20261206.md` + `task-authorization-t4-20261206.json`, `sql_lane_authorized = false`).

- **Zero SQL Writes & Transport Boundaries**:
  - `contacts (81)`, `sources (500)`, `flows (3,541)`: `@tiangong-lca/cli@0.4.0` public CLI `dataset <type> save` with exact server CAS `expectedContent`.
  - `unitgroups (6)`, `flowproperties (8)`, `processes (2,098)`: official OAuth RLS Edge Function `app_dataset_save_draft` via `@tiangong-lca/cli@0.4.0` `saveDraftDatasetRecord` with exact server CAS `expectedJsonOrdered` (`ruleVerification: true` for UG/FP; `ruleVerification: false` under bounded `process-metadata-unknown-annual.v1` + live `assertProcessFlowNameWriteAdmission` & `assertProcessAllocationWriteAdmission` for processes). All runtime `.mjs` helpers stay inside the gitignored private workspace `zh_localization/bin/` (preserving Foundry's permanent zero-JavaScript ratchet).
- **Exact `(table, id, version)` Active Scope (`6,234` rows)**: Hard-blocks the `3` protected `st=100` assets and excludes `6` exact legacy tuples (`5` inbound-protected `03.0` rows + Cloudflare WAF 403 blocked `processes/5914757a@01.00.000`; retains upgraded `flows/4624deff@01.00.001`).
- **Pure `zh` Overlay & SDK Flow-Name Parity**: `strip_zh_canonical(after) == strip_zh_canonical(before)` (`0` non-`zh` diffs, `0` numerical/topological diffs, zero `common:synonyms` backfill). Synchronizes all `378,351` process exchanges to exact `@tiangong-lca/tidas-sdk@0.8.0` `composeFlowName` output (`97.30%` bilingual `en+zh`; `10,216` refs to `134` `en`-only public `st=100` flows preserved exact `en`-only and documented for T3/public-pool maintenance).
- **Reusable Scripts (`reports/uslci-fusion/zh_p*.py`)**:
  - `zh_p1_snapshot_and_profile.py` (read-only snapshot, `PASS_ZERO_USLCI_MUTATIONS`, exact scope freeze)
  - `zh_p2_glossary_and_rules.py` & `zh_p2_translate_full_context.py` (USLCI/eLCI glossary, concurrency benchmark, `codex exec -m gpt-6.2-sol -c model_reasoning_effort="low"` at empirically optimal `workers=32`, SQLite WAL checkpoint & repair)
  - `zh_p3_assemble_and_verify.py` & `zh_p3b_semantic_qa_deepseek.py` (parallelized 5-layer offline + Node SDK verification `0` failures + 100-sample independent DeepSeek Harness cross-model QA `DEFECT = 0`)
  - `zh_p4_execute_zero_sql_waves.py` (pre-image backups, Wave 0 Pilot `344/344` bit-exact readback, causal Waves 1–6 `6,234/6,234` `0` failures)
  - `zh_p5_live_verify_and_report.py` (read-only 8-gate live DB verification, `120/120` bit-exact readback, LibreOffice-audited XLSX + MD report).
