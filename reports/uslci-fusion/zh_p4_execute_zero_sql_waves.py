#!/usr/bin/env python3
"""Phase 4: Zero-SQL Phased Remote Write Executor for USLCI T4 Chinese Localization (USLCI-C-004).

100% ZERO SQL-lane writes (BAFU SQL exception is strictly non-transferable and forbidden).
Routes strictly by approved DP-T4 transport boundaries:
  - `unitgroups (6)` & `flowproperties (8)` : `@tiangong-lca/cli@0.4.0` `saveDraftDatasetRecord`
      -> official OAuth RLS `app_dataset_save_draft` (server CAS `expectedJsonOrdered`, `ruleVerification: true`).
  - `contacts (81)`, `sources (500)`, `flows (3,541)` : `@tiangong-lca/cli@0.4.0` CLI binary
      `tiangong-lca dataset <type> save --input <req.json> --json` (server CAS `expectedContent`).
  - `processes (2,098)` : `@tiangong-lca/cli@0.4.0` `saveDraftDatasetRecord`
      -> official OAuth RLS `app_dataset_save_draft` (server CAS `expectedJsonOrdered`,
      `ruleVerification: false` under bounded `process-metadata-unknown-annual.v1`, plus live
      `assertProcessFlowNameWriteAdmission` & `assertProcessAllocationWriteAdmission`).

Hard Safety Invariants:
  1. Fail-closed preflight: requires P3 0 failures, P3B DeepSeek QA 0 defects, valid <=24h
     task-authorization grant (`allow_remote_commit=true`, `sql_lane_authorized=false`), and live
     OAuth `auth whoami` verified as `5c784552-09a5-43dc-b704-b96ed3239ecd`.
  2. Hard-blocks all 3 protected `st=100` tuples and all 6 excluded legacy tuples by exact `(table, id, version)`.
  3. Persists immutable pre-image backups before any write and logs every row into ACID SQLite checkpoint
     (`zh_apply_checkpoint.sqlite`) for idempotent resume.
  4. Causal ordering strictly enforced: unitgroups -> flowproperties -> contacts -> sources -> flows -> processes.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _common  # noqa: E402
import zh_p3b_semantic_qa_deepseek as semantic_qa  # noqa: E402
from zh_p1_snapshot_and_profile import EXCLUDED_LEGACY_KEYS, PROTECTED_ST100_KEYS  # noqa: E402

EXPECTED_OWNER = _common.USLCI_EXPECTED_OWNER_USER_ID
EXPECTED_ORIGIN = "https://qgzvkongdjqiiamzbbts.supabase.co"
CLI_SAVE_TABLES = {"contacts": "contact", "sources": "source", "flows": "flow"}
EDGE_SAVE_TABLES = {"unitgroups", "flowproperties", "processes"}
DB_LOCK = threading.Lock()


def cli_bin() -> Path:
    return _common.resolve_foundry_root() / "node_modules/.bin/tiangong-lca"


def session_file_path() -> Path:
    return _common.resolve_foundry_root() / ".foundry/sessions/uslci-session.json"


def load_gz(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def run_cli(args: list[str], env: dict[str, str], timeout_s: int = 120) -> tuple[int, dict[str, Any] | None, str, str]:
    proc = subprocess.run([str(cli_bin())] + args, env=env, text=True, capture_output=True, timeout=timeout_s)
    parsed: dict[str, Any] | None = None
    out = proc.stdout.strip()
    if out:
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            i, j = out.find("{"), out.rfind("}")
            if i != -1 and j > i:
                try:
                    parsed = json.loads(out[i : j + 1])
                except json.JSONDecodeError:
                    parsed = None
    return proc.returncode, parsed, out, proc.stderr.strip()


def verify_preflight(zh_dir: Path, *, allow_dry_run: bool = False) -> tuple[str, str]:
    # 1. P3 green check
    p3_path = zh_dir / "qa/p3_verification_report.json"
    if not p3_path.is_file():
        raise RuntimeError(f"FAIL-CLOSED: missing {p3_path}")
    p3 = json.loads(p3_path.read_text(encoding="utf-8"))
    if int(p3.get("total_gate_failures", 1)) != 0:
        raise RuntimeError(f"FAIL-CLOSED: P3 verification has {p3.get('total_gate_failures')} failures")

    # 2. P3B DeepSeek QA check
    p3b_path = zh_dir / "qa/p3b_semantic_qa_100.json"
    if not p3b_path.is_file():
        raise RuntimeError(f"FAIL-CLOSED: missing {p3b_path}")
    p3b = json.loads(p3b_path.read_text(encoding="utf-8"))
    if not semantic_qa.review_current(
        p3b, semantic_qa.sample_cards(zh_dir), semantic_qa.assembled_digest(zh_dir)
    ):
        raise RuntimeError("FAIL-CLOSED: incomplete, stale or defective P3B semantic QA, rerun P3B")

    # 3. Task authorization grant (<=24h, sql_lane_authorized=false)
    if not allow_dry_run:
        auth_path = zh_dir / "evidence/task-authorization-t4-20261206.json"
        if not auth_path.is_file():
            raise RuntimeError(f"FAIL-CLOSED: missing {auth_path}")
        grant = json.loads(auth_path.read_text(encoding="utf-8"))
        if grant.get("schema") != "tiangong-foundry.task-authorization.v1":
            raise RuntimeError("FAIL-CLOSED: invalid authorization schema")
        if str(grant.get("owner_user_id") or "").lower() != EXPECTED_OWNER:
            raise RuntimeError("FAIL-CLOSED: owner_user_id mismatch")
        if not grant.get("allow_remote_commit") or grant.get("sql_lane_authorized") is not False:
            raise RuntimeError("FAIL-CLOSED: grant must have allow_remote_commit=true and sql_lane_authorized=false")
        exp = datetime.fromisoformat(str(grant["expires_at_utc"]).replace("Z", "+00:00"))
        if exp <= datetime.now(timezone.utc):
            raise RuntimeError(f"FAIL-CLOSED: task authorization expired at {grant['expires_at_utc']}")
        ev_path = Path(str(grant["user_decision_evidence_path"]))
        if hashlib.sha256(ev_path.read_bytes()).hexdigest() != str(grant["user_decision_evidence_sha256"]):
            raise RuntimeError("FAIL-CLOSED: user decision evidence SHA-256 mismatch")

    # 4. Live CLI OAuth identity verification
    sf = session_file_path()
    if not sf.is_file():
        raise RuntimeError(f"FAIL-CLOSED: missing OAuth session {sf}")
    env = dict(os.environ)
    env["TIANGONG_LCA_SESSION_FILE"] = str(sf)
    rc, resp, out, err = run_cli(["auth", "whoami", "--json"], env=env, timeout_s=45)
    if rc != 0 or not resp or resp.get("status") != "completed":
        raise RuntimeError(f"FAIL-CLOSED: auth whoami failed: {out[:300]} | {err[:300]}")
    ctx = resp.get("context") or {}
    actor_id = str((ctx.get("actor") or {}).get("id") or "").lower()
    env_origin = str(ctx.get("environment") or "").rstrip("/")
    if actor_id != EXPECTED_OWNER or env_origin != EXPECTED_ORIGIN:
        raise RuntimeError(f"FAIL-CLOSED: OAuth identity/origin mismatch: actor={actor_id}, origin={env_origin}")
    return actor_id, env_origin


def init_checkpoint_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=60, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS apply_log (
            tbl TEXT NOT NULL,
            dataset_id TEXT NOT NULL,
            version TEXT NOT NULL,
            transport TEXT NOT NULL,
            status TEXT NOT NULL,
            outcome TEXT,
            request_id TEXT NOT NULL,
            error_msg TEXT,
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (tbl, dataset_id, version)
        )
        """
    )
    conn.commit()
    return conn


