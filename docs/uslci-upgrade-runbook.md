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
lastReviewedAt: 2026-12-05
lastReviewedCommit: 57025906becf068db70231fcc2b747d375e71c58
lastReviewedNote: "Foundry #345: established USLCI v1.2026-09.0 + US Electricity Baseline upgrade and read-only fusion quality assessment runbook; strictly CLI-only for writes/deletes with zero SQL-lane exception."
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

This runbook governs task `uslci-upgrade-20261205` (`tiangong-lca/foundry#345`).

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
