import fs from "node:fs";
import path from "node:path";
import { sha256Json, sha256Text } from "./identity-preflight-proof.ts";

type JsonRecord = Record<string, unknown>;

const SHA256_PATTERN = /^[0-9a-f]{64}$/u;

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function exactRecord(value: unknown, label: string): JsonRecord {
  if (!isRecord(value)) throw new Error(`${label} must be an object.`);
  return value;
}

export type IdentityPreflightSeedCanonicalRef = {
  ref_object_id: string;
  version: string;
  short_description: string | null;
};

export type IdentityPreflightSeedEntry = {
  dataset_type: "flow";
  source_flow_id: string;
  source_flow_version: string;
  target_sha256: string;
  request_bytes_sha256: string | null;
  decision: "reuse_existing_reference";
  canonical: IdentityPreflightSeedCanonicalRef;
  evidence_sha256: string;
};

export type IdentityPreflightSeedManifest = {
  schema: "tiangong-foundry.identity-preflight-seed-manifest.v1";
  created_at_utc: string;
  producer: {
    tool: string;
    resolution_artifact_path: string;
    resolution_artifact_sha256: string;
  };
  target_account: {
    project_ref: string;
    user_id: string;
  };
  entries: IdentityPreflightSeedEntry[];
  manifest_sha256: string;
};

export type IdentityPreflightSeedExecutionProof = {
  schema: "tiangong-foundry.identity-preflight-seed-execution.v1";
  seed_manifest_sha256: string;
  resolution_artifact_sha256: string;
  evidence_sha256: string;
  dataset: {
    type: "flow";
    id: string;
    version: string;
    target_sha256: string;
  };
  request: {
    bytes_sha256: string;
    canonical_sha256: string;
  };
  target_account: {
    project_ref: string;
    user_id: string;
  };
  canonical: IdentityPreflightSeedCanonicalRef;
  report: {
    bytes_sha256: string;
    canonical_sha256: string;
    status: "passed";
    decision: "reuse_existing_reference";
  };
  seeded_at_utc: string;
  proof_sha256: string;
};

export function createIdentityPreflightSeedManifest(input: {
  createdAtUtc: string;
  producer: {
    tool?: string;
    resolutionArtifactPath: string;
    resolutionArtifactSha256: string;
  };
  targetAccount: {
    projectRef: string;
    userId: string;
  };
  entries: IdentityPreflightSeedEntry[];
}): IdentityPreflightSeedManifest {
  const scope = {
    schema: "tiangong-foundry.identity-preflight-seed-manifest.v1" as const,
    created_at_utc: input.createdAtUtc,
    producer: {
      tool: input.producer.tool || "foundry",
      resolution_artifact_path: input.producer.resolutionArtifactPath,
      resolution_artifact_sha256: input.producer.resolutionArtifactSha256,
    },
    target_account: {
      project_ref: input.targetAccount.projectRef,
      user_id: input.targetAccount.userId,
    },
    entries: input.entries,
  };
  return { ...scope, manifest_sha256: sha256Json(scope) };
}

