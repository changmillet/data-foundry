# Foundry Shared Fusion Audit Library (`reports/_fusion_lib`)

Strictly **read-only** shared Python library (`>=3.11`) and locked `uv` dependency environment for Foundry LCA fusion quality audits, local openLCA parity benchmarks, stratified readback verification, and `.foundry/workspaces` retention reporting.

## Hard Ownership & Safety Invariants

Per [`docs/capability-ownership-policy.md`](../../docs/capability-ownership-policy.md):

1. **Strictly read-only database boundary**: Zero database write functions, zero DML/DDL execution, and client-side + server-side (`BEGIN TRANSACTION READ ONLY` + `SHOW transaction_read_only = 'on'`) read-only enforcement. All remote database mutations remain exclusively owned by published `@tiangong-lca/cli` public commands.
2. **Zero private CLI internal imports**: Never imports `@tiangong-lca/cli/dist/src/*` or any JavaScript/TypeScript source.
3. **Zero hardcoded production owner UUIDs or secrets**: Callers must supply owner UUIDs explicitly through CLI arguments or environment variables (`require_owner_user_id`), and `.env.main.local` values are never echoed or logged.
4. **Zero automatic workspace deletion**: `retention.py` only inspects `.foundry/workspaces/` and renders human-reviewable Markdown/JSON inventory reports; it never deletes or modifies workspace files (see [`docs/workspace-retention-policy.md`](../../docs/workspace-retention-policy.md)).

## Modules

| Module | Responsibility |
| --- | --- |
| `env.py` | Auto-detects Foundry root, workspace root, and `$LCA_DATA_CONSOLE_ROOT`; parses `.env.main.local` without echoing secrets; fails closed on missing/invalid owner UUIDs (`require_owner_user_id`). |
| `db.py` | Strictly read-only `ReadOnlyPool` wrapper importing from `$LCA_DATA_CONSOLE_ROOT` with graceful `close()`/`close_all()`, `collect_readonly_proof`, `verify_zero_owner_mutations`, and Postgres type-safe SQL helpers (`search_text_nonempty_sql` for `text[]` arrays and `json_eq_ordered_sql` for `jsonb = jsonb`). |
| `snapshot.py` | Shared `ensure_list`, `get_lang_text`, `load_jsonl_gz`, `sha256_file`, `write_json_atomic`, `iter_tidas_refs`, and `REF_TYPE_TO_TABLE`. |
| `olca.py` | Local openLCA IPC JSON-RPC helper (`rpc`), `extract_key_lci`, `resolve_allocation_method` (explicitly defaulting to `PHYSICAL_ALLOCATION` instead of silent `NONE`), and unified `normalize_reference_flow_amount` unit/flow-property scaling. |
| `verify.py` | Canonical JSON hashing (`canon_sha`), deterministic 120-row stratified bit-exact readback verification (`verify_stratified_readback`), and Markdown table/report skeleton renderers. |
| `retention.py` | Strictly read-only `.foundry/workspaces` inventory and retention report generator grouped by size, age, and task family with active-lock and active-task checks. |

## Usage

Run any Foundry report script through the single-command launcher `reports/run.sh`:

```bash
reports/run.sh reports/_fusion_lib/retention.py --format markdown
```

Run the offline unit test suite:

```bash
uv run --project reports/_fusion_lib python -m unittest discover -s reports/_fusion_lib/tests -v
```
