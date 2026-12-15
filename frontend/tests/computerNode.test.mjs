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