export function validateIdentityPreflightSeedManifest(
  value: unknown,
  options: {
    expectedProjectRef?: string | null;
    expectedUserId?: string | null;
    readResolutionArtifactText?: (artifactPath: string) => string | null;
  } = {},
): { ok: true; manifest: IdentityPreflightSeedManifest } | { ok: false; code: string } {
  if (!isRecord(value) || value.schema !== "tiangong-foundry.identity-preflight-seed-manifest.v1") {
    return { ok: false, code: "seed_manifest_schema_invalid" };
  }
  if (
    typeof value.created_at_utc !== "string" ||
    !Number.isFinite(Date.parse(value.created_at_utc)) ||
    !isRecord(value.producer) ||
    !isRecord(value.target_account) ||
    !Array.isArray(value.entries) ||
    typeof value.manifest_sha256 !== "string" ||
    !SHA256_PATTERN.test(value.manifest_sha256)
  ) {
    return { ok: false, code: "seed_manifest_structure_invalid" };
  }
  const producer = value.producer;
  const account = value.target_account;
  if (
    typeof producer.tool !== "string" ||
    !producer.tool.trim() ||
    typeof producer.resolution_artifact_path !== "string" ||
    !producer.resolution_artifact_path.trim() ||
    typeof producer.resolution_artifact_sha256 !== "string" ||
    !SHA256_PATTERN.test(producer.resolution_artifact_sha256) ||
    typeof account.project_ref !== "string" ||
    !account.project_ref.trim() ||
    typeof account.user_id !== "string" ||
    !account.user_id.trim()
  ) {
    return { ok: false, code: "seed_manifest_producer_or_account_invalid" };
  }
  const scope = {
    schema: value.schema,
    created_at_utc: value.created_at_utc,
    producer: value.producer,
    target_account: value.target_account,
    entries: value.entries,
  };
  if (value.manifest_sha256 !== sha256Json(scope)) {
    return { ok: false, code: "seed_manifest_sha_mismatch" };
  }
  if (
    (options.expectedProjectRef && account.project_ref !== options.expectedProjectRef) ||
    (options.expectedUserId && account.user_id !== options.expectedUserId)
  ) {
    return { ok: false, code: "seed_manifest_account_mismatch" };
  }
  if (options.readResolutionArtifactText) {
    const artifactText = options.readResolutionArtifactText(producer.resolution_artifact_path);
    if (artifactText === null || sha256Text(artifactText) !== producer.resolution_artifact_sha256) {
      return { ok: false, code: "seed_manifest_resolution_artifact_mismatch" };
    }
  }
  for (const rawEntry of value.entries) {
    if (!isRecord(rawEntry) || !isRecord(rawEntry.canonical)) {
      return { ok: false, code: "seed_manifest_entry_invalid" };
    }
    if (
      rawEntry.dataset_type !== "flow" ||
      typeof rawEntry.source_flow_id !== "string" ||
      !rawEntry.source_flow_id.trim() ||
      typeof rawEntry.source_flow_version !== "string" ||
      !rawEntry.source_flow_version.trim() ||
      typeof rawEntry.target_sha256 !== "string" ||
      !SHA256_PATTERN.test(rawEntry.target_sha256) ||
      (rawEntry.request_bytes_sha256 !== null &&
        rawEntry.request_bytes_sha256 !== undefined &&
        (typeof rawEntry.request_bytes_sha256 !== "string" ||
          !SHA256_PATTERN.test(rawEntry.request_bytes_sha256))) ||
      rawEntry.decision !== "reuse_existing_reference" ||
      typeof rawEntry.evidence_sha256 !== "string" ||
      !SHA256_PATTERN.test(rawEntry.evidence_sha256) ||
      typeof rawEntry.canonical.ref_object_id !== "string" ||
      !rawEntry.canonical.ref_object_id.trim() ||
      typeof rawEntry.canonical.version !== "string" ||
      !rawEntry.canonical.version.trim()
    ) {
      return { ok: false, code: "seed_manifest_entry_invalid" };
    }
  }
  return { ok: true, manifest: value as IdentityPreflightSeedManifest };
}

export function createIdentityPreflightSeedExecutionProof(input: {
  seedManifestSha256: string;
  resolutionArtifactSha256: string;
  evidenceSha256: string;
  datasetId: string;
  datasetVersion: string;
  targetSha256: string;
  requestText: string;
  targetAccount: { project_ref: string; user_id: string };
  canonical: IdentityPreflightSeedCanonicalRef;
  reportText: string;
  seededAtUtc: string;
}): IdentityPreflightSeedExecutionProof {
  const parsedRequest = exactRecord(JSON.parse(input.requestText), "Identity-preflight request");
  const parsedReport = exactRecord(
    JSON.parse(input.reportText),
    "Seeded identity-preflight report",
  );
  const scope = {
    schema: "tiangong-foundry.identity-preflight-seed-execution.v1" as const,
    seed_manifest_sha256: input.seedManifestSha256,
    resolution_artifact_sha256: input.resolutionArtifactSha256,
    evidence_sha256: input.evidenceSha256,
    dataset: {
      type: "flow" as const,
      id: input.datasetId,
      version: input.datasetVersion,
      target_sha256: input.targetSha256,
    },
    request: {
      bytes_sha256: sha256Text(input.requestText),
      canonical_sha256: sha256Json(parsedRequest),
    },
    target_account: {
      project_ref: input.targetAccount.project_ref,
      user_id: input.targetAccount.user_id,
    },
    canonical: {
      ref_object_id: input.canonical.ref_object_id,
      version: input.canonical.version,
      short_description: input.canonical.short_description,
    },
    report: {
      bytes_sha256: sha256Text(input.reportText),
      canonical_sha256: sha256Json(parsedReport),
      status: "passed" as const,
      decision: "reuse_existing_reference" as const,
    },
    seeded_at_utc: input.seededAtUtc,
  };
  return { ...scope, proof_sha256: sha256Json(scope) };
}

