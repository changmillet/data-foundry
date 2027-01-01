import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  createFoundryRuntimeUtils,
  forEachNonEmptyLineSync,
} from "../../src/lib/foundry-runtime-utils.ts";

test("forEachNonEmptyLineSync and countJsonLinesFile preserve CRLF, blanks, and split multibyte UTF-8 across 64 KiB chunks", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "foundry-jsonl-chunk-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const utils = createFoundryRuntimeUtils({
    parseScalar: (value) => value,
    repoRoot: dir,
  });

  // Pad first line so a 3-byte UTF-8 character ('电') straddles the 65,536-byte chunk boundary.
  const prefix = "a".repeat(65_515);
  const filePath = path.join(dir, "rows.jsonl");
  const lines = [
    JSON.stringify({ id: "1", note: `${prefix}电力生产` }),
    "   ",
    JSON.stringify({ id: "2", note: "second-row" }),
    "",
    JSON.stringify({ id: "3", note: "trailing-no-newline" }),
  ];
  fs.writeFileSync(filePath, `${lines[0]}\r\n${lines[1]}\r\n${lines[2]}\n${lines[3]}\n${lines[4]}`);

  const seen: Array<{ line: string; index: number }> = [];
  forEachNonEmptyLineSync(filePath, (line, index) => seen.push({ line, index }));
  assert.equal(seen.length, 3);
  assert.deepEqual(
    seen.map((entry) => entry.index),
    [0, 1, 2],
  );
  assert.equal(utils.countJsonLinesFile(filePath), 3);
  assert.equal(utils.countRowsFile(filePath), 3);

  const parsed = utils.readJsonLines<{ id: string; note: string }>(filePath);
  assert.equal(parsed.length, 3);
  assert.equal(parsed[0]?.note, `${prefix}电力生产`);
  assert.equal(parsed[2]?.note, "trailing-no-newline");

  const badPath = path.join(dir, "bad.jsonl");
  fs.writeFileSync(badPath, '{"ok":true}\n\n{not-json}\n');
  assert.throws(() => utils.readJsonLines(badPath), /Invalid JSONL at bad\.jsonl:2:/u);
});
