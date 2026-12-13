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

test("only verified v2 can scan a six-figure Flow directory with both visibility classes", async (t) => {
  const input = readFramedWorkerInput(fixture(t)(encode(line(metadata) + body)));
  const rows = { public: 105557, owner: 3551 };
  let flowPages = 0;
  const read = async (query: FoundryRepairCensusQuery) => {
    if (query.table === "flows") {
      assert.equal(query.projection, "dependencies");
      const total = query.state === 100 ? rows.public : rows.owner;
      const visible = Math.min(query.limit, total - query.offset);
      assert.ok(visible > 0);
      flowPages++;
      return {
        status: 206,
        contentRange: [query.offset, query.offset + visible - 1].join("-") + "/" + total,
        raw: JSON.stringify(
          Array.from({ length: visible }, (_, n) => ({
            id:
              (query.state === 100 ? "00000000" : "11111111") +
              "-0000-4000-8000-" +
              String(query.offset + n).padStart(12, "0"),
            state_code: query.state,
            version,
            user_id: actor,
            declared_type: "Elementary flow",
          })),
        ),
      };
    }
    const owned = query.table === "processes" && query.state === 0;
    return {
      status: 200,
      contentRange: owned ? "0-0/1" : "*/0",
      raw: JSON.stringify(owned ? [{ ...eligibility, id, version, json: document }] : []),
    };
  };
  const observe = () => {};
  await assert.rejects(
    readFoundryRepairCensus({ ...input }, actor, read, "before", observe),
    /scope|count/u,
  );
  flowPages = 0;
  const checked = await readFoundryRepairCensus(input, actor, read, "before", observe);
  assert.equal(checked.proof.directory_flow_rows, rows.public + rows.owner);
  assert.equal(flowPages, 2 * (Math.ceil(rows.public / 100) + Math.ceil(rows.owner / 100)));
  assert.equal(checked.proof.process_rows, 1);
  for (const [table, count] of [
    ["processes", 100001],
    ["flows", 200001],
  ] as const) {
    await assert.rejects(
      readFoundryRepairCensus(
        input,
        actor,
        async (q) =>
          q.table === table ? { status: 206, raw: "[{}]", contentRange: "0-0/" + count } : read(q),
        "before",
        observe,
      ),
      /scope|count/u,
    );
  }
});

test("framed exact Flow reads group only selected revisions and reject missing, changed or substituted versions", async (t) => {
  const current = Array.from({ length: 101 }, (_, n) => ({
    id: "dddddddd-0000-4000-8000-" + String(n).padStart(12, "0"),
    version,
    user_id: actor,
    state_code: n === 0 ? 0 : 100,
    json: { value: n },
  }));
  const rows = [{ ...current[0], version: "00.00.001" }, ...current];
  const frozen =
    line(metadata) +
    body +
    rows
      .map(({ id, version, json, ...rest }) =>
        line({ identity: { dataset_type: "flow", id, version }, document: json, ...rest }),
      )
      .join("");
  const input = readFramedWorkerInput(
    fixture(t)(encode(frozen, { document_count: rows.length + 1 })),
  );
  let reads = 0,
    mutation = "";
  const read = async (q: FoundryRepairCensusQuery) => {
    let data: Record<string, unknown>[] = [];
    if (q.table === "processes" && q.state === 0)
      data = [{ ...eligibility, id, version, json: document }];
    if (q.table === "flows") {
      if (!q.projection) {
        reads++;
        assert.ok(q.ids && q.ids.length <= 100 && q.version && q.id === undefined);
        for (const id of q.ids) assert.ok(rows.some((x) => x.id === id && x.version === q.version));
      }
      data = rows.filter(
        (x) =>
          x.state_code === q.state &&
          (!q.ids || q.ids.includes(x.id)) &&
          (!q.version || x.version === q.version),
      );
      if (!q.projection && data.length > 1) {
        if (mutation === "version") data[0] = { ...data[0], version: "02.00.000" };
        if (mutation === "omit") data.shift();
        if (mutation === "content") data[0] = { ...data[0], json: { changed: true } };
      }
    }
    const docs = data.slice(q.offset, q.offset + Math.min(q.limit, 63));
    return {
      status: 200,
      raw: JSON.stringify(docs),
      contentRange: data.length
        ? [q.offset, q.offset + docs.length - 1].join("-") + "/" + data.length
        : "*/0",
    };
  };
  const verify = () => readFoundryRepairCensus(input, actor, read, "before", () => {});
  assert.equal((await verify()).proof.exact_support_rows, 102);
  assert.ok(reads <= 14);
  for (const value of ["version", "omit", "content"]) {
    mutation = value;
    await assert.rejects(verify(), { code: "repair_census_unproven" });
  }
});
