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
      createDevicePairing: async () => ({ pairing_code: "test-" + ++count, node_suffix: "abc" }),
    },
    "./DeviceAddressHint": { DeviceAddressHint: "addressHint" },
    "../lib/clipboard": {}, "../lib/computerNode": { buildsFor: () => true }, "./ComputerNode": { ComputerNodeSetup: "nodeSetup" },
    "./ui": { Button: "button" }, "./ConfirmDialog": {}, "./DeviceDetailsForm": {},
    "./DeviceGatewayCard": { DeviceGatewayCard: "gatewayCard" },
    "./DeviceConnectionHelp": { DeviceConnectionHelp: "guide" },
  });
  t.after(() => { panel.dispose(); globalThis.window = previous; });
  const controls = () => elements(panel.render());
  const guide = () => controls().find(e => e.type === "guide").props;
  const tabs = () => controls().filter(e => e.type === "button" && "aria-pressed" in e.props);
  const custom = () => tabs()[2];
  const advanced = () => controls().some(e => e.type === "details");
  const code = () => controls().find(e => e.type === "input" && e.props.value === "test-1");
  panel.render({ standalone: true });
  await flush();
  assert.equal(advanced(), false);
  custom().props.onClick();
  await flush();
  assert.ok(code());
  assert.equal(controls().find(e => e.type === "addressHint").props.custom, true);
  assert.equal(advanced(), true);
  assert.equal(guide().open, false);
  controls().find(e => e.type === "button" && e.props.children.includes("配对指南")).props.onClick();
  assert.equal(guide().open, true);
  guide().onClose();
  assert.equal(guide().open, false);
  custom().props.onClick();
  await flush();
  assert.ok(code());
  assert.equal(count, 1);
  for (const [index, platform] of ["linux", "mac"].entries()) {
    tabs()[index].props.onClick();
    await flush();
    assert.equal(controls().find(e => e.type === "nodeSetup").props.id, platform + "-abc");
    assert.equal(advanced(), false);
  }
});

test("DeviceGatewayCard edits, tests /api/ready, and saves public device URL", async t => {
  let savedUrl = "";
  let updatedCount = 0;
  let nextCheck = {
    ok: false,
    code: "wrong_target_web",
    status_code: 200,
    probe_url: "https://device.example.com/api/ready",
    device_url: "https://device.example.com",
    detail: "wrong target",
  };
  const card = componentHarness("components/DeviceGatewayCard.tsx", "DeviceGatewayCard", {
    "../context/LocaleContext": { useLocale: () => ({ t: zh => zh }) },
    "../context/ToastContext": { useToast: () => ({ success() {}, info() {} }) },
    "../lib/api": {
      getDeviceGatewaySettings: async () => ({
        device_url: savedUrl,
        web_url: "https://xagent.example.com",
        device_gateway_enabled: true,
        device_gateway_listen: "127.0.0.1:1416",
        config_path: "/tmp/.xagent/config.yaml",
      }),
      updateDeviceGatewayUrl: async (url) => {
        savedUrl = url;
        return {
          device_url: savedUrl,
          web_url: "https://xagent.example.com",
          device_gateway_enabled: true,
          device_gateway_listen: "127.0.0.1:1416",
          config_path: "/tmp/.xagent/config.yaml",
        };
      },
      checkDeviceGatewayUrl: async () => nextCheck,
    },
    "./ui": { Button: "button", StatusBadge: "badge" },
  });
  t.after(() => card.dispose());

  const controls = () => elements(card.render({
    selectedAgent: "alpha",
    onUpdated: async () => { updatedCount += 1; },
  }));
  const findButton = (label) => controls().find(
    e => e.type === "button" && Array.isArray(e.props.children)
      ? e.props.children.includes(label)
      : e.type === "button" && e.props.children === label,
  );

  controls();
  await flush();
  findButton("配置公网域名").props.onClick();
  await flush();

  const input = controls().find(e => e.type === "input");
  assert.ok(input);
  input.props.onChange({ target: { value: "https://device.example.com" } });
  await flush();

  findButton("测试连通性").props.onClick();
  await flush();
  const statusEl = controls().find(e => e.props.role === "status");
  assert.ok(statusEl);
  assert.match(JSON.stringify(statusEl.props.children), /127\.0\.0\.1:1416/);

  nextCheck = {
    ok: true,
    code: "ok",
    status_code: 200,
    probe_url: "https://device.example.com/api/ready",
    device_url: "https://device.example.com",
    detail: "Device Gateway is reachable.",
  };
  findButton("测试连通性").props.onClick();
  await flush();
  assert.match(JSON.stringify(controls().find(e => e.props.role === "status").props.children), /\/api\/ready/);

  findButton("保存").props.onClick();
  await flush();
  assert.equal(savedUrl, "https://device.example.com");
  assert.equal(updatedCount, 1);
  assert.ok(findButton("检测连通性"));
});
