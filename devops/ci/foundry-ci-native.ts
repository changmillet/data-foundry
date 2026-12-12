import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { foundryTestWallSeconds, isFoundryCiTestPath } from "./foundry-ci-windows.ts";

const platforms = ["linux-arm64", "linux-x64"];
const sha256 = (value: string) => createHash("sha256").update(value).digest("hex");
const hashPattern = /^[a-f0-9]{64}$/u;
const sourcePattern = /^[a-f0-9]{40}$/u;
export interface FoundryNativeScenario {
  readonly runId: string;
  readonly weightsSeconds: Readonly<Record<string, number>>;
}
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value))
    throw new Error("Invalid native CI observation record.");
  return value as Record<string, unknown>;
}

/** Only source-matching observations guide scheduling; no timing grants qualification. */
export function loadFoundryNativeDurations(
  root: string,
  files: readonly string[],
  reference: unknown,
): Readonly<Record<string, readonly FoundryNativeScenario[]>> {
  const ref = record(reference);
  if (
    ref.file !== "specs/ci/native-test-observations.json" ||
    typeof ref.canonical_sha256 !== "string" ||
    !hashPattern.test(ref.canonical_sha256)
  )
    throw new Error("Invalid native CI observation reference.");
  const filename = path.join(root, ref.file);
  if (!fs.lstatSync(filename).isFile()) throw new Error("Invalid native CI observation file.");
  const value = record(JSON.parse(fs.readFileSync(filename, "utf8")));
  if (
    sha256(JSON.stringify(value)) !== ref.canonical_sha256 ||
    value.schema !== "tiangong-foundry.native-test-observations.v2" ||
    JSON.stringify(value.columns) !== JSON.stringify(["source_sha256_lf", ...platforms]) ||
    !Array.isArray(value.scenarios) ||
    value.scenarios.length !== 2
  )
    throw new Error("Invalid native CI observation binding.");
  const current = new Map(
    files.map((file) => [
      file,
      sha256(fs.readFileSync(path.join(root, file), "utf8").replace(/\r\n/gu, "\n")),
    ]),
  );
  const selected: Record<string, FoundryNativeScenario[]> = Object.fromEntries(
    platforms.map((platform) => [platform, []]),
  );
  const runs = new Set<string>();
  for (const raw of value.scenarios) {
    const scenario = record(raw);
    if (
      typeof scenario.run_id !== "string" ||
      !/^[1-9]\d{0,19}$/u.test(scenario.run_id) ||
      runs.has(scenario.run_id) ||
      scenario.attempt !== 1 ||
      typeof scenario.source !== "string" ||
      !sourcePattern.test(scenario.source) ||
      typeof scenario.source_tree !== "string" ||
      !sourcePattern.test(scenario.source_tree)
    )
      throw new Error("Invalid native CI observation scenario.");
    runs.add(scenario.run_id);
    const rows = record(scenario.files);
    const weights: Record<string, Record<string, number>> = Object.fromEntries(
      platforms.map((platform) => [platform, {}]),
    );
    for (const [file, row] of Object.entries(rows)) {
      if (
        !isFoundryCiTestPath(file) ||
        !Array.isArray(row) ||
        row.length !== 3 ||
        typeof row[0] !== "string" ||
        !hashPattern.test(row[0]) ||
        row
          .slice(1)
          .some(
            (seconds) => typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0,
          )
      )
        throw new Error("Invalid native CI observation source or duration.");
      if (current.get(file) === row[0])
        for (const [index, platform] of platforms.entries())
          weights[platform][file] = row[index + 1] as number;
    }
    if (!Array.isArray(scenario.artifacts) || scenario.artifacts.length !== 8)
      throw new Error("Invalid native CI observation artifacts.");
    const identities = new Set<string>();
    const counts: Record<string, number> = Object.fromEntries(
      platforms.map((platform) => [platform, 0]),
    );
    for (const rawArtifact of scenario.artifacts) {
      const artifact = record(rawArtifact);
      if (
        typeof artifact.platform !== "string" ||
        !platforms.includes(artifact.platform) ||
        typeof artifact.index !== "number" ||
        !Number.isInteger(artifact.index) ||
        artifact.index < 1 ||
        artifact.index > 4 ||
        artifact.artifact !== `foundry-test-shard-${artifact.platform}-${artifact.index}` ||
        typeof artifact.files !== "number" ||
        !Number.isInteger(artifact.files) ||
        artifact.files < 1 ||
        typeof artifact.elapsed_ms !== "number" ||
        !Number.isFinite(artifact.elapsed_ms) ||
        artifact.elapsed_ms <= 0 ||
        typeof artifact.test_events_sha256 !== "string" ||
        !hashPattern.test(artifact.test_events_sha256)
      )
        throw new Error("Invalid native CI observation artifact.");
      const id = `${artifact.platform}:${artifact.index}`;
      if (identities.has(id)) throw new Error("Duplicate native CI observation artifact.");
      identities.add(id);
      counts[artifact.platform] += artifact.files;
    }
    if (platforms.some((platform) => counts[platform] !== Object.keys(rows).length))
      throw new Error("Native CI observation inventories differ.");
    for (const platform of platforms)
      selected[platform].push({ runId: scenario.run_id, weightsSeconds: weights[platform] });
  }
  return selected;
}

