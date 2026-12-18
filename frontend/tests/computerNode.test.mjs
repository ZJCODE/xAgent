import assert from "node:assert/strict";
import { readFileSync, writeFileSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { spawnSync } from "node:child_process";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/lib/computerNode.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const { installCommand } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);

test("one short command, pairing code outside the URL, full shell access", () => {
  const cmd = address => installCommand(address, "pair_test", "mac-abc");
  for (const address of ["ws://public.example.org", "wss://user@host", "wss://host/$(id)", "wss://host/foo;bad"]) {
    assert.equal(cmd(address), "");
  }
  assert.ok(cmd("wss://host").endsWith('sh "$u" full)'));
  assert.equal(installCommand("wss://host", "pair_x;bad", "mac-abc"), "");
});

test("remote IP addresses use WSS and preserve non-default ports", () => {
  for (const host of ["192.168.1.10", "203.0.113.12:8443"]) {
    const cmd = scheme => installCommand(scheme + "://" + host, "pair_test", "linux-abc");
    assert.ok(cmd("wss").includes("https://" + host + "/api/linux-node"));
    assert.equal(cmd("ws"), "");
  }
});

test("one command prefers GitHub and discards partial downloads before falling back", t => {
  const dir = mkdtempSync(join(tmpdir(), "node-install-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  writeFileSync(join(dir, "curl"), [
    "#!/bin/sh",
    '[ -z "$CODE" ] || exit 3',
    'echo "$2" >&2',
    'if [ "$FAIL" = 1 ] && [ "$1" = -fsm5 ]; then printf "bad-prefix"; exit 22; fi',
    "echo 'echo \"$CODE|$1|$2\"'",
  ].join("\n"), { mode: 0o700 });
  for (const platform of ["linux", "mac"]) {
    for (const fail of ["0", "1"]) {
      const cmd = installCommand("wss://host/path", "pair_test", platform + "-abc");
      assert.equal(cmd.split("\n").length, 1);
      const result = spawnSync("sh", ["-c", cmd], { encoding: "utf8", env: {
        PATH: dir + ":" + process.env.PATH, FAIL: fail,
      } });
      assert.equal(result.status, 0, result.stderr);
      const endpoint = "https://host/path/api/" + platform + "-node";
      assert.equal(result.stdout.trim(), "pair_test|" + endpoint + "|full");
      assert.equal(result.stderr.trim(), "https://raw.githubusercontent.com/ZJCODE/xAgent/main/xagent/node.sh" +
        (fail === "1" ? "\n" + endpoint : ""));
    }
  }
});

test("pairing always warns about shared shell access without a mode selector", async t => {
  const { componentHarness } = await import("./componentHarness.mjs");
  const previous = globalThis.window;
  globalThis.window = { setInterval() {}, clearInterval() {} };
  t.after(() => { globalThis.window = previous; });
  for (const platform of ["mac", "linux"]) {
    const setup = componentHarness("components/ComputerNode.tsx", "ComputerNodeSetup", {
      "../context/LocaleContext": { useLocale: () => ({ t: zh => zh }) },
      "../context/ToastContext": { useToast: () => ({}) },
      "./DeviceAddressHint": { DeviceAddressHint: "addressHint" },
      "../lib/clipboard": {}, "../lib/computerNode": { installCommand }, "./ui": { Button: "button", IconButton: "button" },
    });
    setup.render({
      id: platform + "-test", status: { api_url: "ws://localhost:8010" },
      pairing: { pairing_code: "pair_test", expires_at: new Date(Date.now() + 60000).toISOString() },
    });
    function flatten(tree) {
      if (Array.isArray(tree)) return tree.flatMap(flatten);
      return tree?.props ? [tree.props, ...flatten(tree.props.children)] : [];
    }
    const props = flatten(setup.tree);
    assert.ok(!props.some(p => p.type === "radio"));
    const warning = props.find(p => p.role === "alert");
    assert.match(warning.children.join(""), platform === "mac" ? /Mac/ : /服务账户/);
    const command = props.find(p => p.className === "node-command").value;
    assert.equal(command, installCommand("ws://localhost:8010", "pair_test", platform + "-test"));
    const address = flatten(setup.tree).find(p => p.placeholder === "wss://agent.example.com");
    address.onChange({ target: { value: "wss://agent.example.com" } });
    const updated = flatten(setup.render());
    assert.equal(updated.find(p => p.placeholder === "wss://agent.example.com").value, "wss://agent.example.com");
    assert.ok(updated.find(p => p.className === "node-command").value.includes("https://agent.example.com/api/" + platform + "-node"));
    setup.dispose();
  }
});

test("uninstall control copies only the matching local cleanup command", async () => {
  const { componentHarness } = await import("./componentHarness.mjs");
  let copied = "";
  const setup = componentHarness("components/ComputerNode.tsx", "NodeUninstall", {
    "../context/LocaleContext": { useLocale: () => ({ t: zh => zh }) },
    "../context/ToastContext": { useToast: () => ({ success() {} }) },
    "../lib/clipboard": { copyText: async cmd => { copied = cmd; return true; } },
    "../lib/computerNode": { installCommand }, "./ui": { Button: "button", IconButton: "button" },
    "./DeviceAddressHint": { DeviceAddressHint: "addressHint" },
  });
  for (const mac of [true, false]) {
    const tree = setup.render({ mac });
    const controls = tree.props.children;
    assert.deepEqual(controls.map(item => item.type), ["span", "code", "button"]);
    await controls.find(item => item.type === "button").props.onClick();
    assert.equal(controls.find(item => item.type === "code").props.children[0], copied);
    assert.equal(copied, mac ? "~/.local/bin/xagent-node uninstall" : "sudo xagent-node uninstall");
  }
  setup.dispose();
});

test("maintenance controls copy local commands and confirm only the selected action", async t => {
  const { componentHarness } = await import("./componentHarness.mjs");
  const copied = [];
  const errors = [];
  let canCopy = true;
  const setup = componentHarness("components/ComputerNode.tsx", "NodeCommands", {
    "../context/LocaleContext": { useLocale: () => ({ t: zh => zh }) },
    "../context/ToastContext": { useToast: () => ({ success() {}, error(text) { errors.push(text); } }) },
    "../lib/clipboard": { copyText: async cmd => { copied.push(cmd); return canCopy; } },
    "../lib/computerNode": { installCommand }, "./ui": { Button: "button", IconButton: "button" },
    "./DeviceAddressHint": { DeviceAddressHint: "addressHint" },
  });
  t.after(() => setup.dispose());
  for (const kind of ["mac-node", "linux-node"]) {
    const buttons = setup.render({ kind }).props.children;
    assert.deepEqual(buttons.map(b => b.props["aria-label"]), ["复制升级命令", "复制诊断命令"]);
    for (const [i, button] of buttons.entries()) {
      await button.props.onClick();
      assert.deepEqual(setup.render().props.children.map(b => b.props["data-copied"]), [i === 0, i === 1]);
    }
  }
  assert.deepEqual(copied, ["~/.local/bin/xagent-node update", "~/.local/bin/xagent-node doctor",
    "sudo xagent-node update", "sudo xagent-node doctor"]);
  canCopy = false;
  await setup.render().props.children[0].props.onClick();
  assert.deepEqual(errors, ["复制失败"]);
  assert.ok(setup.render().props.children.every(b => !b.props["data-copied"]));
});
