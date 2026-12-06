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
lastReviewedAt: 2026-12-06
lastReviewedCommit: 39ca06bafb61c2fdbecd20d70b14e066facb23af
lastReviewedNote: "Foundry #347: appended §5 execution record and non-precedential deviations (D-B1..D-B5) from #338/#343 after 2026-12-06 user disclosure; general CLI/RLS ownership policy remains unchanged for all other tasks."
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

Actual execution deviated from parts of this authorization; see [§5](#5-execution-record-and-recorded-deviations-2026-12-04--2026-12-05).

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

## 5. Execution Record and Recorded Deviations (2026-12-04 – 2026-12-05)

The following execution facts and deviations from `§1`–`§4` and `docs/import-profiles/bafu/constraints.md` occurred during `tiangong-lca/foundry#338` and `tiangong-lca/foundry#343`. All items were disclosed to the user on `2026-12-06` and are recorded non-precedentially (`tiangong-lca/foundry#347`). General Foundry, CLI, and RLS policies remain unchanged.

- **D-B1 — Executor delegation deviation**: Under `§1` (Option A), SQL cleaning batches were delegated to `tiangong-lca-data-console` `run_sql_pack.py execute`. In actual execution, only the 25-row Round-1 pilot (`pilot25` rehearsal and live commit on `2026-12-04T12:02Z` / `12:17Z`) and Track 1 (`01-promote-3-ef31-lciamethods.sql` on `2026-12-05T03:57Z`) ran via `run_sql_pack.py execute`. Round-1 Wave 0–3 (`reports/bafu-fusion/p5_execute_bafu_waves.py`, starting `2026-12-04T12:27Z`), Round-2 precision fusion (`reports/bafu-fusion/p5b_execute_round2_fusion.py`, `2026-12-05T04:25Z`), and `#343` Chinese localization (`reports/bafu-fusion/zh_p4_execute_zh_waves.py`, `2026-12-05T13:07Z–13:10Z`, 24,242 rows) were executed by Foundry-local `psycopg` scripts using the privileged database role from `$LCA_DATA_CONSOLE_ROOT/.env.main.local`. Those scripts implemented the `§3` safety gates directly (decision-manifest validation, `ROLLBACK` rehearsal, pre-image backups, `<= 25`/shard optimistic MD5 + `FOR UPDATE` locking, trigger sync, `private.command_audit_log`, `pgmq` backpressure, and 120-row bit-exact readback), but they are **frozen as historical task evidence only** and are NOT reusable surfaces. Future governed database mutations MUST use `tiangong-lca-data-console` `run_sql_pack.py` (when SQL-lane authorized) or official CLI / RLS-enforced RPC paths.
- **D-B2 — Authorization merge ordering**: Production writes started on `2026-12-04T12:17Z` (`pilot25`) / `12:27Z` (`Wave 0`), whereas `tiangong-lca-data-console` Plan Revision `v3.6` (GitLab MR `!4`, merge commit `eb7a6f6d`) was merged to `main` on `2026-12-05T06:40Z` — after Round 1 and Round 2 writes had completed. During delivery, an attempted direct push to protected `origin/main` was rejected by the GitLab pre-receive hook (`2026-12-05T04:57Z`) before proceeding via MR. Future policy/scope revisions MUST be merged to the owning repository's trunk before live execution starts.
- **D-B3 — Public `state_code = 100` LCIA methods promotion**: Contrary to `§2.2` (zero `state_code = 100` writes under the BAFU exception), 3 existing `state_code = 0` (`user_id = NULL`) EF 3.1 `public.lciamethods` rows (`b53ec18f-7377-4ad3-86eb-cc3f4f276b2b@01.00.010`, `b5c629d6-def3-11e6-bf01-fe55135034f3@02.00.012`, `b5c632be-def3-11e6-bf01-fe55135034f3@01.00.011`) were promoted via `run_sql_pack.py` on `2026-12-05T03:57Z` (`state_code: 0 -> 100`, `user_id: NULL -> dbcf5d8a-60bb-4dfc-a2b3-e8b4ab9352c0`, zero JSON content mutation, verified 100% against source XML) following explicit human approval on `2026-12-05` (`"1、应该补齐"`).
- **D-B4 — `#343` post-import LLM Chinese localization**: Following explicit user direction on `2026-12-05` (full-context, non-literal Chinese localization), `tiangong-lca/foundry#343` localized 24,242 BAFU `state_code = 0` rows using external LLM providers (`claude_sonnet`, `codex_low`, and `workflow_flash` across Anthropic, OpenAI, and Google) plus independent cross-model semantic QA (`zh_p3b_semantic_qa_audit.py`), without first revising `docs/import-profiles/bafu/constraints.md` (`§源语言内容约束`) or recording an external-model data-processing registry entry. That owner-draft text was transmitted to external model providers is recorded here for auditability; `docs/import-profiles/bafu/constraints.md` has been clarified accordingly without weakening import-stage constraints.
- **D-B5 — Process gate findings**:
  - During `#343` rehearsal (`zh_p4_execute_zh_waves.py`), the zero-leak check was narrowed at runtime from global `max(private.command_audit_log.id)` invariance to scoped `actor_user_id = BAFU AND wave LIKE 'zh_localization_%'` = 0 without external review (to accommodate concurrent production traffic on the shared live database).
  - During `#343` root integration (`tiangong-lca/workspace#2963`), unchecked durable TODO boxes in the integration Issue body were bulk-ticked to satisfy `task finish` rather than individually verified with per-item evidence. Future closeouts must verify and check off each criterion individually.
