import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/lib/agentNaming.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const { AGENT_ID_PATTERN, deriveAgentSlug, resolveAgentDisplayName, resolveUniqueAgentSlug } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);

test("deriveAgentSlug supports Chinese, uppercase, spaces, and collision suffixes", () => {
  const existing = new Set(["agent", "nova"]);
  const chineseSlug = deriveAgentSlug("小禾", existing);
  assert.equal(chineseSlug, "agent-2");
  assert.match(chineseSlug, AGENT_ID_PATTERN);

  const spacedSlug = deriveAgentSlug("My Research Buddy", existing);
  assert.equal(spacedSlug, "my-research-buddy");
  assert.match(spacedSlug, AGENT_ID_PATTERN);

  const collided = deriveAgentSlug("Nova", existing);
  assert.equal(collided, "nova-2");
  assert.match(collided, AGENT_ID_PATTERN);
});

test("resolveUniqueAgentSlug skips leftover unregistered directories automatically", async () => {
  const existing = new Set(["nova"]);
  const leftoverDirs = new Set(["nova-2", "nova-3"]);

  const slug = await resolveUniqueAgentSlug("Nova", existing, async (candidate) => !leftoverDirs.has(candidate));
  assert.equal(slug, "nova-4");
  assert.match(slug, AGENT_ID_PATTERN);
});

test("resolveAgentDisplayName prefers natural title over internal slug", () => {
  assert.equal(resolveAgentDisplayName({ name: "agent-2", title: "小禾" }), "小禾");
  assert.equal(resolveAgentDisplayName({ name: "nova", title: "" }), "nova");
  assert.equal(resolveAgentDisplayName(null), "");
});
