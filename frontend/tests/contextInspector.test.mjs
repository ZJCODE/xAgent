import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./componentHarness.mjs";

test("context inspector tracks newest and pinned reports without rendering raw data", () => {
  const h = componentHarness("components/ContextInspector.tsx", "ContextInspector", {
    "../context/LocaleContext": { useLocale: () => ({ t: (_, en) => en }) }
  });
  assert.equal(h.render({reports: []}), null);
  const reports = [{at: 200, build_ms: 2, estimated_tokens: 20,
    first_text_ms: 321, model_ms: [111, 207], tool_calls: 2, repeat_calls: 1, tool_chars: 567,
    available: 50, direct_card_chars: 12, content: "private body", layers: {recalled: 0, working_summary: 30}, dropped: ["recalled"]},
    {at: 100, build_ms: 4, provider_input: 781}];
  const tree = h.render({reports});
  assert.match(JSON.stringify(tree), /Dynamic estimate/);
  for (const metric of ["321 ms", "111 → 207", "Model rounds", "Tool calls", "Repeat calls", "567"]) {
    assert.ok(JSON.stringify(tree).includes(metric), metric);
  }
  assert.match(JSON.stringify(tree), /Read speaker card directly, 12 characters/);
  assert.match(JSON.stringify(tree), /Prior context summary/);
  assert.doesNotMatch(JSON.stringify(tree), /private body/);
  tree.props.children[1].props.children[0].props.children[1].props.onChange({target: {value: "100"}});
  assert.match(JSON.stringify(h.render()), /781/);
  assert.doesNotMatch(JSON.stringify(h.render({reports: reports.slice(0, 1)})), /781/);
});

test("room reports distinguish public speaker information from private cards", () => {
  const h = componentHarness("components/ContextInspector.tsx", "ContextInspector", {
    "../context/LocaleContext": { useLocale: () => ({ t: (_, en) => en }) }
  });
  const turn = {at: 1, room: true, build_ms: 1, available: 100, estimated_tokens: 50,
    room_card: true, layers: {relationship_context: 25}};
  const render = row => JSON.stringify(h.render({reports: [row]}));
  assert.match(render(turn), /private background/);
  assert.doesNotMatch(render({...turn, dropped: ["relationship_context"]}), /private background/);
  assert.match(render({...turn, room_card: false, layers: {relationship_context: 0}}), /No room-visible details/);
});
