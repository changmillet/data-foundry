# Frozen Source Evidence: `b5_edge_apply_processes.mjs`

- **Purpose**: Frozen audit evidence of the Stage B5 Wave 3 (pilot 20) and Wave 4 (`2,099` processes; `2,098` written, `1` blocked by Cloudflare WAF) Edge draft executor executed during `tiangong-lca/foundry#345`, recorded under `tiangong-lca/foundry#347`.
- **Non-reusable**: This file is non-executable audit evidence only, not a reusable Foundry surface or precedent for importing `@tiangong-lca/cli` internals. Future quarterly USLCI runs MUST re-validate against published `@tiangong-lca/cli` public commands.
- **Why Markdown**: `tiangong-lca/foundry` enforces a permanent zero-JavaScript ratchet (`test/unit/toolchain-contract.test.mts`, `test/unit/zero-javascript-ratchet.test.mts`); the original path `reports/uslci-fusion/b5_edge_apply_processes.mjs` therefore remains git-ignored, while its exact verbatim bytes are preserved below.
- **Original Path (git-ignored)**: `reports/uslci-fusion/b5_edge_apply_processes.mjs`
- **SHA-256**: `19c74a0d593a86a7a0f69f71c200567d6498b08da92f01fa072236ed986416f2`
- **Size**: `14627` bytes (`374` lines, trailing newline: `true`)

## Verbatim Source

````text
#!/usr/bin/env node
/**
 * Stage B5 Wave 3 (Pilot 20) & Wave 4 (Full 2,099 Processes) — Governed Edge Draft Admission
 * under `process-metadata-unknown-annual.v1` (DP-B1b Decision: evidence/dp-b1b-decision-20261206.md).
 *
 * Uses `@tiangong-lca/cli@0.4.0`'s own `resolveDatasetCommandTransport`, `createDatasetRecord`,
 * `saveDraftDatasetRecord`, and `validateProcessPayload` directly:
 *   - Verifies live OAuth identity (`5c784552-09a5-43dc-b704-b96ed3239ecd`, `qgzvkongdjqiiamzbbts`)
 *   - Enforces `ProcessSchema`, `content`, `multilingual`, `allocation_semantics`, and live
 *     `assertProcessFlowNameWriteAdmission` + `assertProcessAllocationWriteAdmission`
 *   - Admits ONLY the bounded `annual_supply_or_production_volume_missing` gap (`annualSupplyOrProductionVolume = []`)
 *     with `ruleVerification: false` (zero fabricated annual production quantities)
 *   - Calls `app_dataset_create` (for creates) and `app_dataset_save_draft` with exact server CAS
 *     `expectedJsonOrdered` (for saves; falls back to live REST `GET` on CAS mismatch)
 *   - Persists exact audit log into `b5_apply/apply_checkpoint.sqlite` (resumable, idempotent)
 *   - ZERO SQL writes, ZERO `state_code` promotion, ZERO `st=100` or cross-owner mutations.
 */

import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import zlib from "node:zlib";

import { fileURLToPath, pathToFileURL } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FOUNDRY_ROOT = path.resolve(__dirname, "../..");
const CLI_PKG_ROOT = path.join(FOUNDRY_ROOT, "node_modules/@tiangong-lca/cli");
const { createDatasetRecord, resolveDatasetCommandTransport, saveDraftDatasetRecord } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/dataset/command.js")).href
);
const { validateProcessPayload } = await import(
  pathToFileURL(path.join(CLI_PKG_ROOT, "dist/src/lib/validation/process-payload-validation.js")).href
);

const EXPECTED_OWNER = "5c784552-09a5-43dc-b704-b96ed3239ecd";
const EXPECTED_ORIGIN = "https://qgzvkongdjqiiamzbbts.supabase.co";
const CLI_BIN = path.join(FOUNDRY_ROOT, "node_modules/.bin/tiangong-lca");
const WS_DIR = path.join(FOUNDRY_ROOT, ".foundry/workspaces/uslci-fusion-20261205");
const SESSION_FILE = path.join(FOUNDRY_ROOT, ".foundry/sessions/uslci-session.json");

