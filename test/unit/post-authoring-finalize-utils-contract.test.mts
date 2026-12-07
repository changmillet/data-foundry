import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createIdentityPreflightRunCommands } from "../../src/commands/identity-preflight-run.ts";
import { bundleRowTypes } from "../../src/lib/bundle-row-types.ts";
import { createDecisionTaskUtils } from "../../src/lib/decision-task-utils.ts";
import { parseScalar } from "../../src/lib/foundry-args.ts";
import { createFoundryRuntimeUtils } from "../../src/lib/foundry-runtime-utils.ts";
import { createIdentityPreflightArtifactUtils } from "../../src/lib/identity-preflight-artifacts.ts";
import { createPostAuthoringFinalizeUtils } from "../../src/lib/post-authoring-finalize-utils.ts";
import { createTidasRowUtils } from "../../src/lib/tidas-row-utils.ts";
import { testAuthIdentityReceipt } from "../fixtures/auth-identity-receipt.ts";

type JsonObject = Record<string, unknown>;

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(testDir, "..", "..");

function asText(value: unknown): string {
  return value === null || value === undefined ? "" : String(value).trim();
}

function ensureArray<T>(value: T | T[] | null | undefined): T[] {
  if (Array.isArray(value)) return value;
  return value === null || value === undefined ? [] : [value];
}

function writeJsonLines(filePath: string, rows: unknown[]): void {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(
    filePath,
    rows.map((row) => JSON.stringify(row)).join("\n") + (rows.length ? "\n" : ""),
  );
}

function readJsonLines(filePath: string | null): JsonObject[] {
  if (!filePath || !fs.existsSync(filePath)) return [];
  const text = fs.readFileSync(filePath, "utf8").trim();
  return text ? text.split(/\r?\n/u).map((line) => JSON.parse(line) as JsonObject) : [];
}

