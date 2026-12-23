import assert from 'node:assert/strict';
import test from 'node:test';
import { componentHarness, flush } from './componentHarness.mjs';

const nodes = tree => tree && typeof tree === 'object'
  ? [tree, ...(tree.props?.children ?? []).flat(Infinity).flatMap(nodes)] : [];
const switches = tree => nodes(tree).filter(node => node.type === 'Switch').map(node => node.props);
const text = tree => typeof tree === 'string' ? tree : (tree?.props?.children ?? []).flat(Infinity).map(text).join('');

test('permissions reflect saved values, current isolation and restart changes', async ctx => {
  const active = { subconscious_tools_enabled: false, allow_outside_workspace: false };
  const data = { saved: { ...active }, active, shell: 'unavailable', wake_enabled: true, activity: [] };
  const runtime = { runtime_running: true, needs_restart: false };
  const changes = [];
  const h = componentHarness('components/AgentPermissionCard.tsx', 'AgentPermissionCard', {
    '../context/AgentRuntimeContext': { useAgentRuntime: () => ({ runtime, refresh: async () => {} }) },
    '../context/LocaleContext': { useLocale: () => ({ t: (_, en) => en }) },
    '../context/ToastContext': { useToast: () => ({ success() {} }) },
    './ui': { Switch: 'Switch' },
    '../lib/api': {
      getAgentPermissions: async () => structuredClone(data),
      setAgentPermission: async (name, value) => {
        changes.push([name, value]);
        data.saved[name] = value;
        return structuredClone(data);
      },
    },
  });
  ctx.after(() => h.dispose());
  h.render(); await flush(); h.render();
  assert.deepEqual(switches(h.tree).map(s => s.checked), [false, false]);
  assert.match(text(h.tree), /Local commands disabled/);
  data.shell = 'sandbox';
  for (const i of [0, 1]) {
    switches(h.tree)[i].onChange(true);
    await flush(); h.render();
  }
  assert.deepEqual(changes, [['subconscious_tools_enabled', true], ['allow_outside_workspace', true]]);
  assert.match(text(h.tree), /have network access.*read and write.*workspace and skills/);
  assert.match(text(h.tree), /unattended/);
  assert.match(text(h.tree), /Still off until restart/);
  data.active = { ...data.saved };
  data.shell = 'host';
  runtime.runtime_running = false;
  h.render(); await flush(); h.render();
  assert.doesNotMatch(text(h.tree), /Still off until restart/);
  assert.match(text(h.tree), /host account permissions/);
});
