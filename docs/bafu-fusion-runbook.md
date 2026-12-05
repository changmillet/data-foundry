---
title: BAFU Fusion Quality & Governed SQL-Lane Runbook
docType: runbook
scope: repo
status: active
authoritative: true
owner: tiangong-lca-data-foundry
language: en
whenToUse:
  - when running BAFU fusion quality analysis under task bafu-fusion-quality-20261204
  - when verifying the scope-bounded SQL-lane exception authorized for BAFU owner-draft cleaning
whenToUpdate:
  - when the BAFU fusion task authorization, safety gates, or execution boundaries change
checkPaths:
  - docs/bafu-fusion-runbook.md
  - docs/capability-ownership-policy.md
  - docs/runtime-skill-management.md
  - tasks/active/bafu-fusion-quality-20261204.md
  - reports/bafu-fusion/**
lastReviewedAt: 2026-12-04
lastReviewedCommit: 6d2e43b97680e2d5422939e2f0c03e46deb51850
lastReviewedNote: "Foundry #338: established BAFU fusion analysis runbook and scope-bounded SQL-lane exception under explicit 2026-12-04 human authorization; general CLI/RLS ownership policy remains unchanged for all other tasks."
related:
  - docs/capability-ownership-policy.md
  - docs/runtime-skill-management.md
  - tasks/active/bafu-fusion-quality-20261204.md
---

# BAFU Fusion Quality & Governed SQL-Lane Runbook

## 1. Scope-Bounded Exception Notice

Under `docs/capability-ownership-policy.md` and `docs/runtime-skill-management.md`, ordinary bad-import cleanup and redo route exclusively through `tiangong-lca dataset maintenance plan/apply/verify` and `$dataset-rls-maintenance`.

**Bounded exception (task-specific, non-precedential):**

- **Task ID**: `bafu-fusion-quality-20261204` (`tiangong-lca/foundry#338`)
- **Authorizing Human Decision Date**: `2026-12-04`
- **Target Scope**: Production BAFU owner-draft rows ONLY (`user_id = 'dab05739-1a42-421b-8170-3b77146d1d64'::uuid`, `state_code = 0`)
- **Execution Ownership (Option A)**:
  - `foundry` owns task authority, read-only analysis scripts (`reports/bafu-fusion/`), decision preparation, and local workspace artifacts (`.foundry/workspaces/bafu-fusion-20261204/`). Foundry itself **does not** add a new direct-write SQL executor.
  - `tiangong-lca-data-console` (`Plan Revision v3.6`, `run_sql_pack.py execute` with parameterized BAFU scope) executes authorized SQL cleaning batches after Decision Point 1 & 2 sign-offs.
  - `tiangong-lca-workbench` owns canonical flow authoring, naming/content hygiene checks, and quality grading references.
- **Non-Transferability**: This exception grants zero authority to any other task, account, or repository, and does not relax general Foundry/CLI/RLS boundaries.

## 2. Hard Prohibitions

1. **Zero promotion**: Never change `state_code` from `0` to `100` (or `20`/`120`/`200`).
2. **Zero public or foreign-owner writes**: Never mutate `state_code = 100` rows or any `user_id != dab05739-1a42-421b-8170-3b77146d1d64` rows under this BAFU exception.
3. **Deletes gated per batch**: BAFU orphan deletions are allowed only in separate, explicitly human-approved deletion plans after reference closure is proven.
4. **Zero trigger bypass**: Never use `SET session_replication_role = replica`.
5. **Zero credential or payload leakage**: DB credentials stay in ignored local `.env.main.local`; OAuth sessions stay in `.foundry/sessions/` (`0600`); private owner-draft payloads never enter Git or GitHub comments.

## 3. Mandatory SQL-Lane Safety Gates (`cmd_dataset_save_draft`-Equivalent)

When cleaning phases (P4–P5) activate after Decision Point 1 & 2, every SQL write batch executed via `tiangong-lca-data-console` `run_sql_pack.py` MUST satisfy all of the following:

| Gate | Requirement |
| --- | --- |
| Pre-write validation | Every desired payload passes dual TIDAS schemas (`tidas-toolkit` + `tidas-spec`), `@tiangong-lca/cli` `dataset <type> validate` (producing `rule_verification`), and `tiangong-lca-workbench` `content_hygiene`; no deleted required keys; no `treatmentStandardsRoutes: []`; unique `@xml:lang`. |
| Scope & manifest proof | SQL write set matches `human_verdict IN ('APPROVE', 'OVERRIDE_APPROVE')` in `decisions.csv` 100%; every `WHERE` and `FOR UPDATE` asserts `user_id = 'dab05739-1a42-421b-8170-3b77146d1d64'::uuid AND state_code = 0 AND md5(json_ordered::text) = $expected_md5`. |
| Transaction & locking | `<= 25` rows per shard transaction; `SET LOCAL lock_timeout = '5s'`; `SET LOCAL statement_timeout = '60s'`; serial shard execution; no active `dataset_flow_identity_*`, derivative, or model-bundle fence on target rows. |
| Column & trigger parity | Update `json_ordered` and `rule_verification` only (mirroring `api.cmd_dataset_save_draft`); let `*_sync_jsonb_version` and `modified_at` triggers derive `json` and timestamps; verify post-lock `json_ordered::jsonb = json`. |
| Audit trail | Insert one row per mutated entity into `private.command_audit_log` (`command = 'bafu_fusion_sql_save_draft'`, `actor_user_id = 'dab05739-...'`, `before_md5`, `desired_sha256`, `action_id`, `decision_ref`). |
| Pre-image backup & rollback | Persist compressed pre-images (`json_ordered`, `rule_verification`, `modified_at`) and deterministic rollback SQL bound to original MD5 before dispatch. |
| Rehearsal & pilot | Mandatory `BEGIN ... ROLLBACK` rehearsal on first 25 rows, then 25-row live pilot with full readback, derivative closure check, CLI RLS verification, and human Decision Point 2 approval before scaling. |
| Stop-on-error / no replay | Stop remaining shards on any drift, fence, or row-count mismatch; never replay succeeded shards; inspect unknown outcomes via readback only. |

## 4. Read-Only Analysis Rules (P0–P2)

- All read-only queries run through `ReadOnlyPool` inside `BEGIN TRANSACTION READ ONLY` with `SHOW transaction_read_only = on` asserted and recorded in `read_only_proof`.
- Remote concurrency is capped at `<= 3`, with TCP keepalive and `sslmode=verify-full`.
- Record `max(private.command_audit_log.id)` before and after snapshot extraction in `analysis-manifest.json`.
- Separate "full-DB facts" from "BAFU account RLS-visible facts" in every report.
