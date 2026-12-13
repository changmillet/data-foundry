import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { sha256Json, sha256Text } from "../../src/lib/identity-preflight-proof.ts";
import { captureFoundryInput } from "../../src/lib/foundry-runtime-context.ts";
import {
  framedInputBinding,
  readFramedWorkerInput,
  readFramedWorkerReport,
} from "../../src/lib/foundry-repair-provider-frames.ts";
import {
  readFoundryRepairCensus,
  type FoundryRepairCensusQuery,
} from "../../src/lib/foundry-repair-census.ts";
import { CensusPageTooLarge } from "../../src/lib/foundry-edge-session.ts";

const actor = "22222222-2222-4222-8222-222222222222";
const id = "11111111-1111-4111-8111-111111111111";
const version = "01.00.000";
const eligibility = {
  state_code: 0,
  user_id: actor,
  model_id: null,
  model_version: null,
  team_id: null,
  review_id: null,
};
const identity = { dataset_type: "process", id, version };
const document = { processDataSet: { value: "小样本" } };
const line = (value: unknown) => JSON.stringify(value) + "\n";
const marker = line("worker.provider-impact.input.v2");
const metadata = { actor_user_id: actor, documents: [], models: [] };
const body = line({ ...eligibility, identity, document });
function encode(frozen: string, overrides: Record<string, unknown> = {}) {
  return (
    marker +
    line({
      mode: "matrix_only",
      expected_worker_sha256: "a".repeat(64),
      baseline_sha256: sha256Text(frozen),
      document_count: 1,
      model_count: 0,
      overlay_count: 0,
      ...overrides,
    }) +
    frozen
  );
}
function fixture(t: TestContext) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "framed-test-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return (content: string | Buffer) => {
    const file = path.join(root, "selected.ndjson");
    fs.writeFileSync(file, content);
    return captureFoundryInput(file);
  };
}
test("framed input binds exact frozen bytes, sections and immutable parsed content across chunks", (t) => {
  const write = fixture(t);
  const frozen = line(metadata) + body + line({ model: "大".repeat(420000) });
  const raw = encode(frozen, { model_count: 1, overlay_count: 1 }) + line({ identity, document });
  const fact = write(raw);
  const input = readFramedWorkerInput(fact);
  assert.deepEqual(framedInputBinding(input), { input: fact.sha256, baseline: sha256Text(frozen) });
  assert.ok(Object.isFrozen(input.baseline));
  assert.equal(framedInputBinding({ ...input }), undefined);
  write(raw.replace("小样本", "新样本"));
  assert.throws(() => readFramedWorkerInput(fact), { code: "input_changed" });
  for (const invalid of [
    raw.slice(0, -1),
    raw + line({}),
    marker.trimEnd() + "\r\n" + raw.slice(marker.length),
    raw.slice(0, -1) + "\r\n",
    raw.replace("小样本", "新样本"),
    encode(frozen),
    encode(frozen, { document_count: 10001 }),
    encode(line({ ...metadata, models: [{}] }) + body),
    encode(frozen, { extra: true }),
    encode(line(metadata) + line({ value: "x".repeat(8 * 1024 * 1024) })),
    Buffer.concat([Buffer.from(marker), Buffer.from([255, 10])]),
  ])
    assert.throws(() => readFramedWorkerInput(write(invalid)), {
      code: "repair_scientific_evidence_invalid",
    });
});
test("the complete reviewed payload and summary are independently bound", (t) => {
  const write = fixture(t);
  const payload = line([]) + line({ large: "a".repeat(1050000) }) + line({ ok: true });
  const summary = {
    schema_version: "worker.provider-impact.report.v2",
    payload_bytes: Buffer.byteLength(payload),
    payload_sha256: sha256Text(payload),
  };
  const header = line({ ...summary, report_sha256: sha256Json(summary) });
  const report = readFramedWorkerReport(write(header + payload));
  assert.equal(report.bytes.toString(), header);
  assert.equal(report.binding.sha256, sha256Text(header));
  for (const invalid of [
    header,
    header + payload.slice(0, -1),
    header + payload + "\n",
    header + payload + line({}),
    header + payload.replace("true", "null"),
    header.replace(sha256Json(summary), "b".repeat(64)) + payload,
  ])
    assert.throws(() => readFramedWorkerReport(write(invalid)), {
      code: "repair_scientific_evidence_invalid",
    });
});
test("framed census shrinks only oversize reads without advancing, retains double-scan and rejects changed or missing peers", async (t) => {
  const fact = fixture(t)(encode(line(metadata) + body));
  const input = readFramedWorkerInput(fact);
  const attempts: FoundryRepairCensusQuery[] = [];
  const read = async (query: FoundryRepairCensusQuery) => {
    attempts.push(query);
    if (query.table === "processes" && query.limit > 50)
      throw new CensusPageTooLarge(8 * 1024 * 1024 + 1);
    const visible = query.table === "processes" && query.state === 0;
    return {
      status: 200,
      raw: JSON.stringify(visible ? [{ ...eligibility, id, version, json: document }] : []),
      contentRange: visible ? "0-0/1" : "*/0",
    };
  };
  let pages = 0;
  const observe = () => {
    pages++;
  };
  const result = await readFoundryRepairCensus(input, actor, read, "before", observe);
  assert.deepEqual(
    attempts.slice(0, 2).map((q) => [q.limit, q.offset]),
    [
      [100, 0],
      [50, 0],
    ],
  );
  assert.equal(result.proof.read_pages, pages);
  assert.equal(result.observations.length, 0);
  assert.equal(result.proof.input_object_sha256, fact.sha256);
  assert.equal(result.proof.process_rows, 1);
  assert.ok(result.proof.transferred_bytes > 16 * 1024 * 1024);
  await assert.rejects(readFoundryRepairCensus(input, actor, read), /streaming evidence sink/u);
  await assert.rejects(
    readFoundryRepairCensus({ ...input }, actor, read, "before", observe),
    CensusPageTooLarge,
  );
  await assert.rejects(
    readFoundryRepairCensus(
      input,
      actor,
      async () => {
        throw new CensusPageTooLarge(0);
      },
      "before",
      observe,
    ),
    CensusPageTooLarge,
  );
  let reads = 0;
  await assert.rejects(
    readFoundryRepairCensus(
      input,
      actor,
      async (q) => {
        const page = await read(q);
        return q.ids && q.state === 0 && ++reads === 2
          ? { ...page, raw: page.raw.replace("小样本", "已变化") }
          : page;
      },
      "before",
      observe,
    ),
    /content, owner or state changed/u,
  );
  await assert.rejects(
    readFoundryRepairCensus(
      input,
      actor,
      async (q) => {
        const page = await read(q);
        if (q.projection && q.table === "processes" && q.state === 0)
          return {
            ...page,
            contentRange: "0-1/2",
            raw: JSON.stringify([
              { ...eligibility, id, version, json: document },
              { ...eligibility, id, version: "02.00.000", json: document },
            ]),
          };
        return page;
      },
      "before",
      observe,
    ),
    /omits a connected family/u,
  );
});
