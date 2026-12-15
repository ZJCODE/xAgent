import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness, flush } from "./componentHarness.mjs";

function elements(tree) {
  if (Array.isArray(tree)) return tree.flatMap(elements);
  if (!tree?.props) return [];
  return [tree, ...elements(tree.props.children)];
}

test("custom devices show a code immediately and opening the guide preserves it", async t => {
  let count = 0;
  const previous = globalThis.window;
  globalThis.window = { setInterval: () => 1, clearInterval() {} };
  const panel = componentHarness("components/DevicePanel.tsx", "DevicePanel", {
    "../context/AgentSessionContext": { useAgentSession: () => ({ agents: [], selectedAgent: "test" }) },
    "../context/AgentRuntimeContext": { useAgentRuntime: () => ({}) },
    "../context/LocaleContext": { useLocale: () => ({ t: zh => zh }) },
    "../context/ToastContext": { useToast: () => ({}) },
    "../lib/api": {
      getDevices: async () => ({ api_available: true, runtime_available: true, api_url: "ws://localhost", devices: [] }),
      createDevicePairing: async () => ({ pairing_code: "test-" + ++count }),
    },
    "../lib/clipboard": {}, "../lib/computerNode": {}, "./ComputerNode": {},
    "./ui": { Button: "button" }, "./ConfirmDialog": {}, "./DeviceDetailsForm": {},
    "./DeviceConnectionHelp": { DeviceConnectionHelp: "guide" },
  });
  t.after(() => { panel.dispose(); globalThis.window = previous; });
  const controls = () => elements(panel.render());
  const guide = () => controls().find(e => e.type === "guide").props;
  const custom = () => controls().filter(e => e.type === "button" && "aria-pressed" in e.props)[2];
  const code = () => controls().find(e => e.type === "input" && e.props.value === "test-1");
  panel.render({ standalone: true });
  await flush();
  custom().props.onClick();
  await flush();
  assert.ok(code());
  assert.equal(guide().open, false);
  controls().find(e => e.type === "button" && e.props.children.includes("配对指南")).props.onClick();
  assert.equal(guide().open, true);
  guide().onClose();
  assert.equal(guide().open, false);
  custom().props.onClick();
  await flush();
  assert.ok(code());
  assert.equal(count, 1);
});