export function validateBoundSeedExecutionProof(
  value: unknown,
  input: {
    requestText: string | null;
    reportText: string | null;
    datasetType: string;
    datasetId: string;
    datasetVersion: string;
    targetSha256: string;
    expectedProjectRef?: string | null;
    expectedUserId?: string | null;
  },
): { ok: true; proof: IdentityPreflightSeedExecutionProof } | { ok: false; code: string } {
  if (
    !isRecord(value) ||
    value.schema !== "tiangong-foundry.identity-preflight-seed-execution.v1"
  ) {
    return { ok: false, code: "seed_proof_schema_invalid" };
  }
  if (
    typeof value.seed_manifest_sha256 !== "string" ||
    !SHA256_PATTERN.test(value.seed_manifest_sha256) ||
    typeof value.resolution_artifact_sha256 !== "string" ||
    !SHA256_PATTERN.test(value.resolution_artifact_sha256) ||
    typeof value.evidence_sha256 !== "string" ||
    !SHA256_PATTERN.test(value.evidence_sha256) ||
    typeof value.proof_sha256 !== "string" ||
    !SHA256_PATTERN.test(value.proof_sha256) ||
    typeof value.seeded_at_utc !== "string" ||
    !Number.isFinite(Date.parse(value.seeded_at_utc)) ||
    !isRecord(value.dataset) ||
    !isRecord(value.request) ||
    !isRecord(value.target_account) ||
    !isRecord(value.canonical) ||
    !isRecord(value.report)
  ) {
    return { ok: false, code: "seed_proof_structure_invalid" };
  }
  const scope = {
    schema: value.schema,
    seed_manifest_sha256: value.seed_manifest_sha256,
    resolution_artifact_sha256: value.resolution_artifact_sha256,
    evidence_sha256: value.evidence_sha256,
    dataset: value.dataset,
    request: value.request,
    target_account: value.target_account,
    canonical: value.canonical,
    report: value.report,
    seeded_at_utc: value.seeded_at_utc,
  };
  if (value.proof_sha256 !== sha256Json(scope)) {
    return { ok: false, code: "seed_proof_sha_mismatch" };
  }
  if (
    input.datasetType !== "flow" ||
    value.dataset.type !== "flow" ||
    value.dataset.id !== input.datasetId ||
    value.dataset.version !== input.datasetVersion ||
    value.dataset.target_sha256 !== input.targetSha256
  ) {
    return { ok: false, code: "seed_proof_dataset_mismatch" };
  }
  if (
    typeof value.target_account.project_ref !== "string" ||
    !value.target_account.project_ref ||
    typeof value.target_account.user_id !== "string" ||
    !value.target_account.user_id ||
    (input.expectedProjectRef && value.target_account.project_ref !== input.expectedProjectRef) ||
    (input.expectedUserId && value.target_account.user_id !== input.expectedUserId)
  ) {
    return { ok: false, code: "seed_proof_account_mismatch" };
  }
  if (input.requestText === null || input.reportText === null) {
    return { ok: false, code: "seed_proof_artifact_missing" };
  }
  let parsedRequest: JsonRecord;
  let parsedReport: JsonRecord;
  try {
    const req = JSON.parse(input.requestText);
    const rep = JSON.parse(input.reportText);
    if (!isRecord(req) || !isRecord(rep)) throw new Error("not object");
    parsedRequest = req;
    parsedReport = rep;
  } catch {
    return { ok: false, code: "seed_proof_artifact_invalid" };
  }
  if (
    value.request.bytes_sha256 !== sha256Text(input.requestText) ||
    value.request.canonical_sha256 !== sha256Json(parsedRequest) ||
    sha256Text(JSON.stringify(parsedRequest.target)) !== input.targetSha256
  ) {
    return { ok: false, code: "seed_proof_request_mismatch" };
  }
  const canonicalId =
    typeof value.canonical.ref_object_id === "string" ? value.canonical.ref_object_id : "";
  const canonicalVer = typeof value.canonical.version === "string" ? value.canonical.version : "";
  const candidates = Array.isArray(parsedReport.candidates) ? parsedReport.candidates : [];
  const hasCanonicalCandidate = candidates.some(
    (c) =>
      isRecord(c) &&
      (c.id === canonicalId || c.ref_object_id === canonicalId) &&
      c.version === canonicalVer,
  );
  if (
    !canonicalId ||
    !canonicalVer ||
    value.report.bytes_sha256 !== sha256Text(input.reportText) ||
    value.report.canonical_sha256 !== sha256Json(parsedReport) ||
    value.report.status !== "passed" ||
    value.report.decision !== "reuse_existing_reference" ||
    parsedReport.status !== "passed" ||
    parsedReport.decision !== "reuse_existing_reference" ||
    !hasCanonicalCandidate
  ) {
    return { ok: false, code: "seed_proof_report_mismatch" };
  }
  return { ok: true, proof: value as IdentityPreflightSeedExecutionProof };
}