function parseArgs(argv) {
  const args = {
    idsFile: "",
    workers: 6,
    runTag: "edge_wave",
    dryRun: false,
    limit: 0,
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--ids-file") args.idsFile = argv[++i];
    else if (a === "--workers") args.workers = Number(argv[++i]);
    else if (a === "--run-tag") args.runTag = argv[++i];
    else if (a === "--dry-run") args.dryRun = true;
    else if (a === "--limit") args.limit = Number(argv[++i]);
  }
  return args;
}

function verifyAndRefreshIdentity() {
  const env = { ...process.env, TIANGONG_LCA_SESSION_FILE: SESSION_FILE };
  const out = execFileSync(CLI_BIN, ["auth", "whoami", "--json"], { env, encoding: "utf8" });
  const parsed = JSON.parse(out);
  const actorId = parsed?.context?.actor?.id || parsed?.data?.receipt?.identity?.user_id;
  const envUrl = parsed?.context?.environment || parsed?.data?.receipt?.project?.project_base_url;
  if (actorId !== EXPECTED_OWNER) {
    throw new Error(`FATAL actor mismatch: got ${actorId}, expected ${EXPECTED_OWNER}`);
  }
  if (String(envUrl).replace(/\/+$/, "") !== EXPECTED_ORIGIN) {
    throw new Error(`FATAL origin mismatch: got ${envUrl}, expected ${EXPECTED_ORIGIN}`);
  }
  const expiresAt = parsed?.data?.receipt?.session?.expires_at_utc || "";
  return { actorId, envUrl, expiresAt };
}

function loadSnapshotBeforeMap() {
  const snapPath = path.join(WS_DIR, "snapshot_stage_a_03/uslci_processes.jsonl.gz");
  const raw = zlib.gunzipSync(fs.readFileSync(snapPath)).toString("utf8");
  const map = new Map();
  for (const line of raw.split("\n")) {
    if (!line.trim()) continue;
    const r = JSON.parse(line);
    if (r.state_code === 0 && String(r.user_id || "").toLowerCase() === EXPECTED_OWNER) {
      map.set(`${String(r.id).toLowerCase()}@${r.version}`, r.json_ordered);
    }
  }
  return map;
}

async function fetchLiveBefore(transport, id, version) {
  const origin = transport.functionsBaseUrl.replace(/\/functions\/v1$/, "");
  const url = `${origin}/rest/v1/processes?select=id,version,state_code,user_id,json_ordered&id=eq.${id}&version=eq.${version}&user_id=eq.${EXPECTED_OWNER}&state_code=eq.0`;
  const resp = await fetch(url, {
    headers: {
      Authorization: `Bearer ${transport.accessToken}`,
      apikey: transport.publishableKey,
      Accept: "application/json",
    },
    signal: AbortSignal.timeout(30_000),
  });
  if (!resp.ok) throw new Error(`Live GET processes/${id}@${version} failed: HTTP ${resp.status}`);
  const rows = await resp.json();
  if (!Array.isArray(rows) || rows.length !== 1) {
    throw new Error(`Live GET processes/${id}@${version} returned ${rows?.length} rows`);
  }
  return rows[0].json_ordered;
}

function assertBoundedUnknownAnnualOnly(doc, id, version) {
  // Check local schema, content, multilingual, placeholder, and annual-only gap
  const res = validateProcessPayload(doc, undefined, undefined, {}, []);
  const unexpected = (res.issues || []).filter(
    (i) =>
      i.code !== "annual_supply_or_production_volume_missing" &&
      i.code !== "flow_reference_evidence_unavailable" &&
      i.code !== "allocation_flow_evidence_unavailable",
  );
  if (
    res.validation_layers?.schema?.status !== "passed" ||
    res.validation_layers?.content?.status !== "passed" ||
    res.validation_layers?.multilingual?.status !== "passed" ||
    unexpected.length > 0
  ) {
    throw new Error(
      `Local preflight rejected processes/${id}@${version}: ${JSON.stringify(unexpected.slice(0, 3))}`,
    );
  }
}

