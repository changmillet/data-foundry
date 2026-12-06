import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { sha256Text } from "../../src/lib/identity-preflight-proof.ts";
import {
  createIdentityPreflightSeedManifest,
  validateBoundSeedExecutionProof,
} from "../../src/lib/identity-preflight-seed-proof.ts";
import { sha256Json } from "../../src/lib/import-curation/internal/hash-utils.ts";
import { createPostAuthoringFinalizeUtils } from "../../src/lib/post-authoring-finalize-utils.ts";

// Minimal dependency stubs: preseedResolutionReuseDecisions only uses
// asText / resolveRepoPath / fileExists / readRowsFile (plus node fs/path).
function makeUtils() {
  const dependencies = {
    asText: (value: unknown) => (value == null ? "" : String(value)).trim(),
    fileExists: (filePath: unknown) => typeof filePath === "string" && fs.existsSync(filePath),
    readRowsFile: (filePath: string) =>
      fs
        .readFileSync(filePath, "utf8")
        .split(/\r?\n/u)
        .filter(Boolean)
        .map((line) => JSON.parse(line) as unknown),
    resolveRepoPath: (filePath: unknown) => (filePath ? path.resolve(String(filePath)) : null),
  } as unknown as Parameters<typeof createPostAuthoringFinalizeUtils>[0];
  return createPostAuthoringFinalizeUtils(dependencies);
}

function writeJsonl(file: string, rows: readonly unknown[]): void {
  fs.writeFileSync(file, rows.map((row) => JSON.stringify(row)).join("\n") + "\n");
}

function withReuseMapEnv<T>(value: string | null, fn: () => T): T {
  const prior = process.env.IDENTITY_PREFLIGHT_REUSE_MAP;
  if (value === null) {
    delete process.env.IDENTITY_PREFLIGHT_REUSE_MAP;
  } else {
    process.env.IDENTITY_PREFLIGHT_REUSE_MAP = value;
  }
  try {
    return fn();
  } finally {
    if (prior === undefined) delete process.env.IDENTITY_PREFLIGHT_REUSE_MAP;
    else process.env.IDENTITY_PREFLIGHT_REUSE_MAP = prior;
  }
}

