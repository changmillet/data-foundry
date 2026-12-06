---
title: Foundry Workspace Retention Policy
docType: policy
scope: repository
status: active
authoritative: true
owner: tiangong-lca-data-foundry
language: en
whenToUse:
  - when auditing disk usage or retention state under `.foundry/workspaces/`
  - when deciding whether a completed task workspace can be archived or cleaned up
  - when running `reports/_fusion_lib/retention.py` to generate a read-only workspace inventory
whenToUpdate:
  - when `.foundry/workspaces/` retention rules, ownership checks, or evidence-preservation requirements change
  - when the read-only retention audit entrypoint changes
checkPaths:
  - docs/workspace-retention-policy.md
  - docs/file-location-registry.json
  - docs/file-organization.md
  - reports/_fusion_lib/retention.py
  - reports/_fusion_lib/README.md
  - reports/run.sh
lastReviewedAt: 2026-12-06
lastReviewedCommit: 106be3bff7cdbd6cd2046803dd09b2956e82ad94
lastReviewedNote: "Foundry #350: established the `.foundry/workspaces/` retention policy, read-only inventory audit via `reports/_fusion_lib/retention.py`, and mandatory evidence-preservation and non-age-based disposability invariants."
---

# Foundry Workspace Retention Policy

Task-local runtime directories under git-ignored `.foundry/workspaces/<task-id>/` accumulate large snapshots, SQLite checkpoints, openLCA benchmarks, candidate datasets, and verification artifacts. This policy governs how those local workspaces are inventoried, retained, archived, and cleaned up without losing required audit evidence or disturbing active runs.

## 1. Non-Negotiable Invariants

1. **Explicit ownership**: Every workspace directory under `.foundry/workspaces/` belongs to a named task or operator run. Confirm the owning task record (GitHub Issue/PR or active task ledger) before changing any retention disposition.
2. **Never infer disposability from age or stopped state alone**: An old or idle directory may hold live checkpoints, paused batch state, unarchived provenance snapshots, or legal/audit evidence for a completed delivery. Directory mtime alone is never sufficient authorization to delete files.
3. **Preserve required evidence before cleanup**: Before removing any completed workspace directory, confirm that all durable summaries, checksums, readback proofs, decision logs, and reports required by the owning Issue/PR or runbook have been preserved in their durable destination (tracked runbook/evidence, release archive, or designated offline backup).
4. **Zero automatic deletion**: Foundry reporting tools must never delete `.foundry/workspaces/` automatically. Cleanup is always an explicit, operator-authorized manual action after read-only review.
5. **Retain a cleanup receipt**: When an operator deliberately removes or archives a workspace directory, record the directory name, preserved evidence pointers, disk space reclaimed, and timestamp in the relevant task/session log.

## 2. Read-Only Inventory Audit

Use the strictly read-only inventory tool in [`reports/_fusion_lib/retention.py`](../reports/_fusion_lib/retention.py) via [`reports/run.sh`](../reports/run.sh):

```bash
reports/run.sh reports/_fusion_lib/retention.py --format markdown
reports/run.sh reports/_fusion_lib/retention.py --format json --stale-days 14
```

The inventory tool:

- inspects `.foundry/workspaces/` without modifying or deleting any file (`read_only: true`, `actions_taken: []`);
- groups directories by size bucket (`>=1GB`, `100MB-1GB`, `10MB-100MB`, `<10MB`), age bucket (`<=7d`, `8-30d`, `>30d`), and task family;
- checks for active lock/WAL markers (`lock.json`, `run-lock.json`, `batch-run.lock`, `*.lock`, `apply_checkpoint.sqlite-wal`) and references in `tasks/active/`;
- assigns advisory disposition hints only:
  - `retain_active_lock`: active lock/WAL marker present — do not touch;
  - `retain_active_task`: referenced by an active task record — do not touch;
  - `retain_recent_activity`: modified within the configured window (`--stale-days`, default `14`);
  - `manual_review_preserve_evidence_first`: candidate for human ownership and evidence-preservation review before any manual archive or cleanup.

## 3. Manual Cleanup Checklist

Before manually removing a directory marked `manual_review_preserve_evidence_first`:

1. Verify zero active processes, locks, or concurrent worktrees reference the directory.
2. Confirm the owning GitHub Issue/PR is closed or its required artifacts are already archived outside `.foundry/workspaces/`.
3. Archive any remaining audit artifacts (reports, manifests, readback proofs, SHA-256 digests) if the task requires long-term reproducibility.
4. Perform the removal explicitly and retain a brief verified cleanup receipt in the task log.

## Related Documents

- [`docs/file-organization.md`](file-organization.md)
- [`docs/file-location-registry.json`](file-location-registry.json)
- [`reports/_fusion_lib/README.md`](../reports/_fusion_lib/README.md)
