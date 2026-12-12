import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./componentHarness.mjs";

test("context inspector tracks newest and pinned reports without rendering raw data", () => {
  const h = componentHarness("components/ContextInspector.tsx", "ContextInspector", {
    "../context/LocaleContext": { useLocale: () => ({ t: (_, en) => en }) }
  });
  assert.equal(h.render({reports: []}), null);
  const reports = [{at: 200, build_ms: 2, estimated_tokens: 20,
    relationship: {total: 12, verified: 0, recovered: 0, uncited: 11, rejected: 1},
    available: 50, content: "private body", layers: {relationship_context: 0, recalled: 0, working_summary: 30}, dropped: ["recalled"]},
    {at: 100, build_ms: 4, provider_input: 781}];
  const tree = h.render({reports});
  assert.match(JSON.stringify(tree), /0\/12 passed · 11 uncited · 1 unverified/);
  assert.match(JSON.stringify(tree), /No verified claims/);
  assert.match(JSON.stringify(tree), /Dynamic estimate/);
  assert.match(JSON.stringify(tree), /Prior context summary/);
  assert.doesNotMatch(JSON.stringify(tree), /private body/);
  tree.props.children[1].props.children[0].props.children[1].props.onChange({target: {value: "100"}});
  assert.match(JSON.stringify(h.render()), /781/);
  assert.doesNotMatch(JSON.stringify(h.render({reports: reports.slice(0, 1)})), /781/);
});
