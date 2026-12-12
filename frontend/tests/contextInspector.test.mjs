import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./componentHarness.mjs";

test("context inspector tracks newest and pinned reports without rendering raw data", () => {
  const h = componentHarness("components/ContextInspector.tsx", "ContextInspector", {
    "../context/LocaleContext": { useLocale: () => ({ t: (_, en) => en }) }
  });
  assert.equal(h.render({reports: []}), null);
  const reports = [{at: 200, mode: "shadow", build_ms: 2, estimated_tokens: 20,
    available: 50, content: "private body", layers: {recalled: 0}, dropped: ["recalled"]},
    {at: 100, mode: "dynamic", build_ms: 4, provider_input: 781}];
  const tree = h.render({reports});
  assert.match(JSON.stringify(tree), /Shadow estimate/);
  assert.doesNotMatch(JSON.stringify(tree), /private body/);
  tree.props.children[1].props.children[0].props.children[1].props.onChange({target: {value: "100"}});
  assert.match(JSON.stringify(h.render()), /781/);
  assert.doesNotMatch(JSON.stringify(h.render({reports: reports.slice(0, 1)})), /781/);
});
