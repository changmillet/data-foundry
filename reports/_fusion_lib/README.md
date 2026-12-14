# Foundry Shared Fusion Audit Library (`reports/_fusion_lib`)

Strictly **read-only** shared Python library (`>=3.11`) and locked `uv` dependency environment for Foundry LCA fusion quality audits, local openLCA parity benchmarks, stratified readback verification, and `.foundry/workspaces` retention reporting.

## Hard Ownership & Safety Invariants

Per [`docs/capability-ownership-policy.md`](../../docs/capability-ownership-policy.md):

1. **Strictly read-only database boundary**: Zero database write functions, zero DML/DDL execution, and client-side + server-side (`BEGIN TRANSACTION READ ONLY` + `SHOW transaction_read_only = 'on'`) read-only enforcement. All remote database mutations remain exclusively owned by published `@tiangong-lca/cli` public commands.
2. **Zero private CLI internal imports**: Never imports `@tiangong-lca/cli/dist/src/*` or any JavaScript/TypeScript source.
3. **Zero hardcoded production owner UUIDs or secrets**: Callers must supply owner UUIDs explicitly through CLI arguments or environment variables (`require_owner_user_id`), and `.env.main.local` values are never echoed or logged.
4. **Zero automatic workspace deletion**: `retention.py` only inspects `.foundry/workspaces/` and renders human-reviewable Markdown/JSON inventory reports; it never deletes or modifies workspace files (see [`docs/workspace-retention-policy.md`](../../docs/workspace-retention-policy.md)).

## Read connections

Set `SUPABASE_DB_READONLY_URL` for the approved target. Do not copy a production
credential to a development profile. Supplying only `SUPABASE_DB_URL` or explicitly
clearing the reader prevents fallback to a default read address, including after a
second environment load. Offline callers may pass `require_db_url=False` to inspect
configuration without a connection. This does not permit a live read.

The shared loader defaults to the Console main profile. The legacy USLCI and BAFU
pool adapters keep their existing Console `.env` file selection. BAFU P4 and P6
use the main profile if present, otherwise the Console `.env` file. These direct
readers verify the session default and the actual explicit read-only transaction.
They close on failure. A read-only transaction does not attest to the account's
row visibility or the completeness of returned data.

## Modules

| Module | Responsibility |
| --- | --- |
| `parity.py` | Independent frozen supply and score comparison for implicit, single-pivot, cutoff graphs. Requires a Console adapter that ranks CH and RER in the same region. |
| `env.py` | Auto-detects Foundry root, workspace root, and `$LCA_DATA_CONSOLE_ROOT`; parses `.env.main.local` without echoing secrets; fails closed on missing/invalid owner UUIDs (`require_owner_user_id`). |
| `db.py` | Strictly read-only `ReadOnlyPool` wrapper importing from `$LCA_DATA_CONSOLE_ROOT` with graceful `close()`/`close_all()`, `collect_readonly_proof`, `verify_zero_owner_mutations`, and Postgres type-safe SQL helpers (`search_text_nonempty_sql` for `text[]` arrays and `json_eq_ordered_sql` for `jsonb = jsonb`). |
| `snapshot.py` | Shared `ensure_list`, `get_lang_text`, `load_jsonl_gz`, `sha256_file`, `write_json_atomic`, `iter_tidas_refs`, and `REF_TYPE_TO_TABLE`. |
| `olca.py` | Local openLCA IPC JSON-RPC helper (`rpc`), `extract_key_lci`, `resolve_allocation_method` (explicitly defaulting to `PHYSICAL_ALLOCATION` instead of silent `NONE`), and unified `normalize_reference_flow_amount` unit/flow-property scaling. |
| `ef_guards.py` | Strictly read-only EF 3.1 synonym unescaping (`html.unescape()` before `;` split), 11-class ECHA/USEtox tag stripping, origin/empty-CAS/cross-CAS synonym guards, EF 3.1 risk-family classification (`EF-03`, `EF-11`–`EF-15`), `Transformation, to` detection, water-quality classification, and scientific guardrail constants (`N2`, 5 ionic metals). |
| `verify.py` | Canonical JSON hashing (`canon_sha`), deterministic 120-row stratified bit-exact readback verification (`verify_stratified_readback`), Markdown renderers, and `C-12` mechanical release QA redlines (`audit_dual_direction_elementary_flows`, `audit_negative_technosphere_exchanges`, `audit_zero_benchmark_and_unit_mismatch`, fail-closed `evaluate_benchmark_deviation_gate`, `audit_stale_multiversion_st100`, `compare_solver_parity`, and Rust `worker` compatibility). |
| `retention.py` | Strictly read-only `.foundry/workspaces` inventory and retention report generator grouped by size, age, and task family with active-lock and active-task checks. |

## Solver evidence

A report without Worker scores records `SKIPPED_NO_WORKER_SCORES`. Strict release checks require an actual comparison. A missing benchmark, inconsistent process IDs, non-finite scores or duplicate keys cannot pass. Diagnostic output remains available without release approval.

The USLCI Stage C and BAFU Sim-All commands accept `--worker-parity-file` with exactly two fields, `context` and `scores`. Use the matching Worker run's independently verified inputs to construct the context reported under `worker_solver_parity.context`. The fields identify method ID, method version, demand basis, a SHA-256 over the canonical map of process ID to the digest of its version and document, and a SHA-256 over sorted climate factor axes and values. The score map must cover the identical process set. Preserve the Worker run receipt separately. The context comparison detects mismatches and does not authenticate the producer.

Historical unbound score files are unsuitable for release qualification. Do not project subset results onto a full graph or reuse the openLCA sample as Worker evidence.

## Usage

Run any Foundry report script through the single-command launcher `reports/run.sh`:

```bash
reports/run.sh reports/_fusion_lib/retention.py --format markdown
```

Run the offline unit test suite:

```bash
uv run --project reports/_fusion_lib python -m unittest discover -s reports/_fusion_lib/tests -v
```


## Frozen numerical comparisons

BAFU P3, Round 2 and P6 and USLCI C1 use `parity.solve` for the offline
reference. Match the provider flow revision and direction before routing by
geography and positive annual volume. Parse the first nonempty exchange
location before grouping residuals. For provider ranking, prefer a usable
exchange code, then the consumer process code. A facility label alone
leaves the region unspecified. Preserve signed credits, tiny terms and
the distinction between a stored reference quantity and one flow unit.
Count unmatched supply residuals explicitly. The separate Console
Hawkins–Simon diagnostic is a structural check on a nonnegative network.

The BAFU static source selects prepared defaults by exact axis, method,
alternative count and binary64 value. Each solve uses one sparse LU and
higher-precision residual correction. These checks apply to implicit,
single-reference frozen graphs only. They do not certify a live release,
explicit provider hints, a different scope, or a scientific mapping.
