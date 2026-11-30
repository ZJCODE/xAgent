import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/lib/lazyTree.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const {
  ancestorDirectoryPaths,
  applyDirectorySnapshots,
  findNodeByPath,
  pruneDeletedPaths,
  setDirectoryChildren,
} = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`);

test("ancestorDirectoryPaths extracts ordered parent directories", () => {
  assert.deepEqual(ancestorDirectoryPaths("readme.md"), []);
  assert.deepEqual(ancestorDirectoryPaths("/notes/today.md"), ["notes"]);
  assert.deepEqual(ancestorDirectoryPaths("assets/inbound/web/images/chart.png"), [
    "assets",
    "assets/inbound",
    "assets/inbound/web",
    "assets/inbound/web/images",
  ]);
});

test("setDirectoryChildren populates nested directory children and preserves deeper loaded subtrees", () => {
  const initial = [
    { name: "assets", path: "assets", type: "dir", has_children: true },
    { name: "readme.md", path: "readme.md", type: "file" },
  ];

  const step1 = setDirectoryChildren(initial, "assets", [
    { name: "images", path: "assets/images", type: "dir", has_children: true },
  ]);
  const step2 = setDirectoryChildren(step1, "assets/images", [
    { name: "logo.png", path: "assets/images/logo.png", type: "file" },
  ]);

  // Reloading shallow "assets" keeps already-loaded grandchildren under "assets/images".
  const refreshedAssets = setDirectoryChildren(step2, "assets", [
    { name: "images", path: "assets/images", type: "dir", has_children: true },
    { name: "report.pdf", path: "assets/report.pdf", type: "file" },
  ]);

  const foundLogo = findNodeByPath(refreshedAssets, "assets/images/logo.png");
  assert.ok(foundLogo);
  assert.equal(foundLogo.name, "logo.png");
  assert.ok(findNodeByPath(refreshedAssets, "assets/report.pdf"));
});

test("applyDirectorySnapshots stitches snapshots top-down regardless of map insertion order", () => {
  const root = [{ name: "daily", path: "daily", type: "dir", has_children: true }];
  const snapshots = new Map([
    ["daily/2026/11", [{ name: "30.md", path: "daily/2026/11/30.md", type: "file" }]],
    ["daily", [{ name: "2026", path: "daily/2026", type: "dir", has_children: true }]],
    ["daily/2026", [{ name: "11", path: "daily/2026/11", type: "dir", has_children: true }]],
  ]);

  const merged = applyDirectorySnapshots(root, snapshots);
  const leaf = findNodeByPath(merged, "daily/2026/11/30.md");
  assert.ok(leaf);
  assert.equal(leaf.type, "file");
});

test("pruneDeletedPaths drops deleted folder and all nested descendants", () => {
  const expanded = new Set(["assets", "assets/inbound", "assets/inbound/images", "notes"]);
  const pruned = pruneDeletedPaths(expanded, "assets/inbound");
  assert.deepEqual(Array.from(pruned), ["assets", "notes"]);
});
