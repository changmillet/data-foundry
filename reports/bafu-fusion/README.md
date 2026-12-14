# BAFU Fusion & Full-Context Chinese Localization (`reports/bafu-fusion`)

Read-only analysis, governed cleaning, and full-context Chinese (`zh`) localization scripts for BAFU owner-draft tasks (`tiangong-lca/foundry#338` and `tiangong-lca/foundry#343`).

## Official workbook identities

Run `p1_source_and_benchmark.py` against the original 2025 workbook, XML catalogs and
the 2025-to-2026 raw comparison. The mapper assigns a process at most once across
the sheet. Exact product and classification matches take priority. Export unit
labels and a repeated last subcategory stay visible as distinct match methods.
A trailing `U` variant requires consistent geography and reference exchanges,
the same dataset number and the original XML digests for both releases. Ties and
missing evidence remain unassigned. Review `geography_label_conflict_rows` before
using geographic assumptions.

The shared reader checks the P1 digest and counts when the companion report is
available. It rejects duplicate workbook rows, repeated process IDs and ambiguous
assignments. An identity match preserves the workbook value and unit. Unit
conversion, process-change status and numerical acceptance require separate checks.

## Exchange quantities across the two rounds

P3 checks P1 exchange IDs against the original source ordinals. It derives the
target amount from the source digits and the final unit, including the retained
private length flows whose T7 property changes from km to m. Comparison uses
relative tolerances (1e-12 for elementary mappings and 1e-9 for product
conversions) without an absolute floor. Preserve the original spelling when no
conversion is needed. A conflicting result, variable or bound needs separate
evidence before replacing a quantity.

P3b uses the original unit for source identity and the current amount unit for
remaining conversions. For example, a retained 0.2 km amount already converted
to 200 m stays at 200 m when linked to a provider in metres. One tonne-kilometre
corresponds to 1,000 kg·km. Use the new ledgers to review existing rows
individually. Older review packages and frozen production data do not change
when the offline scenario is rebuilt.

## Solver checks

