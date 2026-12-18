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

test("one short command, pairing code outside the URL, explicit elevated modes", () => {
  const cmd = (address, mode = "observer") => installCommand(address, "pair_test", "mac-abc", mode);
  for (const address of ["ws://public.example.org", "wss://user@host", "wss://host/$(id)", "wss://host/foo;bad"]) {
    assert.equal(cmd(address), "");
  }
  assert.equal(cmd("wss://host", "bad;cmd"), "");
  assert.equal(installCommand("wss://host", "pair_x;bad", "mac-abc", "observer"), "");
});

test("remote IP addresses use WSS and preserve non-default ports", () => {
  for (const host of ["192.168.1.10", "203.0.113.12:8443"]) {
    const cmd = scheme => installCommand(scheme + "://" + host, "pair_test", "linux-abc", "observer");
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
      const mode = fail === "1" ? "operator" : "observer";
      const cmd = installCommand("wss://host/path", "pair_test", platform + "-abc", mode);
      assert.equal(cmd.split("\n").length, 1);
      const result = spawnSync("sh", ["-c", cmd], { encoding: "utf8", env: {
        PATH: dir + ":" + process.env.PATH, FAIL: fail,
      } });
      assert.equal(result.status, 0, result.stderr);
      const endpoint = "https://host/path/api/" + platform + "-node";
      assert.equal(result.stdout.trim(), "pair_test|" + endpoint + "|" + (fail === "1" ? mode : ""));
      assert.equal(result.stderr.trim(), "https://raw.githubusercontent.com/ZJCODE/xAgent/main/xagent/node.sh" +
        (fail === "1" ? "\n" + endpoint : ""));
    }
  }
});

test("shared permission cards keep the command and platform warning in sync", async t => {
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
    const radios = () => flatten(setup.render()).filter(p => p.type === "radio");
    assert.deepEqual(radios().filter(p => p.checked).map(p => p.value), ["observer"]);
    for (const value of ["operator", "full", "observer"]) {
      radios().find(p => p.value === value).onChange();
      assert.deepEqual(radios().filter(p => p.checked).map(p => p.value), [value]);
      const props = flatten(setup.tree);
      const warning = props.find(p => p.role === "alert");
      const command = props.find(p => p.className === "node-command").value;
      assert.equal(command, installCommand("ws://localhost:8010", "pair_test", platform + "-test", value));
      if (value === "full") assert.match(warning.children.join(""), platform === "mac" ? /Mac/ : /服务账户/);
      else assert.equal(warning, undefined);
    }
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

test("maintenance commands stay local and never contain device supplied text", async () => {
  const { componentHarness } = await import("./componentHarness.mjs");
  const copied = [];
  const setup = componentHarness("components/ComputerNode.tsx", "ComputerNodeInfo", {
    "../context/LocaleContext": { useLocale: () => ({ t: zh => zh }) },
    "../context/ToastContext": { useToast: () => ({ success() {} }) },
    "../lib/clipboard": { copyText: async cmd => { copied.push(cmd); return true; } },
    "../lib/computerNode": { installCommand }, "./ui": { Button: "button", IconButton: "button" },
    "./DeviceAddressHint": { DeviceAddressHint: "addressHint" },
  });
  for (const kind of ["mac-node", "linux-node"]) {
    const tree = setup.render({ metadata: { kind, mode: "full", arch: "ignored; bad", version: "1.0.0",
      desktop: { screen_recording: true, accessibility: false } } });
    if (kind === "mac-node") assert.match(JSON.stringify(tree), /当前只能截图/);
    for (const button of tree.props.children.at(-1).props.children) await button.props.onClick();
  }
  assert.deepEqual(copied, ["~/.local/bin/xagent-node update", "~/.local/bin/xagent-node doctor",
    "sudo xagent-node update", "sudo xagent-node doctor"]);
  setup.dispose();
});