export function applyBoundResolutionSeedManifest({
  index,
  options = {},
  executionEnvironment,
  asText,
  fileExists,
  readRowsFile,
  resolveRepoPath,
  resolveIndexArtifact,
}: {
  index: string | null;
  options?: JsonRecord;
  executionEnvironment: NodeJS.ProcessEnv;
  asText: (value: unknown) => string;
  fileExists: (filePath: string | null) => boolean;
  readRowsFile: (filePath: string | null) => JsonRecord[];
  resolveRepoPath: (value: unknown) => string | null;
  resolveIndexArtifact: (indexPath: string, rawPath: unknown) => string | null;
}): JsonRecord {
  const seedManifestOption =
    options.identityPreflightSeedManifest ??
    options.identityPreflightReuseSeedManifest ??
    executionEnvironment.IDENTITY_PREFLIGHT_SEED_MANIFEST;
  const seedManifestPath = resolveRepoPath(seedManifestOption);
  if (!seedManifestPath) {
    const mapFile = resolveRepoPath(executionEnvironment.IDENTITY_PREFLIGHT_REUSE_MAP);
    if (!mapFile || !fileExists(mapFile) || !index || !fileExists(index)) {
      return { enabled: false, seeded: 0 };
    }
    return {
      enabled: false,
      seeded: 0,
      reason: "bound_library_resolution_seed_manifest_required",
    };
  }
  if (!fileExists(seedManifestPath) || !index || !fileExists(index)) {
    return { enabled: false, seeded: 0, reason: "seed_manifest_or_index_missing" };
  }
  let parsedManifest: unknown;
  try {
    parsedManifest = JSON.parse(fs.readFileSync(seedManifestPath, "utf8"));
  } catch {
    return { enabled: false, seeded: 0, reason: "seed_manifest_non_json" };
  }
  const expectedProjectRef =
    asText(
      options.identityPreflightExpectedProjectRef ??
        options.expectedProjectRef ??
        options.expectedProject ??
        options.projectRef ??
        executionEnvironment.FOUNDRY_EXPECTED_PROJECT_REF,
    ) || null;
  const expectedUserId =
    asText(
      options.identityPreflightExpectedUserId ??
        options.expectedUserId ??
        options.targetUserId ??
        executionEnvironment.FOUNDRY_EXPECTED_USER_ID,
    ) || null;
  const validated = validateIdentityPreflightSeedManifest(parsedManifest, {
    expectedProjectRef,
    expectedUserId,
    readResolutionArtifactText: (artifactPath: string) => {
      const resolved = path.isAbsolute(artifactPath)
        ? artifactPath
        : (resolveRepoPath(artifactPath) ??
          path.resolve(path.dirname(seedManifestPath), artifactPath));
      return resolved && fileExists(resolved) ? fs.readFileSync(resolved, "utf8") : null;
    },
  });
  if (!validated.ok) {
    return { enabled: false, seeded: 0, reason: validated.code };
  }
  const manifest = validated.manifest;
  const entryByKey = new Map<string, IdentityPreflightSeedEntry>();
  for (const entry of manifest.entries) {
    const exactKey = `${entry.source_flow_id}@@${entry.source_flow_version}`;
    if (!entryByKey.has(exactKey)) entryByKey.set(exactKey, entry);
    if (!entryByKey.has(entry.source_flow_id)) entryByKey.set(entry.source_flow_id, entry);
  }

  let seeded = 0;
  let skippedExisting = 0;
  let skippedUnmatched = 0;
  let skippedHashMismatch = 0;
  const nowUtc = new Date().toISOString();

  for (const row of readRowsFile(index)) {
    const datasetType = asText(row.dataset_type ?? row.type).toLowerCase();
    if (datasetType !== "flow") continue;
    const datasetId = asText(row.dataset_id ?? row.entity_id ?? row.id);
    const datasetVersion = asText(row.dataset_version ?? row.version) || "00.00.001";
    const reportFile = resolveIndexArtifact(
      index,
      row.expected_report_file ?? row.identity_decision_file ?? row.report_file,
    );
    if (!datasetId || !reportFile) continue;
    if (fileExists(reportFile)) {
      skippedExisting += 1;
      continue;
    }
    const entry = entryByKey.get(`${datasetId}@@${datasetVersion}`) ?? entryByKey.get(datasetId);
    if (!entry) {
      skippedUnmatched += 1;
      continue;
    }
    const requestFile = resolveIndexArtifact(
      index,
      row.request_file ?? row.requestFile ?? row.input,
    );
    if (!requestFile || !fileExists(requestFile)) {
      skippedHashMismatch += 1;
      continue;
    }
    const requestText = fs.readFileSync(requestFile, "utf8");
    let parsedRequest: JsonRecord;
    try {
      const parsed = JSON.parse(requestText);
      if (!isRecord(parsed)) throw new Error("request must be object");
      parsedRequest = parsed;
    } catch {
      skippedHashMismatch += 1;
      continue;
    }
    const liveTargetSha = sha256Text(JSON.stringify(parsedRequest.target));
    const declaredTargetSha = asText(row.target_sha256 ?? row.targetSha256) || liveTargetSha;
    if (declaredTargetSha !== liveTargetSha || entry.target_sha256 !== liveTargetSha) {
      skippedHashMismatch += 1;
      continue;
    }
    if (entry.request_bytes_sha256 && entry.request_bytes_sha256 !== sha256Text(requestText)) {
      skippedHashMismatch += 1;
      continue;
    }
    const seededReport = {
      schema: "tiangong-foundry.identity-preflight-seeded-decision.v1",
      ok: true,
      status: "passed",
      decision: "reuse_existing_reference",
      identity_decision: "reuse_existing_reference",
      target: { id: datasetId, version: datasetVersion },
      canonical: entry.canonical,
      candidates: [
        {
          id: entry.canonical.ref_object_id,
          ref_object_id: entry.canonical.ref_object_id,
          version: entry.canonical.version,
          short_description: entry.canonical.short_description,
          match_source: "bound_library_resolution_seed",
        },
      ],
      seed_binding: {
        seed_manifest_sha256: manifest.manifest_sha256,
        resolution_artifact_sha256: manifest.producer.resolution_artifact_sha256,
        evidence_sha256: entry.evidence_sha256,
      },
    };
    const reportText = JSON.stringify(seededReport, null, 2) + "\n";
    const seedProof = createIdentityPreflightSeedExecutionProof({
      seedManifestSha256: manifest.manifest_sha256,
      resolutionArtifactSha256: manifest.producer.resolution_artifact_sha256,
      evidenceSha256: entry.evidence_sha256,
      datasetId,
      datasetVersion,
      targetSha256: liveTargetSha,
      requestText,
      targetAccount: manifest.target_account,
      canonical: entry.canonical,
      reportText,
      seededAtUtc: nowUtc,
    });
    const outDirForReport = path.dirname(reportFile);
    fs.mkdirSync(outDirForReport, { recursive: true });
    fs.writeFileSync(reportFile, reportText, "utf8");
    fs.writeFileSync(
      path.join(outDirForReport, "foundry-identity-preflight-seed.json"),
      JSON.stringify(seedProof, null, 2) + "\n",
      "utf8",
    );
    seeded += 1;
  }

  return {
    enabled: true,
    seeded,
    skipped_existing: skippedExisting,
    skipped_unmatched: skippedUnmatched,
    skipped_hash_mismatch: skippedHashMismatch,
    manifest_sha256: manifest.manifest_sha256,
  };
}
