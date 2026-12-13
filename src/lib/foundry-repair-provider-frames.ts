import { createHash } from "node:crypto";
import { FoundryContextError } from "./foundry-runtime-error.ts";
import { scanFoundryInput } from "./foundry-runtime-context-fs.ts";
import type { FoundryInputFact } from "./foundry-runtime-context-types.ts";

import { sha256Json } from "./identity-preflight-proof.ts";

type Row = Record<string, unknown>;
const MiB = 1024 * 1024;
const recordLimit = 8 * MiB;
const payloadLimit = 2048 * MiB;
const inputSchema = "worker.provider-impact.input.v2";
const marker = Buffer.from(JSON.stringify(inputSchema) + "\n");
const sha = /^[0-9a-f]{64}$/u;
const verified = new WeakMap<Row, Readonly<{ input: string; baseline: string }>>();

function invalid(reason: string): never {
  throw new FoundryContextError("repair_scientific_evidence_invalid", reason);
}

// The consumer sees a borrowed slice, including its LF. For reports only the first
// line enters the JSON parser. The three full native records are hashed in place.
function scan(
  fact: FoundryInputFact,
  onRecord: (line: Buffer, index: number) => void,
  payload?: (bytes: Buffer) => void,
) {
  const maximum = payload ? recordLimit + payloadLimit : 512 * MiB;
  if (fact.bytes <= 0 || fact.bytes > maximum)
    invalid("Framed provider-impact file exceeds its transport bound.");
  const buffer = Buffer.alloc(recordLimit);
  let index = 0,
    used = 0;
  scanFoundryInput(fact.path, {
    expected: fact,
    consume(chunk) {
      if (chunk.includes(13)) invalid("Framed provider-impact records require LF separators.");
      let start = 0;
      while (start < chunk.length) {
        if (payload && index === 1) {
          payload(chunk.subarray(start));
          return;
        }
        const lf = chunk.indexOf(10, start);
        const end = lf < 0 ? chunk.length : lf + 1;
        if (used + end - start > recordLimit)
          invalid("Framed provider-impact record exceeds 8 MiB.");
        used += chunk.copy(buffer, used, start, end);
        if (lf >= 0) {
          onRecord(buffer.subarray(0, used), index++);
          used = 0;
        }
        start = end;
      }
    },
  });
  if (used || !index) invalid("Missing or unterminated provider-impact record.");
  return index;
}

function object(line: Buffer): Row {
  try {
    const value: unknown = JSON.parse(
      new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(line),
    );
    if (value && typeof value === "object" && !Array.isArray(value)) return value as Row;
  } catch {
    // Do not put input contents into an error or log.
  }
  return invalid("Provider-impact record must be a UTF-8 JSON object.");
}

function count(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0 || value > 10000)
    invalid("Invalid provider-impact section count.");
  return value;
}

function freeze(value: unknown, depth = 0): void {
  if (!value || typeof value !== "object") return;
  if (depth > 128) invalid("Provider-impact record exceeds the native nesting bound.");
  for (const item of Object.values(value)) freeze(item, depth + 1);
  Object.freeze(value);
}

/** Never infer higher census limits from a caller-supplied schema string. */
export function framedInputBinding(input: Row) {
  return verified.get(input);
}

export function readFramedWorkerInput(fact: FoundryInputFact): Row {
  const digest = createHash("sha256");
  const documents: Row[] = [],
    models: Row[] = [],
    overlays: Row[] = [];
  let header: Row = {},
    metadata: Row = {};
  let documentEnd = 0,
    modelEnd = 0,
    end = 0;
  const lines = scan(fact, (line, index) => {
    if (!index) {
      if (!line.equals(marker)) invalid("Expected the exact provider-impact v2 marker.");
      return;
    }
    const row = object(line);
    if (index === 1) {
      header = row;
      if (
        Object.keys(header).length !== 6 ||
        header.mode !== "matrix_only" ||
        typeof header.expected_worker_sha256 !== "string" ||
        !sha.test(header.expected_worker_sha256)
      )
        invalid("Invalid provider-impact v2 header.");
      documentEnd = 3 + count(header.document_count);
      modelEnd = documentEnd + count(header.model_count);
      end = modelEnd + count(header.overlay_count);
      if (documentEnd === 3 || modelEnd - 3 > 10000)
        invalid("Invalid provider-impact frozen inventory size.");
      return;
    }
    if (index < modelEnd) digest.update(line);
    if (index === 2) {
      if (
        !Array.isArray(row.documents) ||
        row.documents.length ||
        !Array.isArray(row.models) ||
        row.models.length
      )
        invalid("Framed baseline must have empty document and model arrays.");
      metadata = row;
    } else if (index < documentEnd) documents.push(row);
    else if (index < modelEnd) models.push(row);
    else if (index < end) overlays.push(row);
    else invalid("Trailing provider-impact input record.");
  });
  const baseline = digest.digest("hex");
  if (lines !== end || baseline !== header.baseline_sha256)
    invalid("Incomplete provider-impact inventory or baseline digest mismatch.");
  const input = {
    schema_version: inputSchema,
    mode: header.mode,
    expected_worker_sha256: header.expected_worker_sha256,
    baseline_sha256: baseline,
    baseline: { ...metadata, documents, models },
    overlays,
  };
  freeze(input);
  verified.set(input, Object.freeze({ input: fact.sha256, baseline }));
  return input;
}

/** The selected full report and the independently recomputed report must have identical raw bytes. */
export function readFramedWorkerReport(fact: FoundryInputFact) {
  let summary: Row = {},
    bytes = Buffer.alloc(0);
  const digest = createHash("sha256");
  let length = 0,
    records = 0,
    partial = 0;
  scan(
    fact,
    (line) => {
      bytes = Buffer.from(line);
      summary = object(line);
    },
    (chunk) => {
      length += chunk.length;
      if (length > payloadLimit) invalid("Provider-impact payload exceeds 2 GiB.");
      digest.update(chunk);
      let start = 0;
      for (;;) {
        const lf = chunk.indexOf(10, start);
        if (lf < 0) break;
        if (partial + lf - start === 0 || ++records > 3)
          invalid("Unexpected provider-impact payload record.");
        start = lf + 1;
        partial = 0;
      }
      partial += chunk.length - start;
    },
  );
  const { report_sha256, ...unsigned } = summary;
  if (
    records !== 3 ||
    partial ||
    summary.schema_version !== "worker.provider-impact.report.v2" ||
    summary.payload_sha256 !== digest.digest("hex") ||
    summary.payload_bytes !== length ||
    report_sha256 !== sha256Json(unsigned)
  )
    invalid("Incomplete provider-impact report or payload digest mismatch.");
  return {
    summary,
    bytes,
    binding: Object.freeze({
      sha256: createHash("sha256").update(bytes).digest("hex"),
      bytes: bytes.length,
    }),
  };
}