def ensure_preimage_backups(zh_dir: Path) -> None:
    src_dir = zh_dir / "snapshot"
    dst_dir = zh_dir / "execution/preimages"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for tbl in ("unitgroups", "flowproperties", "contacts", "sources", "flows", "processes"):
        dst = dst_dir / f"preimage_{tbl}.jsonl.gz"
        if not dst.is_file():
            shutil.copy2(src_dir / f"uslci_{tbl}.jsonl.gz", dst)
            print(f"[backup] preserved immutable pre-image -> {dst.name}", flush=True)


def write_edge_runner_js(zh_dir: Path) -> Path:
    """Materialize the Node OAuth RLS Edge Function runner inside private workspace bin/ (zero-JS-ratchet safe)."""
    bin_dir = zh_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    js_path = bin_dir / "zh_p4_edge_apply.mjs"
    js_path.write_text(
        """#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import zlib from "node:zlib";
import { pathToFileURL } from "node:url";

const [foundryRoot, zhDir, table, idsFileArg, workersArg] = process.argv.slice(2);
const workers = Number(workersArg || 6);
const CLI_PKG_ROOT = path.join(foundryRoot, "node_modules/@tiangong-lca/cli");
const { resolveDatasetCommandTransport, saveDraftDatasetRecord } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/dataset/command.js")).href
);
const { validateProcessPayload } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/validation/process-payload-validation.js")).href
);
const { schemaForKind, collectDatasetContentIssues } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/dataset/validate.js")).href
);
const { validateSchemaWithDeepFallback } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/validation/tidas-sdk-validation.js")).href
);
const { buildDatasetValidationLayers } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/dataset/validation-layers.js")).href
);

const EXPECTED_OWNER = "5c784552-09a5-43dc-b704-b96ed3239ecd";
const EXPECTED_ORIGIN = "https://qgzvkongdjqiiamzbbts.supabase.co";
const CLI_BIN = path.join(foundryRoot, "node_modules/.bin/tiangong-lca");
const SESSION_FILE = path.join(foundryRoot, ".foundry/sessions/uslci-session.json");

const BLOCKED_KEYS = new Set([
  "contacts|0dacb2f1-0b45-5a36-9e68-041480876c0d|00.00.001",
  "flowproperties|fdfecf14-ff8a-4e17-b2b2-f938c4b5cc27|00.00.001",
  "unitgroups|da299c4d-1741-4da8-9fbd-5ccfb5e1d688|00.00.001",
  "sources|5abf3a65-636f-3169-9fa5-bb94854edfb8|00.00.001",
  "sources|66c42882-e8ef-521d-ae4a-a713e79d45a6|00.00.001",
  "flows|423e3050-f49a-303a-88a8-1ac428418f9c|00.00.001",
  "flows|4624deff-2016-41d4-b2bf-3db8dab88779|00.00.001",
  "flows|95df3205-7c00-3edd-af6e-92ff90f42999|00.00.001",
  "processes|5914757a-e60c-33c7-841c-c8b2ace2bbdc|01.00.000",
]);

function loadGz(p) {
  return zlib.gunzipSync(fs.readFileSync(p)).toString("utf8").split("\\n").filter((l) => l.trim()).map((l) => JSON.parse(l));
}

function verifyIdentity() {
  const env = { ...process.env, TIANGONG_LCA_SESSION_FILE: SESSION_FILE };
  const out = execFileSync(CLI_BIN, ["auth", "whoami", "--json"], { env, encoding: "utf8" });
  const parsed = JSON.parse(out);
  const actorId = (parsed?.context?.actor?.id || "").toLowerCase();
  const origin = String(parsed?.context?.environment || "").replace(/\\/+$/, "");
  if (actorId !== EXPECTED_OWNER || origin !== EXPECTED_ORIGIN) {
    throw new Error(`FATAL identity/origin mismatch: actor=${actorId} origin=${origin}`);
  }
  return { actorId, origin };
}

async function fetchLiveBefore(transport, tbl, id, version) {
  const origin = transport.functionsBaseUrl.replace(/\\/functions\\/v1$/, "");
  const url = `${origin}/rest/v1/${tbl}?select=id,version,state_code,user_id,json_ordered&id=eq.${id}&version=eq.${version}&user_id=eq.${EXPECTED_OWNER}&state_code=eq.0`;
  const resp = await fetch(url, {
    headers: {
      Authorization: `Bearer ${transport.accessToken}`,
      apikey: transport.publishableKey,
      Accept: "application/json",
    },
    signal: AbortSignal.timeout(30_000),
  });
  if (!resp.ok) throw new Error(`Live GET ${tbl}/${id}@${version} failed HTTP ${resp.status}`);
  const rows = await resp.json();
  if (!Array.isArray(rows) || rows.length !== 1) {
    throw new Error(`Live GET ${tbl}/${id}@${version} returned ${rows?.length} rows`);
  }
  return rows[0].json_ordered;
}

verifyIdentity();
const liveFlowGetCache = new Map();
function withFetchTimeout(input, init, timeoutMs = 60_000) {
  const existingSignal =
    init?.signal ?? (typeof input === "object" && input && "signal" in input ? input.signal : undefined);
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const signal = existingSignal ? AbortSignal.any([existingSignal, timeoutSignal]) : timeoutSignal;
  return { ...(init ?? {}), signal };
}
async function cachedReadFetch(input, init) {
  const urlStr = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
  const method = (init?.method || (typeof input === "object" && input && "method" in input ? input.method : "GET") || "GET").toUpperCase();
  if (method === "GET" && urlStr.includes("/rest/v1/flows?")) {
    if (!liveFlowGetCache.has(urlStr)) {
      const p = (async () => {
        const resp = await globalThis.fetch(input, withFetchTimeout(input, init, 30_000));
        const body = await resp.text();
        if (!resp.ok) liveFlowGetCache.delete(urlStr);
        return { status: resp.status, statusText: resp.statusText, headers: [...resp.headers.entries()], body };
      })().catch((err) => {
        liveFlowGetCache.delete(urlStr);
        throw err;
      });
      liveFlowGetCache.set(urlStr, p);
    }
    const cached = await liveFlowGetCache.get(urlStr);
    return new Response(cached.body, { status: cached.status, statusText: cached.statusText, headers: cached.headers });
  }
  return globalThis.fetch(input, withFetchTimeout(input, init, 60_000));
}

const env = { ...process.env, TIANGONG_LCA_SESSION_FILE: SESSION_FILE };
let transport = await resolveDatasetCommandTransport({ env, timeoutMs: 60_000, fetchImpl: cachedReadFetch });
let transportBuiltAt = Date.now();
async function ensureFreshTransport() {
  if (Date.now() - transportBuiltAt > 35 * 60 * 1000) {
    verifyIdentity();
    transport = await resolveDatasetCommandTransport({ env, timeoutMs: 60_000, fetchImpl: cachedReadFetch });
    transportBuiltAt = Date.now();
  }
  return transport;
}

const beforeMap = new Map();
for (const r of loadGz(path.join(zhDir, "snapshot", `uslci_${table}.jsonl.gz`))) {
  if (r.state_code === 0 && String(r.user_id || "").toLowerCase() === EXPECTED_OWNER) {
    beforeMap.set(`${r.id.toLowerCase()}@${r.version}`, r.json_ordered);
  }
}

let targets = loadGz(path.join(zhDir, "assembled", `${table}_zh.jsonl.gz`));
if (idsFileArg && idsFileArg !== "-") {
  const wanted = new Set(fs.readFileSync(idsFileArg, "utf8").split(/\\r?\\n/).map((s) => s.trim().toLowerCase()).filter(Boolean));
  targets = targets.filter((r) => wanted.has(`${r.id.toLowerCase()}@${r.version}`) || wanted.has(r.id.toLowerCase()));
}

const db = new DatabaseSync(path.join(zhDir, "execution/zh_apply_checkpoint.sqlite"));
const doneRows = db.prepare("SELECT dataset_id, version FROM apply_log WHERE tbl=? AND status='completed'").all(table);
const doneSet = new Set(doneRows.map((r) => `${String(r.dataset_id).toLowerCase()}@${r.version}`));
const pending = targets.filter((r) => !doneSet.has(`${r.id.toLowerCase()}@${r.version}`));

console.log(`[EDGE-APPLY] table=${table} total=${targets.length} already_done=${targets.length - pending.length} pending=${pending.length} workers=${workers}`);

const upsertStmt = db.prepare(`
  INSERT INTO apply_log (tbl, dataset_id, version, transport, status, outcome, request_id, error_msg, updated_at_utc)
  VALUES (?, ?, ?, 'oauth_rls_edge_save_draft', ?, ?, ?, ?, ?)
  ON CONFLICT(tbl, dataset_id, version) DO UPDATE SET
    transport=excluded.transport, status=excluded.status, outcome=excluded.outcome,
    request_id=excluded.request_id, error_msg=excluded.error_msg, updated_at_utc=excluded.updated_at_utc
`);

const t0 = Date.now();
let okCount = 0;
let failCount = 0;
let cursor = 0;
let doneCount = 0;
const ruleVerif = table === "processes" ? false : true;

async function processOne(rec) {
  const id = rec.id.toLowerCase();
  const version = rec.version;
  if (BLOCKED_KEYS.has(`${table}|${id}|${version}`)) {
    throw new Error(`HARD-BLOCKED target ${table}/${id}@${version}`);
  }
  const reqId = `uslci-t4-${table}-${id.slice(0, 8)}-${version}`;
  const doc = rec.json_ordered;

  try {
    if (table === "processes") {
      const vres = validateProcessPayload(doc, undefined, undefined, {}, []);
      const unexp = (vres.issues || []).filter(
        (i) => i.code !== "annual_supply_or_production_volume_missing" && i.code !== "flow_reference_evidence_unavailable" && i.code !== "allocation_flow_evidence_unavailable",
      );
      if (vres.validation_layers?.schema?.status !== "passed" || vres.validation_layers?.content?.status !== "passed" || vres.validation_layers?.multilingual?.status !== "passed" || unexp.length > 0) {
        throw new Error(`Local preflight rejected ${table}/${id}@${version}: ${JSON.stringify(unexp.slice(0, 2))}`);
      }
    } else {
      const kind = table === "unitgroups" ? "unitgroup" : "flowproperty";
      const { schema, entityFactory } = schemaForKind(kind);
      const outcome = validateSchemaWithDeepFallback(schema, doc, entityFactory);
      const contentIssues = collectDatasetContentIssues(doc, kind);
      const vres = buildDatasetValidationLayers(doc, outcome, [], contentIssues);
      if (vres.validation_layers?.schema?.status !== "passed" || vres.validation_layers?.multilingual?.status !== "passed") {
        throw new Error(`Local preflight rejected ${table}/${id}@${version}: ${JSON.stringify(vres.validation_layers)}`);
      }
    }

    const tr = await ensureFreshTransport();
    let expectedBefore = beforeMap.get(`${id}@${version}`) || (await fetchLiveBefore(tr, table, id, version));
    if (JSON.stringify(expectedBefore) === JSON.stringify(doc)) {
      upsertStmt.run(table, id, version, "completed", "noop_identical", reqId, null, new Date().toISOString());
      return true;
    }

    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        await saveDraftDatasetRecord({
          transport: tr,
          table,
          id,
          version,
          payload: doc,
          expectedJsonOrdered: expectedBefore,
          extraData: { ruleVerification: ruleVerif },
        });
        upsertStmt.run(table, id, version, "completed", "saved_edge_cas", reqId, null, new Date().toISOString());
        return true;
      } catch (err) {
        const msg = String(err?.message || err);
        if (attempt < 3 && (msg.includes("CONFLICT") || msg.includes("409") || msg.includes("mismatch") || msg.includes("CAS") || msg.includes("fetch") || msg.includes("502") || msg.includes("503") || msg.includes("timeout"))) {
          expectedBefore = await fetchLiveBefore(tr, table, id, version);
          if (JSON.stringify(expectedBefore) === JSON.stringify(doc)) {
            upsertStmt.run(table, id, version, "completed", "noop_already_live", reqId, null, new Date().toISOString());
            return true;
          }
          await new Promise((r) => setTimeout(r, 1500 * attempt));
          continue;
        }
        throw err;
      }
    }
  } catch (err) {
    const msg = String(err?.message || err).slice(0, 400);
    upsertStmt.run(table, id, version, "failed", "error", reqId, msg, new Date().toISOString());
    console.error(`  [FAIL] ${table}/${id}@${version}: ${msg}`);
    return false;
  }
}

async function workerLoop() {
  while (true) {
    const idx = cursor++;
    if (idx >= pending.length) break;
    const ok = await processOne(pending[idx]);
    if (ok) okCount++;
    else failCount++;
    doneCount++;
    if (doneCount % 50 === 0 || doneCount === pending.length) {
      const elapsed = (Date.now() - t0) / 1000;
      const rate = doneCount / Math.max(0.1, elapsed);
      const eta = (pending.length - doneCount) / Math.max(0.01, rate) / 60;
      console.log(`  [EDGE-APPLY ${table}] ${doneCount}/${pending.length} (${((doneCount / pending.length) * 100).toFixed(1)}%) | ok=${okCount} fail=${failCount} | ${rate.toFixed(2)}/s | ETA=${eta.toFixed(1)}m`);
    }
  }
}

await Promise.all(Array.from({ length: Math.min(workers, Math.max(1, pending.length)) }, () => workerLoop()));
console.log(`[EDGE-APPLY DONE] table=${table} ok=${okCount} fail=${failCount} elapsed=${((Date.now() - t0) / 1000).toFixed(1)}s`);
process.exit(failCount === 0 ? 0 : 1);
""",
        encoding="utf-8",
    )
    return js_path


