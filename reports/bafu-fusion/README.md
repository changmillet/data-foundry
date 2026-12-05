# BAFU Fusion Quality Analysis (`reports/bafu-fusion`)

Read-only analysis scripts for task `bafu-fusion-quality-20261204` (`tiangong-lca/foundry#338`).

## Ownership & Boundaries

- Follows the `reports/bafu-import/` Python reporting precedent in `foundry`.
- Database extraction imports `ReadOnlyPool` at runtime from `$LCA_DATA_CONSOLE_ROOT/workflows/database-change/adapters/` (no copied console modules, no checked-in credentials).
- Every database query executes inside `BEGIN TRANSACTION READ ONLY` with explicit `SHOW transaction_read_only = on` verification, `sslmode=verify-full`, keepalive, and at most 3 remote connections.
- All outputs (snapshots, ledgers, screenshots, Excel workbooks, Markdown reports) write exclusively to git-ignored `.foundry/workspaces/bafu-fusion-20261204/`.
- Governance rules and the scoped SQL-lane exception for subsequent cleaning live in [`docs/bafu-fusion-runbook.md`](../../docs/bafu-fusion-runbook.md) and [`tasks/active/bafu-fusion-quality-20261204.md`](../../tasks/active/bafu-fusion-quality-20261204.md).

## Required Environment

```bash
export LCA_WORKSPACE_ROOT=/path/to/workspace
export LCA_DATA_CONSOLE_ROOT=/path/to/tiangong-lca-data-console
export LCA_WORKBENCH_ROOT=/path/to/tiangong-lca-workbench
export TIDAS_TOOLS_SCHEMA_DIR="$LCA_WORKSPACE_ROOT/tidas-toolkit/assets/tidas/schemas"
```

Load database connection variables from `$LCA_DATA_CONSOLE_ROOT/.env.main.local` in the shell before invoking read-only extraction scripts (`set -a; . "$LCA_DATA_CONSOLE_ROOT/.env.main.local"; set +a`). Never echo or commit credential values.
