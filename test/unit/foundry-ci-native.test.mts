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
test("native measurements require matching source bytes and a bound complete platform inventory", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "foundry-native-timings-"));
  t.after(() => fs.rmSync(root, { force: true, recursive: true }));
  fs.mkdirSync(path.join(root, "specs/ci"), { recursive: true });
  fs.mkdirSync(path.join(root, "test/unit"), { recursive: true });
  const file = "test/unit/a.test.mts";
  fs.writeFileSync(path.join(root, file), "export {};\r\n");
  const observation = {
    schema: "tiangong-foundry.native-test-observations.v1",
    run_id: "123",
    source: "a".repeat(40),
    source_sha256: { [file]: digest("export {};\n") },
    platforms: Object.fromEntries(
      ["darwin-arm64", "linux-arm64", "linux-x64"].map((platform, i) => [
        platform,
        { weights_seconds: { [file]: i + 1 } },
      ]),
    ),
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
  assert.deepEqual(loadFoundryNativeDurations(root, [file], ref)["linux-x64"], { [file]: 3 });
  fs.writeFileSync(path.join(root, file), "changed\n");
  assert.deepEqual(loadFoundryNativeDurations(root, [file], ref)["linux-x64"], {});
  assert.throws(
    () => loadFoundryNativeDurations(root, [file], { ...ref, canonical_sha256: "b".repeat(64) }),
    /binding/,
  );
  for (const invalid of [
    { ...observation, run_id: "../123" },
    { ...observation, source_sha256: { "test/../private.test.mts": "a".repeat(64) } },
    { ...observation, platforms: {} },
    {
      ...observation,
      platforms: { ...observation.platforms, "linux-x64": { weights_seconds: {} } },
    },
    {
      ...observation,
      platforms: { ...observation.platforms, "linux-x64": { weights_seconds: { [file]: 0 } } },
    },
  ])
    assert.throws(() => loadFoundryNativeDurations(root, [file], write(invalid)), /observation/);
});

test("measured native partitioning preserves every file and bounds modeled critical paths", () => {
  const root = path.resolve(import.meta.dirname, "../..");
  const plan = loadFoundryTestPlan(root);
  const inventory = plan.shards.flatMap((shard) => shard.files).sort();
  for (const [platform, ceiling] of [
    ["darwin-arm64", 1040],
    ["linux-arm64", 590],
    ["linux-x64", 740],
  ] as const) {
    const shards = foundryPlatformTestShards(plan, platform);
    assert.deepEqual(shards.flatMap((shard) => shard.files).sort(), inventory);
    assert.equal(new Set(shards.flatMap((shard) => shard.files)).size, inventory.length);
    assert.ok(Math.max(...shards.map((shard) => shard.estimatedWallSeconds)) < ceiling, platform);
  }
  const weighted = {
    "test/unit/a.test.mts": 30,
    "test/unit/b.test.mts": 1,
    "test/unit/c.test.mts": 20,
    "test/unit/d.test.mts": 10,
  };
  const first = planFoundryTestShards(Object.keys(weighted), weighted, 2, undefined, 2, true);
  assert.deepEqual(
    first,
    planFoundryTestShards(Object.keys(weighted).reverse(), weighted, 2, undefined, 2, true),
  );
  assert.notEqual(
    first.planSha256,
    planFoundryTestShards(Object.keys(weighted), weighted, 2, undefined, 2).planSha256,
  );
});
