import fs from "node:fs";
import path from "node:path";

import { inside } from "../foundry-runtime-context-fs.ts";

export const RETAINED_SCOPE_FILES = new Set([
  "import-ledger",
  "scope-control-receipt.json",
  "scope-prune-report.json",
  "scope-run-report.json",
]);

export interface ScopePruneResult {
  removed_entries: string[];
  removed_bytes: number;
  failed_entries: string[];
}

function lstatOrNull(filePath: string): fs.Stats | null {
  try {
    return fs.lstatSync(filePath);
  } catch {
    return null;
  }
}

export function pathIsInside(directory: string, candidate: string): boolean {
  return inside(path.resolve(directory), path.resolve(candidate));
}

export function firstSymlinkOnPath(root: string, candidate: string): string | null {
  if (!pathIsInside(root, candidate)) return candidate;
  let current = path.resolve(root);
  if (lstatOrNull(current)?.isSymbolicLink()) return current;
  const relative = path.relative(current, path.resolve(candidate));
  for (const segment of relative.split(path.sep).filter(Boolean)) {
    current = path.join(current, segment);
    const stat = lstatOrNull(current);
    if (!stat) break;
    if (stat.isSymbolicLink()) return current;
  }
  return null;
}

export function firstUnsafeScopeEntry(scopeDir: string): string | null {
  const root = fs.lstatSync(scopeDir);
  if (!root.isDirectory() || root.isSymbolicLink()) return scopeDir;
  const pending = [scopeDir];
  while (pending.length > 0) {
    const current = pending.pop()!;
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const next = path.join(current, entry.name);
      if (entry.isSymbolicLink()) return next;
      if (entry.isDirectory()) pending.push(next);
    }
  }
  return null;
}

function treeBytes(root: string): number {
  const stat = fs.lstatSync(root);
  if (stat.isSymbolicLink()) throw new Error(`Refusing to size symlinked scratch: ${root}`);
  if (stat.isFile()) return stat.size;
  if (!stat.isDirectory()) return 0;
  return fs.readdirSync(root).reduce((total, name) => total + treeBytes(path.join(root, name)), 0);
}

export function pruneScopeScratch(scopeDir: string): ScopePruneResult {
  const removedEntries: string[] = [];
  const failedEntries: string[] = [];
  let removedBytes = 0;
  for (const entry of fs.readdirSync(scopeDir, { withFileTypes: true })) {
    if (RETAINED_SCOPE_FILES.has(entry.name)) continue;
    const target = path.join(scopeDir, entry.name);
    try {
      removedBytes += treeBytes(target);
      fs.rmSync(target, { recursive: true, force: true });
      removedEntries.push(entry.name);
    } catch {
      failedEntries.push(entry.name);
    }
  }
  return {
    removed_entries: removedEntries.sort(),
    removed_bytes: removedBytes,
    failed_entries: failedEntries.sort(),
  };
}