/** Normalize shared source work to the earlier run's scale, then hedge both lexical queues. */
export function planFoundryNativeShards(
  files: readonly string[],
  fallback: Readonly<Record<string, number>>,
  count: number,
  scenarios: readonly FoundryNativeScenario[],
  concurrency: number,
) {
  if (
    scenarios.length !== 2 ||
    scenarios.some((s) => !/^[1-9]\d{0,19}$/u.test(s.runId)) ||
    scenarios[0].runId === scenarios[1].runId
  )
    throw new Error("Native scheduling requires two distinct scenarios.");
  const ordered = [...scenarios].sort((a, b) => (BigInt(a.runId) < BigInt(b.runId) ? -1 : 1));
  for (const scenario of ordered)
    for (const [file, seconds] of Object.entries(scenario.weightsSeconds))
      if (!files.includes(file) || !Number.isFinite(seconds) || seconds <= 0)
        throw new Error("Invalid native scheduling scenario weight.");
  const common = files.filter((file) => ordered.every((s) => s.weightsSeconds[file] !== undefined));
  if (!common.length) return null;
  const totals = ordered.map((s) => common.reduce((sum, file) => sum + s.weightsSeconds[file], 0));
  const scales = totals.map((total) => totals[0] / total);
  if (scales.some((scale) => !Number.isFinite(scale) || scale <= 0))
    throw new Error("Invalid native scheduling scenario normalization.");
  const raw = ordered.map((s) =>
    Object.fromEntries(files.map((file) => [file, s.weightsSeconds[file] ?? fallback[file] ?? 1])),
  );
  const normalized = ordered.map((s, i) =>
    Object.fromEntries(
      files.map((file) => [
        file,
        s.weightsSeconds[file] === undefined
          ? (fallback[file] ?? 1)
          : s.weightsSeconds[file] * scales[i],
      ]),
    ),
  );
  if (
    normalized.some((weights) =>
      Object.values(weights).some((seconds) => !Number.isFinite(seconds) || seconds <= 0),
    )
  )
    throw new Error("Invalid native scheduling scenario normalization.");
  const risk = Object.fromEntries(
    files.map((file) => [file, Math.max(...normalized.map((w) => w[file]))]),
  );
  const shards = Array.from({ length: count }, (_, i) => ({
    index: i + 1,
    total: count,
    files: [] as string[],
    load: 0,
  }));
  for (const file of [...files].sort((a, b) => risk[b] - risk[a] || (a < b ? -1 : a > b ? 1 : 0))) {
    const scored = shards.map((shard) => ({
      shard,
      wall: Math.max(
        ...normalized.map((w) => foundryTestWallSeconds([...shard.files, file], w, concurrency)),
      ),
    }));
    scored.sort(
      (a, b) => a.wall - b.wall || a.shard.load - b.shard.load || a.shard.index - b.shard.index,
    );
    const selected = scored[0].shard;
    selected.files.push(file);
    selected.load += risk[file];
  }
  return {
    binding: {
      algorithm: "normalized-minimax-lexical-v1",
      scenarios: ordered.map((s, i) => ({
        run_id: s.runId,
        scale: scales[i],
        weights_seconds: raw[i],
      })),
    },
    shards: shards.map((shard) => ({
      index: shard.index,
      total: shard.total,
      files: Object.freeze(shard.files),
      estimatedSeconds: Math.max(
        ...raw.map((w) => shard.files.reduce((sum, file) => sum + w[file], 0)),
      ),
      estimatedWallSeconds: Math.max(
        ...raw.map((w) => foundryTestWallSeconds(shard.files, w, concurrency)),
      ),
    })),
  };
}