test("preseedResolutionReuseDecisions refuses unbound synthetic execution evidence", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ws-reuse-seed-"));
  try {
    const reuseMap = path.join(dir, "exchange-reference-rewrites.jsonl");
    writeJsonl(reuseMap, [
      {
        source_flow_id: "flow-reused",
        canonical_flow_id: "canon-1",
        canonical_flow_version: "03.00.004",
      },
      // duplicate source row must be ignored (first wins)
      { source_flow_id: "flow-reused", canonical_flow_id: "canon-DUP" },
    ]);

    const reusedReport = path.join(dir, "reports", "flow-reused.json");
    const mintedReport = path.join(dir, "reports", "flow-new.json");
    const existingReport = path.join(dir, "reports", "flow-existing.json");
    fs.mkdirSync(path.dirname(existingReport), { recursive: true });
    fs.writeFileSync(existingReport, JSON.stringify({ status: "blocked", decision: "real" }));

    const index = path.join(dir, "index.jsonl");
    writeJsonl(index, [
      {
        dataset_type: "flow",
        dataset_id: "flow-reused",
        dataset_version: "20.25.001",
        expected_report_file: reusedReport,
      },
      // a flow in the map that already has a decision file → must NOT be clobbered
      {
        dataset_type: "flow",
        dataset_id: "flow-existing",
        dataset_version: "20.25.001",
        expected_report_file: existingReport,
      },
      // a flow with NO map entry → left pending (searched normally)
      {
        dataset_type: "flow",
        dataset_id: "flow-new",
        dataset_version: "20.25.001",
        expected_report_file: mintedReport,
      },
      // a non-flow row → ignored
      { dataset_type: "process", dataset_id: "proc-1", expected_report_file: reusedReport },
    ]);

    const utils = makeUtils();
    const result = withReuseMapEnv(reuseMap, () =>
      utils.preseedResolutionReuseDecisions({ index }),
    );

    assert.deepEqual(result, {
      enabled: false,
      seeded: 0,
      reason: "bound_library_resolution_seed_manifest_required",
    });
    assert.equal(fs.existsSync(reusedReport), false);

    // The existing decision was preserved (not clobbered).
    assert.equal(JSON.parse(fs.readFileSync(existingReport, "utf8")).decision, "real");
    // The unmatched flow was left pending (no file written).
    assert.equal(fs.existsSync(mintedReport), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("preseedResolutionReuseDecisions is a no-op when the reuse-map env is unset", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ws-reuse-noop-"));
  try {
    const index = path.join(dir, "index.jsonl");
    writeJsonl(index, [{ dataset_type: "flow", dataset_id: "f1" }]);
    const utils = makeUtils();
    const result = withReuseMapEnv(null, () => utils.preseedResolutionReuseDecisions({ index }));
    assert.deepEqual(result, { enabled: false, seeded: 0 });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function withSeedManifestEnv<T>(value: string | null, fn: () => T): T {
  const prior = process.env.IDENTITY_PREFLIGHT_SEED_MANIFEST;
  if (value === null) delete process.env.IDENTITY_PREFLIGHT_SEED_MANIFEST;
  else process.env.IDENTITY_PREFLIGHT_SEED_MANIFEST = value;
  try {
    return fn();
  } finally {
    if (prior === undefined) delete process.env.IDENTITY_PREFLIGHT_SEED_MANIFEST;
    else process.env.IDENTITY_PREFLIGHT_SEED_MANIFEST = prior;
  }
}

test("preseedResolutionReuseDecisions seeds SHA-bound reuse decisions and validates seed proofs", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ws-bound-seed-"));
  try {
    const resolutionArtifact = path.join(dir, "decisions-bound.jsonl");
    const resolutionText = JSON.stringify({ flow_id: "flow-reused", canonical: "canon-1" }) + "\n";
    fs.writeFileSync(resolutionArtifact, resolutionText, "utf8");

    const reqReused = { target: { id: "flow-reused", version: "00.00.001", name: "CO2" } };
    const reqDrifted = { target: { id: "flow-drifted", version: "00.00.001", name: "CH4-v2" } };
    const reqReusedFile = path.join(dir, "req-reused.json");
    const reqDriftedFile = path.join(dir, "req-drifted.json");
    fs.writeFileSync(reqReusedFile, JSON.stringify(reqReused), "utf8");
    fs.writeFileSync(reqDriftedFile, JSON.stringify(reqDrifted), "utf8");

    const reusedReport = path.join(dir, "out-reused", "outputs", "identity-decision.json");
    const driftedReport = path.join(dir, "out-drifted", "outputs", "identity-decision.json");
    const existingReport = path.join(dir, "out-existing", "outputs", "identity-decision.json");
    fs.mkdirSync(path.dirname(existingReport), { recursive: true });
    fs.writeFileSync(existingReport, JSON.stringify({ status: "blocked", decision: "real" }));

    const targetReusedSha = sha256Json(reqReused.target);
    const staleDriftedSha = sha256Json({
      id: "flow-drifted",
      version: "00.00.001",
      name: "CH4-v1",
    });

    const manifest = createIdentityPreflightSeedManifest({
      createdAtUtc: "2026-12-05T12:00:00.000Z",
      producer: {
        tool: "foundry",
        resolutionArtifactPath: resolutionArtifact,
        resolutionArtifactSha256: sha256Text(resolutionText),
      },
      targetAccount: {
        projectRef: "proj-test",
        userId: "11111111-2222-4333-8444-555555555555",
      },
      entries: [
        {
          dataset_type: "flow",
          source_flow_id: "flow-reused",
          source_flow_version: "00.00.001",
          target_sha256: targetReusedSha,
          request_bytes_sha256: sha256Text(JSON.stringify(reqReused)),
          decision: "reuse_existing_reference",
          canonical: {
            ref_object_id: "canon-1",
            version: "03.00.004",
            short_description: "carbon dioxide (fossil)",
          },
          evidence_sha256: sha256Text("verified-deterministic-match"),
        },
        {
          dataset_type: "flow",
          source_flow_id: "flow-drifted",
          source_flow_version: "00.00.001",
          target_sha256: staleDriftedSha,
          request_bytes_sha256: null,
          decision: "reuse_existing_reference",
          canonical: {
            ref_object_id: "canon-2",
            version: "03.00.004",
            short_description: "methane (fossil)",
          },
          evidence_sha256: sha256Text("stale-match"),
        },
      ],
    });
    const manifestFile = path.join(dir, "seed-manifest.json");
    fs.writeFileSync(manifestFile, JSON.stringify(manifest, null, 2), "utf8");

    const index = path.join(dir, "index.jsonl");
    writeJsonl(index, [
      {
        dataset_type: "flow",
        dataset_id: "flow-reused",
        dataset_version: "00.00.001",
        request_file: reqReusedFile,
        expected_report_file: reusedReport,
        target_sha256: targetReusedSha,
      },
      {
        dataset_type: "flow",
        dataset_id: "flow-drifted",
        dataset_version: "00.00.001",
        request_file: reqDriftedFile,
        expected_report_file: driftedReport,
        target_sha256: sha256Json(reqDrifted.target),
      },
      {
        dataset_type: "flow",
        dataset_id: "flow-reused",
        dataset_version: "00.00.001",
        request_file: reqReusedFile,
        expected_report_file: existingReport,
        target_sha256: targetReusedSha,
      },
    ]);

    const utils = makeUtils();
    const res = withSeedManifestEnv(manifestFile, () =>
      utils.preseedResolutionReuseDecisions({
        index,
        options: {
          expectedProjectRef: "proj-test",
          expectedUserId: "11111111-2222-4333-8444-555555555555",
        },
      }),
    );

    assert.equal(res.enabled, true);
    assert.equal(res.seeded, 1);
    assert.equal(res.skipped_existing, 1);
    assert.equal(res.skipped_hash_mismatch, 1);
    assert.equal(fs.existsSync(reusedReport), true);
    assert.equal(fs.existsSync(driftedReport), false);
    assert.equal(JSON.parse(fs.readFileSync(existingReport, "utf8")).decision, "real");

    const seedProofPath = path.join(
      path.dirname(reusedReport),
      "foundry-identity-preflight-seed.json",
    );
    assert.equal(fs.existsSync(seedProofPath), true);
    const validated = validateBoundSeedExecutionProof(
      JSON.parse(fs.readFileSync(seedProofPath, "utf8")),
      {
        requestText: fs.readFileSync(reqReusedFile, "utf8"),
        reportText: fs.readFileSync(reusedReport, "utf8"),
        datasetType: "flow",
        datasetId: "flow-reused",
        datasetVersion: "00.00.001",
        targetSha256: targetReusedSha,
        expectedProjectRef: "proj-test",
        expectedUserId: "11111111-2222-4333-8444-555555555555",
      },
    );
    assert.equal(validated.ok, true);

    // Wrong account must fail closed
    const wrongAccount = validateBoundSeedExecutionProof(
      JSON.parse(fs.readFileSync(seedProofPath, "utf8")),
      {
        requestText: fs.readFileSync(reqReusedFile, "utf8"),
        reportText: fs.readFileSync(reusedReport, "utf8"),
        datasetType: "flow",
        datasetId: "flow-reused",
        datasetVersion: "00.00.001",
        targetSha256: targetReusedSha,
        expectedProjectRef: "proj-test",
        expectedUserId: "dab05739-1486-4555-82bb-15759b5c4f1d",
      },
    );
    assert.equal(wrongAccount.ok, false);

    // Mutating the resolution artifact must fail closed on seed manifest validation
    fs.writeFileSync(resolutionArtifact, resolutionText + "tampered\n", "utf8");
    const tamperedRes = withSeedManifestEnv(manifestFile, () =>
      utils.preseedResolutionReuseDecisions({ index }),
    );
    assert.deepEqual(tamperedRes, {
      enabled: false,
      seeded: 0,
      reason: "seed_manifest_resolution_artifact_mismatch",
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
