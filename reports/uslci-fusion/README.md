# USLCI Incremental Upgrade & Fusion Quality Assessment (`reports/uslci-fusion`)

Read-only baseline/post-upgrade fusion quality assessment, local openLCA benchmarking, incremental candidate preparation, and CLI/Edge draft execution scripts for USLCI upgrade tasks (`tiangong-lca/foundry#345`, recorded deviations in `tiangong-lca/foundry#347`).

## Reading the evidence

Use a fresh offline workspace for each frozen input. Retain the source, public flow and method snapshots, and never reuse an earlier write authorization.

- Stage B4 checks the indoor air boundary in both directions, CAS and emission time horizon before direct, historical, deterministic and AI reuse. Regenerate B4 before B3. B3 rejects stale decision files, changed reference pools and conflicting AI approvals. Review unresolved candidates in `ef_ai_review_queue.jsonl`. Indoor status comes from the compartment, never the substance name. Explicit indoor sources retain indoor candidates. The matcher checks queued candidates before cache reuse. B3 applies the same guard to deterministic decisions and AI approvals.
- A generic air or water emission alone cannot establish a more specific release environment. Check explicit salinity or freshwater evidence for water flows. Reject marine versus fresh and urban versus non-urban conflicts before reuse, including in older review queues. These checks leave groundwater proxy decisions open.
- Product evidence takes precedence over industry hints. `flow_classification_review.md` and `flow_classification_decisions.json` retain resolved candidates and the full review roster. B3 checks the complete product and waste ID set and hashes the current source records again. A changed source or missing product evidence prevents whole-package materialization. A retained decision is a candidate only. Resolve uncertain products through the current classification task before preparing a new package.
- Stage C reports classification chain presence separately from the limited product review. Unassessed rows have no semantic verdict. IPCC, TRACI and CO2 comparisons have independent denominators and outlier counts. The legacy outlier list is IPCC only.
- For C-12, see [solver evidence](../_fusion_lib/README.md#solver-evidence). The score scope is the complete solved USLCI inventory per unit of reference flow. The openLCA demand scaling applies only to its benchmark sample. `--require-worker-parity` requires a successful comparison. `--fail-on-qa-redlines` rejects incomplete or failing checks.
- T4 reviews bind the six assembled files, pairing and deterministic sample. Rebuild the review if an input changes. The naturalness target of 4.5 and accuracy target of 4.6 are reported separately from the zero-defect gate. An incomplete sample cannot qualify.

## Interpreting D3 and D4

Use a new offline output directory for each frozen input. Preserve previous
assessments. Rerun C1 before C2 when an old assessment lacks the versioned
demand ledger. A historical top-25 table cannot reconstruct individual rows.

D3 resolves public and owner flows by ID and revision before counting elementary
exchanges. Method coverage records the presence of a factor on that revision and
direction, including zero factors. This count does not establish numerical
characterization or regional applicability. A missing denominator stays empty.

D4 lists each declared product input or waste output without a reference
exchange of the same flow revision in the selected inventory. The table keeps
private and public counts, signs, process versions and exchange IDs. Zero and
negative entries remain visible. Worker applies allocation, signed aggregation,
routing and provider checks separately. Compare the two sets on exact exchange
keys and record the Worker component boundary.

The source bucket uses the original process, the B2 trace and original flow
definition, with B3 parentage for split processes. The source ordinal and
openLCA internal ID have different meanings. A cutoff tag describes the raw
category. A bridge tag describes the process category. Neither proves an
external supplier should be added. Keep source conflicts, unverified origins
and missing types separate. For restricted offline comparisons, pass the
retained reference keys as `held_reference_flows` to `assess_exchanges` and
review `held_demands` separately. An excluded provider cannot become a newly
missing supplier merely because its process is absent from the input slice.

The Markdown preview groups the top 15 flow revisions and source buckets.
Workbook sheet 03 lists every unmatched exchange. Inspect both the JSON details
and counts before attributing any discrepancy or proposing changes.

## Script Inventory

### Shared Utilities

- `_common.py`: Shared read-only DB connection helpers, workspace path resolution, owner fail-closed assertions, and audit-window guards.

### Stage A — Baseline Audit (`v1.2026-03.0`)

- `a1_baseline_and_snapshot.py`: Read-only live catalog check, full USLCI owner-draft snapshot, public `st=100` reference closure, and provenance audit.
- `a2_olca_benchmark.py`: Resumable local headless openLCA 2.7 IPC batch LCIA (`TRACI 2.1`, `IPCC AR6-100`) and key LCI benchmark runner (reused in Stage B6).
- `a3_audit_pipeline_defects.py`: Comprehensive offline pipeline defect audit (`D1`–`D9` baseline) on USLCI `v1.2026-03.0`.
- `a7_matrix_vs_olca.py`: Layered counterfactual matrix vs. openLCA parity and defect-attribution analyzer (reusable for Stage C `D4`/`D5`/`D6`).
- `a9_build_stage_a_report.py`: Consolidated Stage A pipeline audit report generator.

### Stage B — Incremental Upgrade (`v1.2026-09.0` + eLCI `1.2026-06.1`)

- `b1_merge_source_09_elci.py`: Assembles the frozen, reference-closed merged openLCA JSON-LD package combining USLCI `v1.2026-09.0` and the 614-process US Electricity Baseline closure.
- `b3_b4_materialize_candidates.py`: Materializes upgraded candidates, incremental delta ledger (`INSERT` / in-place `UPDATE` / `NOOP` / `DELETE`), and topology fixes.
- `b4_elementary_flow_resolver.py`: Deterministic elementary flow resolver plus GHG, dimension, and medium guards.
- `b4_ai_ef_matcher.py`: Multi-engine AI matching and adversarial verification harness for ambiguous elementary flows.
- `b4_classification_and_location.py`: Deterministic ISIC Rev.5, CPC 2.1, ILCD location, and support convergence decisions.
- `b4_verify_candidates_offline.py`: Fail-closed offline pre-write verification gate (dual TIDAS schemas, reference closure, matrix readiness).
- `b5_prepare_auth_and_pilot.py`: Generates fresh `<= 24h` task-authorization grant metadata and selects the 20-process pilot scope.
- `b5_patch_18_public_flow_collisions.py`: Pre-Wave-3 patch converging 18 public `st=100` flow UUID collisions to direct public reuse.
- `b5_patch_processes_unknown_annual_and_refyear.py`: Pre-Wave-3 patch applying honest `process-metadata-unknown-annual.v1` normalization and fixing 55 sentinel reference years.
- `b5_cli_apply.py`: Phased, resumable CLI remote write executor (zero SQL writes; executed Wave 1 support rows and Wave 2 flows).
- `b5_edge_apply_processes.frozen-source.md`: Frozen audit evidence containing the verbatim source and SHA-256 (`19c74a0d593a86a7a0f69f71c200567d6498b08da92f01fa072236ed986416f2`) of the historical Wave 3 (pilot 20) and Wave 4 (2,099 processes) Edge draft executor (`b5_edge_apply_processes.mjs`, which remains git-ignored under the zero-JavaScript ratchet). **See Frozen Historical Evidence Notice below.**
- `b5_cli_delete.py`: CLI dataset maintenance deletion wave (`dataset maintenance plan/apply/verify`) with all-owner, all-state zero-inbound proof.
- `b7_live_verify.py`: Post-write live verification, 120-row bit-level readback, protected `st=100` asset guard, and trace audit.

### Stage C — Post-Upgrade Assessment

- `c1_stage_c_audit_and_parity.py`: Read-only post-upgrade `D1`–`D9` fusion quality assessment and live DB vs. openLCA `09.0` parity verification.
- `c2_build_stage_c_deliverables.py`: Generates `USLCI-融合质量评估报告-v1` (Markdown + Excel) and `issue-ledger.csv`.

### Reading Stage C benchmark evidence

Keep each openLCA export with the original merged process files. C1 checks
the unique reference exchange, flow, amount and unit. It retains every
benchmark row, including failed and unmatched rows, and records eligibility
per metric. A missing required IPCC observation prevents complete acceptance.
Keep the original Worker comparison on its separate per-unit basis.

Ratios use finite signed denominators whose magnitude exceeds 1e-12.
The detail distinguishes explicit zero, small nonzero, missing, invalid and
unlisted sparse inventory fields. A2 omits unobserved LCI keys from its sparse
dictionary. A blank exported CO2 field cannot establish a measured zero.
A zero numerator with an eligible denominator gives a valid zero ratio.

Generate C1 and C2 in the same new workspace. C2 requires the matching
detail digest, status counts and denominators. Regenerate an old report from
its retained input files before using it in a new comparison.

### Stage D — T4 Full-Database Chinese (`zh`) Localization (`tiangong-lca/foundry#349`)

- `zh_p1_snapshot_and_profile.py`: Strictly read-only live snapshot (`PASS_ZERO_USLCI_MUTATIONS`), TianGong `st=100` bilingual glossary extraction, exact `(table, id, version)` active scope freeze (`6,234` rows across all 6 tables), and `134` `en`-only `st=100` flow reference inventory.
- `zh_p2_glossary_and_rules.py`: Canonical USLCI/eLCI Chinese glossary (`96` geo/BA codes, NAICS, LCA location/route qualifiers, exchange provenance parser/recombiner) and TIDAS/hygiene/prewrite-policy validators.
- `zh_p2_translate_full_context.py`: Full-context, non-literal Chinese translation engine (`codex exec -m gpt-6.2-sol -c model_reasoning_effort="low"`, empirical concurrency benchmark mode, SQLite WAL checkpointing, automated repair pass).
- `zh_p3_assemble_and_verify.py`: Parallelized full-graph bilingual payload assembler + 5-layer offline verification + real `@tiangong-lca/cli@0.4.0` / `@tiangong-lca/tidas-sdk@0.8.0` exact `composeFlowName` admission check.
- `zh_p3b_semantic_qa_deepseek.py`: Independent 100-sample stratified cross-model semantic QA auditor using local DeepSeek Harness (`dsh --profile headless`, `deepseek-v41`).
- `zh_p4_execute_zero_sql_waves.py`: Zero-SQL phased remote write executor (`contacts`/`sources`/`flows` via `@tiangong-lca/cli@0.4.0` `save` CAS; `unitgroups`/`flowproperties`/`processes` via official OAuth RLS `app_dataset_save_draft` CAS; Wave 0 Pilot + causal Waves 1–6; runtime `.mjs` helpers materialized exclusively under git-ignored `.foundry/workspaces/.../zh_localization/bin/`).
- `zh_p5_live_verify_and_report.py`: Strictly read-only 8-gate post-commit live DB verification (`120`-row bit-exact readback, protected/excluded MD5 locks) and Markdown + Excel workbook generator.

## Frozen Historical Evidence Notice (`b5_edge_apply_processes.mjs`)

`b5_edge_apply_processes.mjs` is the historical, task-bound executor that performed Stage B5 Wave 3 and Wave 4 (`2,099` processes, `2,098` written and `1` blocked by Cloudflare WAF) under explicit human approval (`DP-B1b`, `2026-12-06`) by importing `@tiangong-lca/cli@0.4.0` internal transport modules (`dist/src/lib/dataset/command.js`, `dist/src/lib/validation/process-payload-validation.js`) with zero direct SQL writes.

- Its verbatim source (`374` lines) and exact SHA-256 (`19c74a0d593a86a7a0f69f71c200567d6498b08da92f01fa072236ed986416f2`) are preserved in [`b5_edge_apply_processes.frozen-source.md`](b5_edge_apply_processes.frozen-source.md); the `.mjs` file itself remains git-ignored because this repository enforces a permanent zero-JavaScript ratchet (`test/unit/toolchain-contract.test.mts`, `test/unit/zero-javascript-ratchet.test.mts`).
- This archive is **frozen audit evidence** of what executed during `tiangong-lca/foundry#345` — **not** an executable or reusable Foundry surface or precedent for importing CLI internals.
- Future quarterly USLCI runs (e.g. `v1.2026-12.0`) MUST re-validate against the current published `@tiangong-lca/cli` public commands instead of invoking or copying this script directly.

## Ownership & Boundaries

- Follows the `reports/bafu-fusion/` reporting layout in `foundry`.
- Database reads use `ReadOnlyPool` from `$LCA_DATA_CONSOLE_ROOT/workflows/database-change/adapters/` inside `BEGIN TRANSACTION READ ONLY` with `SHOW transaction_read_only = 'on'` asserted, `sslmode=verify-full`, and concurrency `<= 3`.
- No SQL-lane write authority exists for USLCI. All remote mutations execute under authenticated USLCI OAuth identity with zero `state_code = 100` or cross-owner writes.
- All generated snapshots, ledgers, reports, and checkpoints write exclusively to git-ignored `.foundry/workspaces/uslci-fusion-20261205/`.
- Governance rules, execution record, and recorded deviations live in [`docs/uslci-upgrade-runbook.md`](../../docs/uslci-upgrade-runbook.md) (local task notes in ignored `tasks/active/uslci-upgrade-20261205.md`).

## Required Environment

Live reports require an explicit `SUPABASE_DB_READONLY_URL` in the selected configuration.
A missing or cleared reader stops the run. A writer-only override cannot supply or
recover read access. See the [shared connection checks](../_fusion_lib/README.md#read-connections).

```bash
export LCA_WORKSPACE_ROOT=/path/to/workspace
export LCA_DATA_CONSOLE_ROOT=/path/to/tiangong-lca-data-console
export USLCI_OWNER_USER_ID=5c784552-09a5-43dc-b704-b96ed3239ecd
```

Load read-only database connection variables from `$LCA_DATA_CONSOLE_ROOT/.env.main.local` in the shell before invoking read-only analysis scripts (`set -a; . "$LCA_DATA_CONSOLE_ROOT/.env.main.local"; set +a`). Never echo, log, or commit credential values.

## Co-product allocation checks

B3 derives the selected co-product from its original exchange and the
declared allocation targets. Keep the source allocation method fixed.
A missing share for that co-product in a valid allocation vector contributes
zero. The single legacy targetless full share belongs to the parent reference.
Duplicate or unknown targets, invalid percentages and unbalanced vectors stop
materialization. Check the B2 source record before retrying.

The TIDAS Perc format allows at most three fractional digits. B3 scales
declared exchange quantities using decimal arithmetic and rounds only the final
product to the documented 38 significant digits of a TIDAS Real, using
half-even rounding. Non-finite amounts and products outside the finite
nonzero Worker range stop the run. A regenerated candidate may therefore
retain more digits than a historical 12-digit document. Compare exact source
and reference identities, exchange membership, quantities and scores before
proposing any data correction. A changed rendering alone carries no write
authority.