def apply_cli_table(
    *,
    zh_dir: Path,
    conn: sqlite3.Connection,
    table: str,
    targets: list[dict[str, Any]],
    before_map: dict[tuple[str, str], dict[str, Any]],
    actor_id: str,
    env_origin: str,
    workers: int,
) -> int:
    cli_type = CLI_SAVE_TABLES[table]
    done_set = {
        (r[0].lower(), r[1])
        for r in conn.execute("SELECT dataset_id, version FROM apply_log WHERE tbl=? AND status='completed'", (table,)).fetchall()
    }
    pending = [r for r in targets if (r["id"].lower(), r["version"]) not in done_set]
    if not pending:
        print(f"[CLI-APPLY {table}] 0 pending ({len(targets)} already completed)", flush=True)
        return 0

    print(f"[CLI-APPLY {table}] starting {len(pending)}/{len(targets)} saves with {workers} workers...", flush=True)
    env_base = dict(os.environ)
    env_base["TIANGONG_LCA_SESSION_FILE"] = str(session_file_path())
    last_refresh = [time.monotonic()]
    refresh_lock = threading.Lock()

    def ensure_fresh_session() -> None:
        with refresh_lock:
            if time.monotonic() - last_refresh[0] > 35 * 60:
                rc, resp, out, err = run_cli(["auth", "whoami", "--json"], env=env_base, timeout_s=45)
                if rc != 0 or not resp or resp.get("status") != "completed":
                    raise RuntimeError(f"Session refresh failed: {out[:200]} {err[:200]}")
                last_refresh[0] = time.monotonic()

    def save_one(rec: dict[str, Any]) -> bool:
        did = rec["id"].lower()
        ver = rec["version"]
        if (table, did, ver) in PROTECTED_ST100_KEYS or (table, did, ver) in EXCLUDED_LEGACY_KEYS:
            raise RuntimeError(f"HARD-BLOCKED target {table}/{did}@{ver}")
        cand_doc = rec["json_ordered"]
        req_hash = hashlib.sha256(f"uslci-t4:{table}:{did}:{ver}".encode("utf-8")).hexdigest()[:16]
        req_id = f"uslcit4-{cli_type}-{did[:8]}-{req_hash}"

        ensure_fresh_session()
        expected = before_map.get((did, ver))
        last_err = ""
        for attempt in range(1, 4):
            try:
                if attempt > 1 or expected is None:
                    rc_g, resp_g, out_g, err_g = run_cli(
                        ["dataset", cli_type, "get", "--id", did, "--version", ver, "--json"],
                        env=env_base,
                        timeout_s=60,
                    )
                    if rc_g != 0 or not resp_g or resp_g.get("status") != "completed":
                        raise RuntimeError(f"CLI get failed: rc={rc_g} {out_g[:200]} {err_g[:200]}")
                    d = resp_g.get("data") or {}
                    row = d.get("dataset") or d.get("row") or d
                    expected = row.get("content") or row.get("json") or row.get("json_ordered")
                    st = row.get("stateCode") if "stateCode" in row else row.get("state_code")
                    uid = str(row.get("userId") or row.get("user_id") or "").lower()
                    if st is not None and int(st) != 0:
                        raise RuntimeError(f"HARD-BLOCKED live state_code={st} != 0")
                    if uid and uid != EXPECTED_OWNER:
                        raise RuntimeError(f"HARD-BLOCKED live owner={uid} != {EXPECTED_OWNER}")

                if json.dumps(expected, sort_keys=True) == json.dumps(cand_doc, sort_keys=True):
                    with DB_LOCK:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO apply_log
                            (tbl, dataset_id, version, transport, status, outcome, request_id, error_msg, updated_at_utc)
                            VALUES (?, ?, ?, 'cli_040_save', 'completed', 'noop_identical', ?, '', ?)
                            """,
                            (table, did, ver, req_id, datetime.now(timezone.utc).isoformat()),
                        )
                        conn.commit()
                    return True

                payload = {
                    "id": did,
                    "version": ver,
                    "content": cand_doc,
                    "expectedContent": expected,
                    "requestId": req_id,
                    "expectedActor": actor_id,
                    "expectedEnvironment": env_origin,
                }
                with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
                    json.dump(payload, tf, ensure_ascii=False)
                    req_path = Path(tf.name)
                try:
                    rc, resp, out, err = run_cli(
                        ["dataset", cli_type, "save", "--input", str(req_path), "--json"],
                        env=env_base,
                        timeout_s=120,
                    )
                finally:
                    req_path.unlink(missing_ok=True)

                if rc == 0 and resp and resp.get("status") in {"completed", "accepted"}:
                    with DB_LOCK:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO apply_log
                            (tbl, dataset_id, version, transport, status, outcome, request_id, error_msg, updated_at_utc)
                            VALUES (?, ?, ?, 'cli_040_save', 'completed', ?, ?, '', ?)
                            """,
                            (table, did, ver, str(resp.get("outcome") or "ok"), req_id, datetime.now(timezone.utc).isoformat()),
                        )
                        conn.commit()
                    return True
                last_err = json.dumps(resp.get("error"), ensure_ascii=False)[:350] if resp else (out[:200] + " | " + err[:200])
                if rc == 2:
                    break
                time.sleep(1.5 * attempt)
            except Exception as exc:
                last_err = str(exc)[:350]
                if "HARD-BLOCKED" in last_err:
                    break
                time.sleep(1.5 * attempt)

        with DB_LOCK:
            conn.execute(
                """
                INSERT OR REPLACE INTO apply_log
                (tbl, dataset_id, version, transport, status, outcome, request_id, error_msg, updated_at_utc)
                VALUES (?, ?, ?, 'cli_040_save', 'failed', 'error', ?, ?, ?)
                """,
                (table, did, ver, req_id, last_err, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        print(f"  [CLI-FAIL] {table}/{did}@{ver}: {last_err}", flush=True)
        return False

    t0 = time.monotonic()
    ok, fail, done = 0, 0, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(save_one, r) for r in pending]
        for fut in as_completed(futs):
            done += 1
            if fut.result():
                ok += 1
            else:
                fail += 1
            if done % 100 == 0 or done == len(pending):
                el = time.monotonic() - t0
                rate = done / max(0.1, el)
                eta = (len(pending) - done) / max(0.01, rate) / 60.0
                print(
                    f"  [CLI-APPLY {table}] {done}/{len(pending)} ({done/len(pending)*100:.1f}%) | "
                    f"ok={ok} fail={fail} | {rate:.2f}/s | ETA={eta:.1f}m",
                    flush=True,
                )
    print(f"[CLI-APPLY DONE] {table}: ok={ok} fail={fail} in {time.monotonic()-t0:.1f}s", flush=True)
    return fail


def verify_pilot_readback(zh_dir: Path, pilot_rows: dict[str, list[dict[str, Any]]]) -> None:
    pool, _ = _common.open_readonly_pool(workers=2, statement_timeout_ms=60_000)
    checked, matched = 0, 0
    mismatches = []
    for tbl, recs in pilot_rows.items():
        if not recs:
            continue
        ids = [r["id"] for r in recs]
        live = pool.query(
            f"SELECT id::text, btrim(version::text), (json = json_ordered::jsonb), json_ordered::jsonb "
            f"FROM public.{tbl} WHERE user_id = %s::uuid AND state_code = 0 AND id::text = ANY(%s)",
            (EXPECTED_OWNER, ids),
        )
        live_map = {(str(rid).lower(), str(ver)): (bool(sync), jb) for rid, ver, sync, jb in live}
        for r in recs:
            checked += 1
            got = live_map.get((r["id"].lower(), r["version"]))
            if got and got[0] and got[1] == r["json_ordered"]:
                matched += 1
            else:
                mismatches.append((tbl, r["id"], r["version"]))
    print(f"[PILOT READBACK] bit-exact matched {matched}/{checked} (mismatches={len(mismatches)})", flush=True)
    if mismatches:
        raise RuntimeError(f"PILOT READBACK FAILED on {mismatches[:5]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("pilot", "execute"), required=True)
    ap.add_argument("--cli-workers", type=int, default=8)
    ap.add_argument("--edge-workers", type=int, default=6)
    args = ap.parse_args()

    zh_dir = _common.resolve_workspace_dir("zh_localization")
    actor_id, env_origin = verify_preflight(zh_dir, allow_dry_run=False)
    print(f"[P4 PREFLIGHT PASS] actor={actor_id[:8]} origin={env_origin} mode={args.mode}", flush=True)

    ensure_preimage_backups(zh_dir)
    edge_js = write_edge_runner_js(zh_dir)
    conn = init_checkpoint_db(zh_dir / "execution/zh_apply_checkpoint.sqlite")

    asm_dir = zh_dir / "assembled"
    snap_dir = zh_dir / "snapshot"
    all_asm = {t: load_gz(asm_dir / f"{t}_zh.jsonl.gz") for t in ("unitgroups", "flowproperties", "contacts", "sources", "flows", "processes")}
    before_maps = {
        t: {(r["id"].lower(), r["version"]): r["json_ordered"] for r in load_gz(snap_dir / f"uslci_{t}.jsonl.gz") if r["state_code"] == 0}
        for t in ("contacts", "sources", "flows")
    }

    if args.mode == "pilot":
        # Pick 20 diverse processes + ALL USLCI st=0 flows referenced by those 20 processes (plus extras to >=20 flows)
        procs = all_asm["processes"]
        step = max(1, len(procs) // 20)
        pilot_procs = [procs[i * step] for i in range(20)]
        uslci_flow_by_key = {(f["id"].lower(), f["version"]): f for f in all_asm["flows"]}
        needed_flow_keys: set[tuple[str, str]] = set()
        for pr in pilot_procs:
            exs = (pr["json_ordered"]["processDataSet"].get("exchanges") or {}).get("exchange") or []
            if isinstance(exs, dict):
                exs = [exs]
            for ex in exs:
                ref = (ex or {}).get("referenceToFlowDataSet") or {}
                fk = (str(ref.get("@refObjectId") or "").lower(), str(ref.get("@version") or ""))
                if fk in uslci_flow_by_key:
                    needed_flow_keys.add(fk)
        pilot_flows = [uslci_flow_by_key[k] for k in sorted(needed_flow_keys)]
        for f in all_asm["flows"]:
            if len(pilot_flows) >= 20:
                break
            if (f["id"].lower(), f["version"]) not in needed_flow_keys:
                pilot_flows.append(f)
                needed_flow_keys.add((f["id"].lower(), f["version"]))

        pilot_sets = {
            "unitgroups": all_asm["unitgroups"][:2],
            "flowproperties": all_asm["flowproperties"][:2],
            "contacts": all_asm["contacts"][:5],
            "sources": all_asm["sources"][:10],
            "flows": pilot_flows,
            "processes": pilot_procs,
        }
        print(
            "[WAVE 0 PILOT] sizes:",
            {k: len(v) for k, v in pilot_sets.items()},
            "(includes all USLCI st=0 flows referenced by the 20 pilot processes for exact live flow-name admission)",
            flush=True,
        )
        # Apply in strict causal order
        for tbl in ("unitgroups", "flowproperties", "contacts", "sources", "flows", "processes"):
            recs = pilot_sets[tbl]
            if tbl in EDGE_SAVE_TABLES:
                ids_f = zh_dir / f"execution/pilot_{tbl}_keys.txt"
                ids_f.write_text("\n".join(f"{r['id']}@{r['version']}" for r in recs) + "\n", encoding="utf-8")
                rc = subprocess.run(
                    ["node", str(edge_js), str(_common.resolve_foundry_root()), str(zh_dir), tbl, str(ids_f), "2"],
                    check=False,
                ).returncode
                if rc != 0:
                    raise RuntimeError(f"PILOT FAILED on {tbl} (rc={rc})")
            else:
                fails = apply_cli_table(
                    zh_dir=zh_dir,
                    conn=conn,
                    table=tbl,
                    targets=recs,
                    before_map=before_maps[tbl],
                    actor_id=actor_id,
                    env_origin=env_origin,
                    workers=min(4, args.cli_workers),
                )
                if fails:
                    raise RuntimeError(f"PILOT FAILED on {tbl} ({fails} failures)")
        verify_pilot_readback(zh_dir, pilot_sets)
        print("[WAVE 0 PILOT PASS] All pilot entities live-committed and bit-exact verified!", flush=True)
        return 0

    # Full causal execution Waves 1..6: unitgroups -> flowproperties -> contacts -> sources -> flows -> processes
    for tbl in ("unitgroups", "flowproperties", "contacts", "sources", "flows", "processes"):
        if tbl in EDGE_SAVE_TABLES:
            w = 2 if tbl in ("unitgroups", "flowproperties") else args.edge_workers
            rc = subprocess.run(
                ["node", str(edge_js), str(_common.resolve_foundry_root()), str(zh_dir), tbl, "-", str(w)],
                check=False,
            ).returncode
            if rc != 0:
                raise RuntimeError(f"WAVE FAILED on {tbl} (rc={rc})")
        else:
            w = min(6, args.cli_workers) if tbl == "contacts" else args.cli_workers
            fails = apply_cli_table(
                zh_dir=zh_dir,
                conn=conn,
                table=tbl,
                targets=all_asm[tbl],
                before_map=before_maps[tbl],
                actor_id=actor_id,
                env_origin=env_origin,
                workers=w,
            )
            if fails:
                raise RuntimeError(f"WAVE FAILED on {tbl} ({fails} failures)")

    print("[P4 ALL WAVES PASS] All 6,234 active USLCI st=0 rows committed cleanly with ZERO SQL writes!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
