import assert from 'node:assert/strict';
import test from 'node:test';
import { componentHarness, flush } from './componentHarness.mjs';
const nodes = tree => tree && typeof tree === 'object' ? [tree, ...(tree.props?.children ?? []).flat(Infinity).flatMap(nodes)] : [];
const text = tree => typeof tree === 'string' ? tree : (tree?.props?.children ?? []).flat(Infinity).map(text).join('');
const find = (tree, type, label) => nodes(tree).find(node => node.type === type && (!label || text(node).includes(label)));

test('skill conflict preserves the draft and requires confirmed reload before saving again', async ctx => {
  const previous = globalThis.window;
  globalThis.window = { location: { href: 'http://localhost/skills', pathname: '/skills', search: '', hash: '' },
    history: { pushState() {}, replaceState() {} }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {} };
  const skill = { name: 'demo', path: 'demo', skill_file: 'demo/SKILL.md', description: 'Demo', enabled: true, valid: true };
  const initial = { path: skill.skill_file, name: 'SKILL.md', text: true, content: 'original', revision: 'first' };
  const external = { ...initial, content: 'external update', revision: 'second' };
  let reads = 0, writes = 0, discard = false;
  class ApiError extends Error { constructor() { super('changed'); this.code = 'revision_conflict'; this.detail = { current: external }; } }
  const controls = componentHarness('components/TextEditor.tsx', 'FileEditorActions', {
    'lucide-react': new Proxy({}, { get: (_, name) => name }),
    '../context/LocaleContext': { useLocale: () => ({ t: (_, en) => en }) },
    './ui': { Button: 'Button', IconButton: 'IconButton' },
  });
  const h = componentHarness('pages/SkillsPage.tsx', 'SkillsPage', {
    'lucide-react': new Proxy({}, { get: (_, name) => name }),
    '../components/ConfirmDialog': { ConfirmDialog: 'ConfirmDialog' }, '../components/FileTree': { FileTree: 'FileTree', FileSearchResults: 'FileSearchResults' },
    '../components/Markdown': { Markdown: 'Markdown' }, '../components/TextEditor': { TextEditor: 'TextEditor', FileEditorActions: 'FileEditorActions' },
    '../components/ui': Object.fromEntries(['BrowserLayout','Button','EmptyState','IconButton','PageShell','PageToolbar','SearchField','StatusBadge'].map(x => [x, x])),
    '../context/LocaleContext': { useLocale: () => ({ t: (_, en) => en }) },
    '../context/NavigationContext': { useNavigation: () => ({ navigate() {} }) },
    '../context/ToastContext': { useToast: () => ({ success() {}, info() {} }) },
    '../context/UnsavedChangesContext': { useUnsavedChanges: () => ({ setDirty() {}, confirmDiscard: async () => discard }) },
    '../lib/format': { classNames: (...args) => args.filter(Boolean).join(' '), formatBytes: String, formatTimestamp: String },
    '../lib/api': { ApiError, getSkillsInfo: async () => ({ count: 1, skills: [skill] }),
      getSkillsTree: async () => ({ tree: [], skills: [skill] }), readSkillFile: async () => ++reads === 1 ? initial : external,
      writeSkillFile: async () => { writes++; throw new ApiError(); } },
  });
  const editorButton = label => find(controls.render(find(h.tree, 'FileEditorActions').props), 'Button', label);
  ctx.after(() => { controls.dispose(); h.dispose(); globalThis.window = previous; });
  h.render(); await flush(); h.render();
  await find(h.tree, 'Button', 'Inspect').props.onClick(); await flush(); h.render();
  editorButton('Edit').props.onClick(); h.render();
  find(h.tree, 'TextEditor').props.onChange('my draft'); h.render();
  editorButton('Save').props.onClick(); await flush(); h.render();
  assert.equal(find(h.tree, 'TextEditor').props.value, 'my draft');
  assert.equal(editorButton('Save').props.disabled, true);
  find(h.tree, 'TextEditor').props.onSave(); await flush(); assert.equal(writes, 1);
  find(h.tree, 'Button', 'Reload').props.onClick(); await flush(); h.render();
  assert.equal(find(h.tree, 'TextEditor').props.value, 'my draft');
  discard = true; find(h.tree, 'Button', 'Reload').props.onClick(); await flush(); h.render();
  assert.equal(find(h.tree, 'TextEditor').props.value, 'external update');
});