function withTempRoot(name: string, run: (root: string) => void): void {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), `foundry-${name}-`));
  try {
    run(root);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

function createHarness(root: string) {
  const queueCalls: JsonObject[] = [];
  const resolveRepoPath = (value: unknown) => {
    const text = asText(value);
    if (!text) return null;
    return path.isAbsolute(text) ? path.resolve(text) : path.resolve(root, text);
  };
  const utils = createPostAuthoringFinalizeUtils({
    asText,
    booleanOption(value: unknown) {
      return value === true || value === "true" || value === "1";
    },
    cliWrapperCommands: {
      runDatasetCurationQueueBuild(options: JsonObject) {
        queueCalls.push(options);
        return {
          status: "ready",
          files: {
            manifest: path.join(String(options.outDir), "outputs/curation-queue-manifest.json"),
          },
        };
      },
    },
    countRowsFile(filePath: string) {
      return readJsonLines(filePath).length;
    },
    datasetIdentity(row: JsonObject, type: string) {
      const rootKey = `${type}DataSet`;
      const root = (row[rootKey] ?? row) as JsonObject;
      return {
        id: asText(root.id ?? row.id),
        version: asText(root.version ?? row.version) || "00.00.001",
      };
    },
    ensureArray,
    fileExists(filePath: string | null) {
      return Boolean(filePath && fs.existsSync(filePath));
    },
    identityPreflightCommands: {
      identityPreflightRunIndexPath() {
        return null;
      },
      runDatasetIdentityPreflightRequestsBuild() {
        throw new Error("unexpected request build");
      },
      runDatasetIdentityPreflightIndexMerge() {
        throw new Error("unexpected index merge");
      },
      runDatasetIdentityPreflightRun() {
        throw new Error("unexpected preflight run");
      },
    },
    identityReferenceRewriteIndexPath() {
      return null;
    },
    normalizedList(value: unknown) {
      return ensureArray(value).flatMap((entry) =>
        typeof entry === "string"
          ? entry
              .split(",")
              .map((part) => part.trim())
              .filter(Boolean)
          : [],
      );
    },
    readRowsFile: readJsonLines,
    referenceShortDescription(reference: JsonObject) {
      return asText(reference["common:shortDescription"]);
    },
    repoRelativeMaybe(filePath: string | null) {
      return filePath ? path.relative(root, filePath).split(path.sep).join("/") : null;
    },
    resolveRepoPath,
    unique<T>(values: T[]) {
      return [...new Set(values)];
    },
    writeJsonLines,
  });
  return { queueCalls, resolveRepoPath, utils };
}

test("finalize rewrite discovery preserves configured and nearest-sibling priority", () => {
  withTempRoot("finalize-rewrite-discovery", (root) => {
    const rowsFile = path.join(root, "scope/rows/processes.jsonl");
    const nearestSource = path.join(root, "scope/rows/source-reference-rewrites.jsonl");
    const parentSource = path.join(root, "scope/source-reference-rewrites.jsonl");
    const nearestIdentity = path.join(root, "scope/rows/identity-flow-reference-rewrites.jsonl");
    const configured = path.join(root, "configured.jsonl");
    for (const file of [rowsFile, nearestSource, parentSource, nearestIdentity, configured]) {
      writeJsonLines(file, [{ file }]);
    }
    const { utils } = createHarness(root);
    assert.equal(utils.sourceReferenceRewritesFileForRowsFile(rowsFile), nearestSource);
    assert.equal(
      utils.sourceReferenceRewritesFileForRowsFile(rowsFile, {
        sourceReferenceRewrites: configured,
      }),
      configured,
    );
    assert.equal(utils.identityReferenceRewritesFileForRowsFile(rowsFile), nearestIdentity);
    fs.rmSync(nearestSource);
    assert.equal(utils.sourceReferenceRewritesFileForRowsFile(rowsFile), parentSource);
    assert.equal(utils.sourceReferenceRewritesFileForRowsFile(null), null);
  });
});

test("finalize auto queue preserves identity dedupe, process reference order, and exact owner inputs", () => {
  withTempRoot("finalize-auto-queue", (root) => {
    const rowsFile = path.join(root, "scope/processes.jsonl");
    const cleanedRowsFile = path.join(root, "scope/processes.cleaned.jsonl");
    const flowsFile = path.join(root, "scope/flows.jsonl");
    const supportFile = path.join(root, "scope/support.jsonl");
    writeJsonLines(rowsFile, [{ processDataSet: { id: "process-1", version: "01.00.000" } }]);
    writeJsonLines(flowsFile, [{ flowDataSet: { id: "flow-local", version: "01.00.000" } }]);
    writeJsonLines(supportFile, [{ sourceDataSet: { id: "source-1" } }]);
    writeJsonLines(cleanedRowsFile, [
      {
        processDataSet: {
          id: "process-1",
          version: "01.00.000",
          exchanges: {
            exchange: [
              {
                referenceToFlowDataSet: {
                  "@refObjectId": "flow-local",
                  "@version": "01.00.000",
                },
              },
              {
                referenceToFlowDataSet: {
                  "@refObjectId": "flow-remote-b",
                  "@version": "02.00.000",
                  "common:shortDescription": "Remote B",
                },
              },
              {
                referenceToFlowDataSet: {
                  "@refObjectId": "flow-remote-a",
                  "@version": "03.00.000",
                  "common:shortDescription": "Remote A",
                },
              },
            ],
          },
        },
      },
    ]);
    const outDir = path.join(root, "finalize");
    const { queueCalls, utils } = createHarness(root);
    const stage = utils.runFinalizeAutoCurationQueue({
      datasetType: "process",
      rowsFile,
      cleanedRowsFile,
      outDir,
      options: { flows: flowsFile },
      fullContextRequirement: true,
      identityReferenceRewriteStage: {
        rewrite_rows: [
          { canonical: { ref_object_id: "flow-reuse", version: "04.00.000" } },
          { canonical: { refObjectId: "flow-reuse", version: "04.00.000" } },
          { canonical: { id: "flow-reuse-2" } },
        ],
      },
    });
    assert.equal(stage.status, "ready");
    assert.equal(queueCalls.length, 1);
    const call = queueCalls[0];
    assert.equal(call.processes, cleanedRowsFile);
    assert.equal(call.flows, flowsFile);
    assert.deepEqual(call.support, [supportFile]);
    const externalFiles = call.externalFlowRef as string[];
    assert.equal(externalFiles.length, 2);
    assert.deepEqual(
      readJsonLines(externalFiles[0]).map((row) => [row.id, row.version]),
      [
        ["flow-reuse", "04.00.000"],
        ["flow-reuse-2", "00.00.001"],
      ],
    );
    const processRefs = readJsonLines(externalFiles[1]);
    assert.deepEqual(
      processRefs.map((row) => [row.id, row.version]),
      [
        ["flow-remote-b", "02.00.000"],
        ["flow-remote-a", "03.00.000"],
      ],
    );
    assert.deepEqual((processRefs[0].references as JsonObject[])[0], {
      process_id: "process-1",
      process_version: "01.00.000",
      row_index: 0,
      path: "processDataSet.exchanges.exchange.1.referenceToFlowDataSet",
    });
  });
});

test("finalize identity preflight stays no-op unless requested and fails closed without an index", () => {
  withTempRoot("finalize-preflight", (root) => {
    const rowsFile = path.join(root, "rows.jsonl");
    writeJsonLines(rowsFile, [{ flowDataSet: { id: "flow-1" } }]);
    const { utils } = createHarness(root);
    assert.deepEqual(
      utils.runFinalizeIdentityPreflightStage({ rowsFile, outDir: root, options: {} }),
      {
        stage: "identity_preflight_run",
        status: "not_requested",
        report: null,
        report_file: null,
      },
    );
    assert.throws(
      () =>
        utils.runFinalizeIdentityPreflightStage({
          rowsFile,
          outDir: root,
          options: { runIdentityPreflight: true, type: "flow" },
        }),
      /requires --identity-preflight-index/u,
    );
  });
});

test("post-authoring finalize utils exist only as zero-escape native TypeScript", () => {
  const typedPath = path.join(repoRoot, "src/lib/post-authoring-finalize-utils.ts");
  assert.equal(fs.existsSync(typedPath), true);
  assert.equal(fs.existsSync(typedPath.replace(/\.ts$/u, ".mjs")), false);
  const source = fs.readFileSync(typedPath, "utf8");
  assert.doesNotMatch(source, /\bas\s+any\b|:\s*any\b|\bany\s*\[\]|<\s*any\b|,\s*any\s*>/u);
  assert.doesNotMatch(source, /@ts-(?:no)?check|@ts-ignore/u);
});

test("post-authoring finalize utils consumers target the typed owner", () => {
  for (const consumer of [
    "src/dev-cli.ts",
    "test/unit/finalize-resolution-reuse-seed.test.mts",
    "test/unit/post-authoring-finalize-utils-contract.test.mts",
  ]) {
    const source = fs.readFileSync(path.join(repoRoot, consumer), "utf8");
    assert.match(source, /(?:lib\/|scripts\/lib\/)post-authoring-finalize-utils\.ts/u);
    assert.doesNotMatch(source, /(?:lib\/|scripts\/lib\/)post-authoring-finalize-utils\.mjs/u);
  }
});

test("finalize identity preflight skips parallel sharding in dry-run mode", () => {
  withTempRoot("finalize-preflight-dry-run", (root) => {
    const rowsFile = path.join(root, "rows.jsonl");
    const indexFile = path.join(root, "identity-preflight-requests.jsonl");
    const req1 = path.join(root, "req-1.json");
    const req2 = path.join(root, "req-2.json");
    const flow1 = { flowDataSet: { id: "flow-1", version: "00.00.001" } };
    const flow2 = { flowDataSet: { id: "flow-2", version: "00.00.001" } };
    writeJsonLines(rowsFile, [flow1, flow2]);
    fs.writeFileSync(req1, JSON.stringify({ target: flow1 }));
    fs.writeFileSync(req2, JSON.stringify({ target: flow2 }));
    writeJsonLines(indexFile, [
      {
        dataset_type: "flow",
        dataset_id: "flow-1",
        dataset_version: "00.00.001",
        request_file: req1,
      },
      {
        dataset_type: "flow",
        dataset_id: "flow-2",
        dataset_version: "00.00.001",
        request_file: req2,
      },
    ]);
    const runCalls: JsonObject[] = [];
    const utils = createPostAuthoringFinalizeUtils({
      executionEnvironment: { ...process.env, IDENTITY_PREFLIGHT_CONCURRENCY: "4" },
      asText,
      booleanOption: (value) => value === true || value === "true" || value === "1",
      cliWrapperCommands: {
        runDatasetCurationQueueBuild() {
          throw new Error("unexpected queue build");
        },
      },
      countRowsFile: (filePath) => readJsonLines(filePath).length,
      datasetIdentity: (row, type) => {
        const rootObj = (row[`${type}DataSet`] ?? row) as JsonObject;
        return { id: asText(rootObj.id), version: asText(rootObj.version) || "00.00.001" };
      },
      ensureArray,
      fileExists: (filePath) => Boolean(filePath && fs.existsSync(filePath)),
      identityPreflightCommands: {
        identityPreflightRunIndexPath: () => indexFile,
        runDatasetIdentityPreflightRequestsBuild: () => {
          throw new Error("unexpected refresh");
        },
        runDatasetIdentityPreflightIndexMerge: () => {
          throw new Error("unexpected merge");
        },
        runDatasetIdentityPreflightRun: (opts) => {
          runCalls.push(opts);
          return { status: "planned", files: {} };
        },
      },
      identityReferenceRewriteIndexPath: () => null,
      normalizedList: () => [],
      readRowsFile: readJsonLines,
      referenceShortDescription: () => "",
      repoRelativeMaybe: (filePath) => filePath,
      resolveRepoPath: (value) => (value ? path.resolve(root, String(value)) : null),
      unique: (values) => [...new Set(values)],
      writeJsonLines,
    });
    const outDir = path.join(root, "finalize-out");
    const stage = utils.runFinalizeIdentityPreflightStage({
      rowsFile,
      outDir,
      options: {
        runIdentityPreflight: true,
        type: "flow",
        identityPreflightDryRun: true,
        allowStaleIdentityPreflight: true,
      },
    });
    assert.equal(stage.status, "planned");
    const shards = stage.parallel_shards as JsonObject;
    assert.equal(shards.sharded, false);
    assert.equal(shards.skipped_reason, "dry_run");
    assert.equal(fs.existsSync(path.join(outDir, "identity-preflight-run-parallel")), false);
    assert.equal(runCalls.length, 1);
    assert.equal(runCalls[0].dryRun, true);
  });
});

test("parallel sharded identity preflight forwards auth options and executes each create_new flow only once", async () => {
  const caseRoot = path.join(
    repoRoot,
    "tmp",
    `finalize-preflight-shards-${process.pid}-${Date.now()}`,
  );
  fs.rmSync(caseRoot, { recursive: true, force: true });
  try {
    const projectRef = "qgzvkongdjqiiamzbbts";
    const userId = "c536ee37-64ab-427b-b7e3-4e2bb4fdffb7";
    const fakeCli = path.join(caseRoot, "bin", "fake-cli.cjs");
    const callLog = path.join(caseRoot, "cli-calls.jsonl");
    const authReceiptFile = path.join(caseRoot, "auth-receipt.json");
    fs.mkdirSync(path.dirname(fakeCli), { recursive: true });
    fs.writeFileSync(
      authReceiptFile,
      JSON.stringify(testAuthIdentityReceipt({ projectRef, userId })),
    );
    fs.writeFileSync(
      fakeCli,
      `#!/usr/bin/env node
const fs = require("node:fs");
const path = require("node:path");
const args = process.argv.slice(2);
const outDir = args[args.indexOf("--out-dir") + 1];
const input = args[args.indexOf("--input") + 1];
const req = JSON.parse(fs.readFileSync(input, "utf8"));
fs.appendFileSync(process.env.FAKE_CALL_LOG, JSON.stringify({ id: req.target.id }) + "\\n");
fs.mkdirSync(path.join(outDir, "outputs"), { recursive: true });
const report = {
  schema_version: 1,
  status: "passed",
  decision: "create_new",
  candidates: [],
  ok: true,
};
const file = path.join(outDir, "outputs", "identity-decision.json");
fs.writeFileSync(file, JSON.stringify(report, null, 2) + "\\n");
const future = new Date(Date.now() + 5);
fs.utimesSync(file, future, future);
process.stdout.write(JSON.stringify(report) + "\\n");
`,
    );
    fs.chmodSync(fakeCli, 0o755);

    const flowIds = [
      "11111111-1111-4111-8111-111111111111",
      "22222222-2222-4222-8222-222222222222",
      "33333333-3333-4333-8333-333333333333",
      "44444444-4444-4444-8444-444444444444",
    ];
    const rowsFile = path.join(caseRoot, "flows.jsonl");
    const indexFile = path.join(caseRoot, "identity-preflight-requests.jsonl");
    const rows: JsonObject[] = [];
    const indexRows: JsonObject[] = [];
    for (const id of flowIds) {
      const target = {
        flowDataSet: {
          flowInformation: { dataSetInformation: { "common:UUID": id } },
          administrativeInformation: {
            publicationAndOwnership: { "common:dataSetVersion": "00.00.001" },
          },
        },
        id,
      };
      rows.push(target);
      const reqFile = path.join(caseRoot, "requests", `${id}.json`);
      const outDir = path.join(caseRoot, "search", id);
      const reqText = `${JSON.stringify({ schema_version: 1, target }, null, 2)}\n`;
      fs.mkdirSync(path.dirname(reqFile), { recursive: true });
      fs.writeFileSync(reqFile, reqText);
      indexRows.push({
        dataset_type: "flow",
        dataset_id: id,
        dataset_version: "00.00.001",
        target_sha256: createHash("sha256").update(JSON.stringify(target)).digest("hex"),
        request_bytes_sha256: createHash("sha256").update(reqText).digest("hex"),
        request_file: path.relative(repoRoot, reqFile),
        output_dir: path.relative(repoRoot, outDir),
        expected_report_file: path.relative(
          repoRoot,
          path.join(outDir, "outputs", "identity-decision.json"),
        ),
      });
    }
    writeJsonLines(rowsFile, rows);
    writeJsonLines(indexFile, indexRows);

    const prevCliBin = process.env.TIANGONG_LCA_CLI_BIN;
    process.env.TIANGONG_LCA_CLI_BIN = fakeCli;
    try {
      const shardEnv: NodeJS.ProcessEnv = {
        ...process.env,
        IDENTITY_PREFLIGHT_CONCURRENCY: "2",
        TIANGONG_LCA_CLI_BIN: fakeCli,
        FOUNDRY_VERIFIED_PROJECT_REF: projectRef,
        FOUNDRY_VERIFIED_USER_ID: userId,
        FAKE_CALL_LOG: callLog,
      };
      const runtime = createFoundryRuntimeUtils({ parseScalar, repoRoot });
      const tidasRows = createTidasRowUtils({ ...runtime, bundleRowTypes });
      const base = {
        ...runtime,
        ...tidasRows,
        repoRoot,
        bundleRowTypes,
        executionEnvironment: shardEnv,
      };
      const decisionTasks = createDecisionTaskUtils(base);
      const identityPreflightArtifacts = createIdentityPreflightArtifactUtils({
        ...base,
        ...decisionTasks,
        collectSourceTracePayloads: () => [],
        flowNameParts: () => ({}),
        processAuthoringContextFromTrace: () => ({}),
        processSourceClassificationSummary: () => ({}),
        sourceTraceLocationCode: () => null,
      });
      const identityPreflightCommands = createIdentityPreflightRunCommands({
        ...base,
        ...decisionTasks,
        ...identityPreflightArtifacts,
      });
      const utils = createPostAuthoringFinalizeUtils({
        ...base,
        cliWrapperCommands: {
          runDatasetCurationQueueBuild() {
            throw new Error("unexpected queue build");
          },
        },
        identityPreflightCommands,
        identityReferenceRewriteIndexPath: () => null,
        referenceShortDescription: () => "",
      });
      const finalizeOut = path.join(caseRoot, "finalize");
      const preflightStage = utils.runFinalizeIdentityPreflightStage({
        rowsFile,
        outDir: finalizeOut,
        options: {
          type: "flow",
          runIdentityPreflight: true,
          allowStaleIdentityPreflight: true,
          identityPreflightIndex: path.relative(repoRoot, indexFile),
          authReceipt: path.relative(repoRoot, authReceiptFile),
          expectedProjectRef: projectRef,
          expectedUserId: userId,
        },
      });
      assert.equal(preflightStage.status, "completed", JSON.stringify(preflightStage));
      const shardInfo = preflightStage.parallel_shards as JsonObject;
      assert.equal(shardInfo.sharded, true);
      assert.equal(shardInfo.shards, 2);
      assert.equal(shardInfo.completed_manifests, 4);
      const reportCounts = ((preflightStage.report as JsonObject).counts ?? {}) as JsonObject;
      assert.equal(reportCounts.skipped_bound_execution, 4);
      assert.equal(reportCounts.completed, 0);
      const calls = readJsonLines(callLog)
        .map((row) => String(row.id))
        .sort();
      assert.deepEqual(
        calls,
        flowIds,
        "each create_new flow must be searched exactly once across shards and parent run",
      );
    } finally {
      if (prevCliBin === undefined) delete process.env.TIANGONG_LCA_CLI_BIN;
      else process.env.TIANGONG_LCA_CLI_BIN = prevCliBin;
    }
  } finally {
    fs.rmSync(caseRoot, { recursive: true, force: true });
  }
});
