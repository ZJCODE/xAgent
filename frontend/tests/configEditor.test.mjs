import assert from 'node:assert/strict';
import test from 'node:test';
import { componentHarness, deferred, flush } from './componentHarness.mjs';
const nodes = tree => tree && typeof tree === 'object' ? [tree, ...(tree.props?.children ?? []).flat(Infinity).flatMap(nodes)] : [];
const text = tree => typeof tree === 'string' ? tree : (tree?.props?.children ?? []).flat(Infinity).map(text).join('');
const find = (tree, type, label) => nodes(tree).find(node => node.type === type && (!label || text(node).includes(label)));
const t = (_, en) => en;

async function harness(ctx, update) {
  const previous = globalThis.window;
  globalThis.window = { location: { hash: '#advanced' }, addEventListener() {}, removeEventListener() {} };
  let discard = false;
  const dirty = [], updates = [], runtimeRefreshes = [];
  const config = { config: "provider:\n  api_key: '****'\n  model: old\n", path: '/tmp/demo/config.yaml' };
  const refreshRuntime = async () => runtimeRefreshes.push(true);
  const refreshAgents = async () => {};
  const setDirty = value => dirty.push(value);
  const confirmDiscard = async () => discard;
  const h = componentHarness('pages/AgentPage.tsx', 'AgentPage', {
    'lucide-react': new Proxy({}, { get: (_, name) => name }),
    '../context/AgentRuntimeContext': { useAgentRuntime: () => ({ data: { channels: [] }, refresh: refreshRuntime }) },
    '../components/AgentPermissionCard': { AgentPermissionCard: 'AgentPermissionCard' },
    '../components/AgentRuntimeOverview': { AgentRuntimeOverview: 'AgentRuntimeOverview' },
    '../components/ConfirmDialog': { ConfirmDialog: 'ConfirmDialog' },
    '../components/FeatureSetupModal': { FeatureSetupModal: 'FeatureSetupModal' },
    '../components/VoiceSettingsDialog': { VoiceSettingsDialog: 'VoiceSettingsDialog' },
    '../components/ui': Object.fromEntries(['Button','EmptyState','IconButton','PageShell','PageToolbar','PanelHeader','Switch'].map(name => [name,name])),
    '../context/AgentSessionContext': { useAgentSession: () => ({ agents: [{ name: 'demo' }], selectedAgent: 'demo', refresh: refreshAgents }) },
    '../context/LocaleContext': { agentDisplayName: () => 'Demo', useLocale: () => ({ t, trBackend: t }) },
    '../context/NavigationContext': { useNavigation: () => ({}) },
    '../context/ToastContext': { useToast: () => ({ success() {}, info() {} }) },
    '../context/UnsavedChangesContext': { useUnsavedChanges: () => ({ setDirty, confirmDiscard }) },
    '../lib/clipboard': { copyText: async () => true },
    '../lib/format': { classNames: (...args) => args.filter(Boolean).join(' ') },
    '../lib/api': {
      getAgentInfo: async () => ({ identity: 'persona', identity_editable: true }),
      getAgentIdentity: async () => ({ identity: 'persona' }), getAgentEditSetupSchema: async () => ({ features: [] }),
      getAgentVoiceSettings: async () => ({ configured: false }), getDevices: async () => ({ devices: [] }),
      getSkillsInfo: async () => ({ count: 0 }), getAgentConfig: async () => config,
      updateAgentConfig: value => { updates.push(value); return update(value); },
    },
  });
  ctx.after(() => { h.dispose(); globalThis.window = previous; });
  h.render(); await flush(); h.render();
  find(h.tree, 'button', 'Raw Config').props.onClick(); h.render(); await flush(); h.render();
  return { h, config, updates, dirty, runtimeRefreshes,
    editor() { return nodes(h.tree).find(node => node.type === 'textarea' && node.props['aria-label'] === 'Configuration'); },
    button(label) { return find(h.tree, 'Button', label); },
    async edit(value) { this.editor().props.onChange({ target: { value } }); h.render(); },
    allowDiscard() { discard = true; } };
}

test('configuration editor retains invalid drafts, blocks duplicate saves, and refreshes runtime after success', async ctx => {
  const first = deferred(); let attempt = 0;
  const x = await harness(ctx, value => ++attempt === 1 ? first.promise : Promise.resolve({ config: value }));
  assert.equal(x.editor().props.readOnly, undefined);
  const draft = x.config.config.replace('old', 'new'); await x.edit(draft);
  assert.equal(x.dirty.at(-1), true);
  const save = x.button('Save').props.onClick;
  save(); save(); assert.equal(x.updates.length, 1);
  first.reject(new Error('Invalid YAML')); await flush(); x.h.render();
  assert.equal(x.editor().props.value, draft);
  assert.match(text(nodes(x.h.tree).find(node => node.props.role === 'dialog')), /Invalid YAML/);
  x.button('Cancel').props.onClick(); await flush(); x.h.render();
  assert.equal(x.editor().props.value, draft);
  x.button('Save').props.onClick(); await flush(); x.h.render();
  assert.equal(x.updates.length, 2); assert.equal(x.updates[1], draft);
  assert.equal(x.runtimeRefreshes.length, 1); assert.equal(x.dirty.at(-1), false);
  assert.equal(x.editor(), undefined);
});

test('empty configuration is rejected locally and reverting removes unsaved changes', async ctx => {
  const x = await harness(ctx, async () => { throw new Error('must not save'); });
  await x.edit('   '); x.button('Save').props.onClick(); await flush(); x.h.render();
  assert.equal(x.updates.length, 0); assert.match(text(x.h.tree), /Config cannot be empty/);
  x.button('Revert').props.onClick(); x.h.render();
  assert.equal(x.editor().props.value, x.config.config); assert.equal(x.dirty.at(-1), false);
  assert.equal(x.button('Save').props.disabled, true);
  await x.edit('another draft'); x.allowDiscard(); x.button('Cancel').props.onClick(); await flush(); x.h.render();
  assert.equal(x.editor(), undefined); assert.equal(x.dirty.at(-1), false);
});
