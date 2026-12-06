#!/usr/bin/env bash
set -euo pipefail

# Single-command launcher for Foundry Python reporting scripts.
# Auto-detects Foundry root, workspace root, and data-console root,
# loads $LCA_DATA_CONSOLE_ROOT/.env.main.local when present without echoing secrets,
# and executes via the locked uv environment in reports/_fusion_lib.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
FOUNDRY_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
export FOUNDRY_ROOT

if [ -z "${LCA_WORKSPACE_ROOT:-}" ]; then
  if [ -n "${FOUNDRY_LCA_WORKSPACE_ROOT:-}" ] && [ -d "${FOUNDRY_LCA_WORKSPACE_ROOT}" ]; then
    LCA_WORKSPACE_ROOT="$(cd -- "${FOUNDRY_LCA_WORKSPACE_ROOT}" && pwd)"
  elif [ -f "${FOUNDRY_ROOT}/../.gitmodules" ]; then
    LCA_WORKSPACE_ROOT="$(cd -- "${FOUNDRY_ROOT}/.." && pwd)"
  else
    SUPERPROJECT="$(git -C "${FOUNDRY_ROOT}" rev-parse --show-superproject-working-tree 2>/dev/null || true)"
    if [ -n "${SUPERPROJECT}" ] && [ -d "${SUPERPROJECT}" ]; then
      LCA_WORKSPACE_ROOT="${SUPERPROJECT}"
    fi
  fi
fi

if [ -n "${LCA_WORKSPACE_ROOT:-}" ]; then
  export LCA_WORKSPACE_ROOT
fi

if [ -z "${LCA_DATA_CONSOLE_ROOT:-}" ] && [ -n "${LCA_WORKSPACE_ROOT:-}" ]; then
  for candidate in \
    "${LCA_WORKSPACE_ROOT}/tiangong-lca-data-console" \
    "${LCA_WORKSPACE_ROOT}/../tiangong-lca-data-console" \
    "${LCA_WORKSPACE_ROOT}/utilities"; do
    if [ -f "${candidate}/workflows/database-change/adapters/layer0_cache.py" ]; then
      LCA_DATA_CONSOLE_ROOT="$(cd -- "${candidate}" && pwd)"
      break
    fi
  done
fi

if [ -n "${LCA_DATA_CONSOLE_ROOT:-}" ]; then
  export LCA_DATA_CONSOLE_ROOT
  ENV_FILE="${LCA_DATA_CONSOLE_ROOT}/.env.main.local"
  if [ -f "${ENV_FILE}" ] && [ ! -L "${ENV_FILE}" ] && [ -r "${ENV_FILE}" ]; then
    set -a
    # shellcheck disable=SC1090
    . "${ENV_FILE}"
    set +a
  fi
fi

if [ -n "${PYTHONPATH:-}" ]; then
  export PYTHONPATH="${FOUNDRY_ROOT}/reports:${PYTHONPATH}"
else
  export PYTHONPATH="${FOUNDRY_ROOT}/reports"
fi

if [ "$#" -eq 0 ]; then
  echo "Usage: reports/run.sh <script.py> [args...]  (or: reports/run.sh -m unittest ...)" >&2
  exit 2
fi

exec uv run --project "${FOUNDRY_ROOT}/reports/_fusion_lib" python "$@"