Both P3 rounds compare EF climate scores per process quantitative reference. Each score includes the process reference amount. Use [context-bound Worker evidence](../_fusion_lib/README.md#solver-evidence) from the same full graph and factor inputs. The optional `--fail-on-qa-redlines` switch rejects skipped parity and failed gates. A completed diagnostic run alone conveys no release approval.

## Localization Pipeline (`#343`, `zh_p*.py`)

- `zh_p1_snapshot_and_profile.py`: Read-only snapshot (`BEGIN TRANSACTION READ ONLY`) & 100% multilingual path profiler across all 5 BAFU `st=0` tables plus referenced `st=100` assets and official `st=100` bilingual glossary corpus.
- `zh_p2_glossary_and_rules.py`: Canonical locked TianGong/BAFU bilingual glossary, complete ISO/ecoinvent/grid geography map, deterministic `dataCollectionPeriod` & exchange-comment template recombiner, and TIDAS/hygiene field validators.
- `zh_p2_translate_full_context.py`: Resumable SQLite-checkpointed, family-clustered full-context non-literal Chinese translation engine across sources, standalone/private flows, process auxiliary metadata, paired process+flow bundles, and non-template exchange comment prose.
- `zh_p3_assemble_and_verify.py`: Full-graph assembler & 5-gate 100% verifier (non-`zh` byte-exact immutability, dual TIDAS schema via `tidas-toolkit` + `tidas-spec`, Workbench `content_hygiene.py`, global reference bilingual sync, and prewrite policy).
- `zh_p3b_semantic_qa_audit.py`: Independent cross-model 100-record stratified semantic QA auditor.
- `zh_prepare_decisions.py` prepares unsigned review input from an assembly-bound P3 report. It opens no database connection.
- `zh_p5_live_verify_and_report.py`: Read-only live 8-gate post-commit verifier, 120-row stratified bit-exact readback prover, and Markdown + Excel QA report generator.

### Flow identity during localization

Use the exact flow UUID and version on each exchange throughout profiling,
translation, assembly and semantic sampling. Count references absent from both
snapshots as unresolved. Standalone flow and paired process translation replies
must echo the requested ID and version once. Missing or repeated keys go through
the bounded retry path. Unresolved batches fail the stage.

New local process checkpoints store the reference flow version. Older caches
can recover it from the corresponding previously assembled process in the
same workspace. Preserve that archive when resuming. If it is absent, run the
process translation stage for unresolved entries before assembly. A changed
pairing requires a fresh checkpoint. Within one flow revision the existing
first-process convention still applies. A locally translated label provides
no authorization to update the public flow or its canonical name.

### Semantic review evidence

The assembly report identifies all five uncompressed snapshots by digest.
Semantic sampling includes each record version and the exact paired flow.
A batch requires one review per submitted kind, ID and version with scores
from 1 to 5 and a recognized verdict. Report generation rechecks the sample,
reviews and assembled content before displaying scores. Legacy or inconsistent
evidence remains unverified. A matched report can still contain defects.
It grants no approval for a publication or database change.

## Ownership & Boundaries

- Follows the `reports/bafu-import/` Python reporting precedent in `foundry`.
- Database extraction imports `ReadOnlyPool` at runtime from `$LCA_DATA_CONSOLE_ROOT/workflows/database-change/adapters/` (no copied console modules, no checked-in credentials).
- Every database query executes inside `BEGIN TRANSACTION READ ONLY` with explicit `SHOW transaction_read_only = on` verification, `sslmode=verify-full`, keepalive, and at most 3 remote connections.
- All outputs (snapshots, ledgers, screenshots, Excel workbooks, Markdown reports) write exclusively to git-ignored `.foundry/workspaces/bafu-fusion-20261204/`.
- Governance rules and the scoped SQL-lane exception for subsequent cleaning live in [`docs/bafu-fusion-runbook.md`](../../docs/bafu-fusion-runbook.md) and [`tasks/active/bafu-fusion-quality-20261204.md`](../../tasks/active/bafu-fusion-quality-20261204.md).

## Required Environment

Live reports require an explicit `SUPABASE_DB_READONLY_URL` in the selected configuration.
A missing or cleared reader stops the run. A writer-only override cannot supply or
recover read access. See the [shared connection checks](../_fusion_lib/README.md#read-connections).

```bash
export LCA_WORKSPACE_ROOT=/path/to/workspace
export LCA_DATA_CONSOLE_ROOT=/path/to/tiangong-lca-data-console
export LCA_WORKBENCH_ROOT=/path/to/tiangong-lca-workbench
export TIDAS_TOOLS_SCHEMA_DIR="$LCA_WORKSPACE_ROOT/tidas-toolkit/assets/tidas/schemas"
```

Load database connection variables from `$LCA_DATA_CONSOLE_ROOT/.env.main.local` in the shell before invoking read-only extraction scripts (`set -a; . "$LCA_DATA_CONSOLE_ROOT/.env.main.local"; set +a`). Never echo or commit credential values.

## Offline decision handoff

Use `zh_prepare_decisions.py --workspace <zh_localization> --manifest <new-path>`
to generate a private pending CSV. Add `--check` to compare the reviewed file's
non-verdict columns with the exact source and proposed payloads. This requires
a P3 report with the digest of all five uncompressed assemblies. Regenerate an
unbound report through offline assembly before preparing a new handoff.

The Round-2 simulation writes separate pending Process and orphan Flow lists
under `review/<digest>/`. Each entry includes its actual version. An orphan
candidate still requires an independent deletion decision and a fresh
all-owner reference check. The Round-1 offline pilot compares the proposed
entities and actions to the extracted SQL intents without authorizing them.
Use a separate working directory for a new review. Generated manifests cannot
replace previous decisions.

The [BAFU runbook](../../docs/bafu-fusion-runbook.md) assigns future mutations
to authorized Console or official CLI/RLS workflows. Console must reconcile
the exact reviewed manifest with the SQL pack before execution. None of the
offline checks signs a decision, infers consent or grants write authority.

The former [Round-1](p5_execute_bafu_waves.frozen-source.md),
[Round-2](p5b_execute_round2_fusion.frozen-source.md) and
[localization](zh_p4_execute_zh_waves.frozen-source.md) executors are historical
records. Their recorded verdicts and documented deviations do not authorize reuse.