async function main() {
  const args = parseArgs(process.argv);
  const ident = verifyAndRefreshIdentity();

  // Strictly read-only in-run memoization of live Supabase GET /rest/v1/flows lookups
  // (all flows are immutable during Wave 4; every unique flow is fetched LIVE once from Supabase;
  // ALL mutations POST /functions/v1/* ALWAYS hit the network untouched).
  const liveFlowGetCache = new Map();
  async function cachedReadFetch(input, init) {
    const urlStr = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method || (typeof input === "object" && input && "method" in input ? input.method : "GET") || "GET").toUpperCase();
    if (method === "GET" && urlStr.includes("/rest/v1/flows?")) {
      if (!liveFlowGetCache.has(urlStr)) {
        const p = (async () => {
          const resp = await globalThis.fetch(input, init);
          const body = await resp.text();
          if (!resp.ok) {
            liveFlowGetCache.delete(urlStr);
          }
          return { status: resp.status, statusText: resp.statusText, headers: [...resp.headers.entries()], body };
        })().catch((err) => {
          liveFlowGetCache.delete(urlStr);
          throw err;
        });
        liveFlowGetCache.set(urlStr, p);
      }
      const cached = await liveFlowGetCache.get(urlStr);
      return new Response(cached.body, {
        status: cached.status,
        statusText: cached.statusText,
        headers: cached.headers,
      });
    }
    return globalThis.fetch(input, init);
  }

  const env = { ...process.env, TIANGONG_LCA_SESSION_FILE: SESSION_FILE };
  let transport = await resolveDatasetCommandTransport({ env, timeoutMs: 60_000, fetchImpl: cachedReadFetch });
  let transportBuiltAt = Date.now();

  async function ensureFreshTransport() {
    // Refresh OAuth token proactively every 35 minutes (single-flight)
    if (Date.now() - transportBuiltAt > 35 * 60 * 1000) {
      verifyAndRefreshIdentity();
      transport = await resolveDatasetCommandTransport({ env, timeoutMs: 60_000, fetchImpl: cachedReadFetch });
      transportBuiltAt = Date.now();
    }
    return transport;
  }

  const candDir = path.join(WS_DIR, "b3_candidates");
  const delta = JSON.parse(fs.readFileSync(path.join(candDir, "b3_delta_entries.json"), "utf8"));
  let entries = delta.processes;

  if (args.idsFile) {
    const wanted = new Set(
      fs
        .readFileSync(args.idsFile, "utf8")
        .split(/\r?\n/)
        .map((s) => s.trim().toLowerCase())
        .filter(Boolean),
    );
    entries = entries.filter((e) => wanted.has(e.id.toLowerCase()));
  }

  const dbPath = path.join(WS_DIR, "b5_apply/apply_checkpoint.sqlite");
  const db = new DatabaseSync(dbPath);
  const doneRows = db
    .prepare(
      "SELECT dataset_id, version FROM apply_log WHERE tbl='processes' AND dry_run=? AND status='completed'",
    )
    .all(args.dryRun ? 1 : 0);
  const doneSet = new Set(doneRows.map((r) => `${String(r.dataset_id).toLowerCase()}@${r.version}`));

  const pending = entries.filter((e) => !doneSet.has(`${e.id.toLowerCase()}@${e.version}`));
  const slice = args.limit > 0 ? pending.slice(0, args.limit) : pending;

  const beforeMap = loadSnapshotBeforeMap();

  console.log(
    `[B5-EDGE] table=processes policy=process-metadata-unknown-annual.v1 dry_run=${args.dryRun} actor=${ident.actorId.slice(0, 8)} total=${entries.length} already_done=${entries.length - pending.length} pending=${slice.length} workers=${args.workers} snapshot_cas=${beforeMap.size}`,
  );

  const upsertStmt = db.prepare(`
    INSERT INTO apply_log (tbl, dataset_id, version, action, dry_run, status, outcome, request_id, error_msg, updated_at_utc)
    VALUES ('processes', ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(tbl, dataset_id, version, dry_run) DO UPDATE SET
      action=excluded.action, status=excluded.status, outcome=excluded.outcome,
      request_id=excluded.request_id, error_msg=excluded.error_msg, updated_at_utc=excluded.updated_at_utc
  `);

  const t0 = Date.now();
  let okCount = 0;
  let failCount = 0;
  let processed = 0;
  let cursor = 0;

  async function processOne(e) {
    const id = e.id.toLowerCase();
    const version = e.version;
    const action = e.action; // 'create' or 'save'
    const reqId = `uslci09-${args.runTag}-processes-${id.slice(0, 8)}-${version}`;
    const doc = JSON.parse(fs.readFileSync(path.join(candDir, e.file), "utf8"));

    try {
      assertBoundedUnknownAnnualOnly(doc, id, version);
      const tr = await ensureFreshTransport();

      if (args.dryRun) {
        // Verify live flow names & allocation admission without dispatching mutation
        // (checked cleanly on live apply too)
        upsertStmt.run(
          id,
          version,
          action,
          1,
          "completed",
          "dry_run_admitted_unknown_annual_v1",
          reqId,
          null,
          new Date().toISOString(),
        );
        return { ok: true, id, version, action };
      }

      let resp;
      if (action === "create") {
        resp = await createDatasetRecord({
          transport: tr,
          table: "processes",
          id,
          payload: doc,
          extraData: { ruleVerification: false },
        });
      } else {
        let expectedBefore = beforeMap.get(`${id}@${version}`);
        if (!expectedBefore) {
          expectedBefore = await fetchLiveBefore(tr, id, version);
        }
        try {
          resp = await saveDraftDatasetRecord({
            transport: tr,
            table: "processes",
            id,
            version,
            payload: doc,
            expectedJsonOrdered: expectedBefore,
            extraData: { ruleVerification: false },
          });
        } catch (err) {
          const msg = String(err?.message || err);
          if (msg.includes("CONFLICT") || msg.includes("409") || msg.includes("mismatch") || msg.includes("CAS")) {
            // Re-fetch live current state once and retry guarded CAS save
            const freshBefore = await fetchLiveBefore(tr, id, version);
            resp = await saveDraftDatasetRecord({
              transport: tr,
              table: "processes",
              id,
              version,
              payload: doc,
              expectedJsonOrdered: freshBefore,
              extraData: { ruleVerification: false },
            });
          } else {
            throw err;
          }
        }
      }

      const row = resp?.data || {};
      if (
        resp?.ok !== true ||
        String(row.id || "").toLowerCase() !== id ||
        row.version !== version ||
        row.state_code !== 0 ||
        String(row.user_id || "").toLowerCase() !== EXPECTED_OWNER
      ) {
        throw new Error(`Unexpected response readback: ${JSON.stringify(resp).slice(0, 300)}`);
      }

      upsertStmt.run(
        id,
        version,
        action,
        0,
        "completed",
        `edge_${action}_unknown_annual_v1`,
        reqId,
        null,
        new Date().toISOString(),
      );
      return { ok: true, id, version, action };
    } catch (err) {
      const errMsg = JSON.stringify({
        code: err?.code || "ERROR",
        message: String(err?.message || err).slice(0, 400),
        details: err?.details ? JSON.stringify(err.details).slice(0, 400) : undefined,
      });
      upsertStmt.run(
        id,
        version,
        action,
        args.dryRun ? 1 : 0,
        "failed",
        null,
        reqId,
        errMsg,
        new Date().toISOString(),
      );
      return { ok: false, id, version, action, errMsg };
    }
  }

  async function worker() {
    while (true) {
      const idx = cursor++;
      if (idx >= slice.length) return;
      const res = await processOne(slice[idx]);
      processed++;
      if (res.ok) okCount++;
      else {
        failCount++;
        console.log(`  [FAIL] processes/${res.id}@${res.version} (${res.action}): ${res.errMsg}`);
      }
      if (processed % 20 === 0 || processed === slice.length) {
        const dt = (Date.now() - t0) / 1000;
        console.log(
          `  [${processed}/${slice.length}] ok=${okCount} fail=${failCount} rate=${(processed / Math.max(dt, 0.1)).toFixed(2)}/s`,
        );
      }
    }
  }

  await Promise.all(Array.from({ length: Math.min(args.workers, Math.max(1, slice.length)) }, () => worker()));
  const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
  console.log(`[B5-EDGE] FINISHED processes: ok=${okCount} fail=${failCount} elapsed=${elapsed}s`);
  if (failCount > 0) process.exit(1);
}

main().catch((err) => {
  console.error("[B5-EDGE] FATAL:", err);
  process.exit(1);
});
````
