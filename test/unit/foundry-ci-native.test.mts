import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { loadFoundryNativeDurations } from "../../devops/ci/foundry-ci-native.ts";
import {
  loadFoundryTestPlan,
  foundryPlatformTestShards,
  planFoundryTestShards,
} from "../../devops/ci/foundry-ci-plan.ts";
const digest = (text: string) => createHash("sha256").update(text).digest("hex");
const platforms = ["linux-arm64", "linux-x64"];

test("native scenarios require exact source bytes and complete bound evidence", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "foundry-native-timings-"));
  t.after(() => fs.rmSync(root, { force: true, recursive: true }));
  fs.mkdirSync(path.join(root, "specs/ci"), { recursive: true });
  fs.mkdirSync(path.join(root, "test/unit"), { recursive: true });
  const files = ["a", "b", "c", "d"].map((name) => `test/unit/${name}.test.mts`);
  for (const file of files) fs.writeFileSync(path.join(root, file), "export {};\r\n");
  const observation = {
    schema: "tiangong-foundry.native-test-observations.v2",
    columns: ["source_sha256_lf", ...platforms],
    scenarios: [123, 124].map((run, i) => ({
      run_id: String(run),
      attempt: 1,
      source: "a".repeat(40),
      source_tree: "b".repeat(40),
      artifacts: platforms.flatMap((platform) =>
        files.map((_, j) => ({
          platform,
          index: j + 1,
          artifact: `foundry-test-shard-${platform}-${j + 1}`,
          files: 1,
          elapsed_ms: 1000,
          test_events_sha256: "c".repeat(64),
        })),
      ),
      files: Object.fromEntries(
        files.map((file) => [file, [digest("export {};\n"), i + 1, (i + 1) * 10]]),
      ),
    })),
  };
  const write = (value: unknown) => {
    fs.writeFileSync(
      path.join(root, "specs/ci/native-test-observations.json"),
      JSON.stringify(value),
    );
    return {
      file: "specs/ci/native-test-observations.json",
      canonical_sha256: digest(JSON.stringify(value)),
    };
  };
  const ref = write(observation);
  const loaded = loadFoundryNativeDurations(root, files, ref);
  assert.equal(loaded["linux-x64"][0].weightsSeconds[files[0]], 10);
  assert.equal(loaded["linux-x64"][1].weightsSeconds[files[0]], 20);
  assert.equal(loaded["darwin-arm64"], undefined);
  assert.equal(loaded["win32-x64"], undefined);
  fs.writeFileSync(path.join(root, files[0]), "changed\n");
  assert.ok(
    loadFoundryNativeDurations(root, files, ref)["linux-x64"].every(
      (row) => row.weightsSeconds[files[0]] === undefined,
    ),
  );
  assert.throws(
    () => loadFoundryNativeDurations(root, files, { ...ref, canonical_sha256: "b".repeat(64) }),
    /binding/,
  );
  const first = observation.scenarios[0];
  for (const invalid of [
    { ...observation, scenarios: [first] },
    { ...observation, scenarios: [first, first] },
    { ...observation, columns: ["source_sha256_lf", "darwin-arm64", "linux-x64"] },
    { ...observation, scenarios: [{ ...first, run_id: "../123" }, observation.scenarios[1]] },
    {
      ...observation,
      scenarios: [
        { ...first, files: { "test/../private.test.mts": ["a".repeat(64), 1, 2] } },
        observation.scenarios[1],
      ],
    },
    { ...observation, scenarios: [{ ...first, artifacts: [] }, observation.scenarios[1]] },
    {
      ...observation,
      scenarios: [
        { ...first, files: { ...first.files, [files[0]]: ["a".repeat(64), 0, 2] } },
        observation.scenarios[1],
      ],
    },
  ])
    assert.throws(() => loadFoundryNativeDurations(root, files, write(invalid)), /native|Native/);
});

test("native planning is deterministic, normalizes host scale and keeps fallback work", () => {
  const files = ["a", "b", "c", "d", "e", "f"].map((name) => `test/unit/${name}.test.mts`);
  const weights = Object.fromEntries(files.map((file, i) => [file, 64 / 2 ** i]));
  const scenarios = [
    { runId: "123", weightsSeconds: weights },
    {
      runId: "124",
      weightsSeconds: Object.fromEntries(Object.entries(weights).map(([f, s]) => [f, s * 8])),
    },
  ];
  const plan = planFoundryTestShards(files, {}, 2, undefined, 2, scenarios);
  assert.deepEqual(
    plan,
    planFoundryTestShards([...files].reverse(), {}, 2, undefined, 2, [...scenarios].reverse()),
  );
  assert.notEqual(plan.planSha256, planFoundryTestShards(files, {}, 2, undefined, 2).planSha256);
  const scaled = planFoundryTestShards(files, {}, 2, undefined, 2, [
    scenarios[0],
    { ...scenarios[1], weightsSeconds: weights },
  ]);
  assert.deepEqual(
    plan.shards.map((s) => s.files),
    scaled.shards.map((s) => s.files),
  );
  const extra = "test/unit/new.test.mts";
  const changed = planFoundryTestShards(
    [...files, extra],
    { [extra]: 7 },
    2,
    undefined,
    2,
    scenarios,
  );
  assert.ok(changed.shards.flatMap((s) => s.files).includes(extra));
  assert.deepEqual(
    planFoundryTestShards(
      files,
      weights,
      2,
      undefined,
      2,
      scenarios.map((s) => ({ ...s, weightsSeconds: {} })),
    ),
    planFoundryTestShards(files, weights, 2),
  );
  assert.throws(
    () => planFoundryTestShards(files, {}, 2, undefined, 2, [scenarios[0]]),
    /scenario/,
  );
});

test("native rollout preserves complete inventories, legacy macOS and Windows safeguards", () => {
  const root = path.resolve(import.meta.dirname, "../..");
  const plan = loadFoundryTestPlan(root);
  const inventory = plan.shards.flatMap((s) => s.files).sort();
  for (const platform of ["darwin-arm64", "linux-arm64", "linux-x64", "win32-x64"]) {
    const shards = foundryPlatformTestShards(plan, platform);
    assert.deepEqual(shards.flatMap((s) => s.files).sort(), inventory);
    assert.equal(new Set(shards.flatMap((s) => s.files)).size, inventory.length);
  }
  const input = JSON.parse(
    fs.readFileSync(path.join(root, "specs/ci/test-durations.json"), "utf8"),
  ) as { weights_seconds: Record<string, number>; estimated_weights: Record<string, number> };
  const all = { ...input.weights_seconds, ...input.estimated_weights };
  const selected = Object.fromEntries(
    inventory.filter((f) => all[f] !== undefined).map((f) => [f, all[f]]),
  );
  assert.deepEqual(
    foundryPlatformTestShards(plan, "darwin-arm64"),
    planFoundryTestShards(inventory, selected, 4, undefined, 3).shards,
  );
});
