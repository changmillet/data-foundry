import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { isFoundryCiTestPath } from "./foundry-ci-windows.ts";

const platforms = ["darwin-arm64", "linux-arm64", "linux-x64"];
const sha256 = (value: string) => createHash("sha256").update(value).digest("hex");
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value))
    throw new Error("Invalid native CI observation record.");
  return value as Record<string, unknown>;
}

/** Measurements guide scheduling only; changed/new files retain the existing fallback weight. */
export function loadFoundryNativeDurations(
  root: string,
  files: readonly string[],
  reference: unknown,
): Readonly<Record<string, Readonly<Record<string, number>>>> {
  const ref = record(reference);
  if (
    ref.file !== "specs/ci/native-test-observations.json" ||
    typeof ref.canonical_sha256 !== "string" ||
    !/^[a-f0-9]{64}$/u.test(ref.canonical_sha256)
  )
    throw new Error("Invalid native CI observation reference.");
  const filename = path.join(root, ref.file);
  if (!fs.lstatSync(filename).isFile()) throw new Error("Invalid native CI observation file.");
  const value = record(JSON.parse(fs.readFileSync(filename, "utf8")));
  if (
    sha256(JSON.stringify(value)) !== ref.canonical_sha256 ||
    value.schema !== "tiangong-foundry.native-test-observations.v1" ||
    typeof value.run_id !== "string" ||
    !/^[1-9]\d*$/u.test(value.run_id) ||
    typeof value.source !== "string" ||
    !/^[a-f0-9]{40}$/u.test(value.source)
  )
    throw new Error("Invalid native CI observation binding.");
  const sources = record(value.source_sha256);
  for (const [file, hash] of Object.entries(sources))
    if (!isFoundryCiTestPath(file) || typeof hash !== "string" || !/^[a-f0-9]{64}$/u.test(hash))
      throw new Error("Invalid native CI observation source.");
  const observed = record(value.platforms);
  if (JSON.stringify(Object.keys(observed).sort()) !== JSON.stringify(platforms))
    throw new Error("Native CI observations must bind all three native platforms.");
  const current = new Map(
    files.map((file) => [
      file,
      sha256(fs.readFileSync(path.join(root, file), "utf8").replace(/\r\n/gu, "\n")),
    ]),
  );
  return Object.fromEntries(
    platforms.map((platform) => {
      const weights = record(record(observed[platform]).weights_seconds);
      if (
        JSON.stringify(Object.keys(weights).sort()) !== JSON.stringify(Object.keys(sources).sort())
      )
        throw new Error("Native CI observation inventories differ.");
      const selected: Record<string, number> = {};
      for (const [file, seconds] of Object.entries(weights)) {
        if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0)
          throw new Error("Invalid native CI observation duration.");
        if (current.get(file) === sources[file]) selected[file] = seconds;
      }
      return [platform, selected];
    }),
  );
}
