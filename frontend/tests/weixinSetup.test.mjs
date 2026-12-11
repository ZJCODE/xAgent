import assert from 'node:assert/strict';
import test from 'node:test';
import { componentHarness, deferred, flush } from './componentHarness.mjs';
const t = (_zh, en) => en;
function nodes(tree) { return tree && typeof tree === 'object' ? [tree, ...(tree.props?.children ?? []).flat(Infinity).flatMap(nodes)] : []; }
function harness(ctx, setup) {
  const previous = globalThis.window;
  globalThis.window = { addEventListener() {}, removeEventListener() {} };
  let completed = 0, closed = 0;
  const calls = [];
  const h = componentHarness('components/WeixinSetupDialog.tsx', 'WeixinSetupDialog', {
    'lucide-react': { X: 'X' }, './QrAuthPanel': { QrAuthPanel: 'QR' },
    './ui': { Button: 'Button', IconButton: 'IconButton' }, '../context/LocaleContext': { useLocale: () => ({ t }) },
    '../lib/api': { getChannelSetupSchema: async () => ({ defaults: { base_url: 'base', cdn_base_url: 'cdn' } }),
      setupChannel: (...args) => { calls.push(args); return setup(...args); } },
  });
  h.render({ onClose: () => closed++, onComplete: () => completed++ });
  ctx.after(() => { h.dispose(); globalThis.window = previous; });
  return { h, calls, get completed() { return completed; }, get closed() { return closed; },
    qr() { return nodes(h.render()).find(node => node.type === 'QR'); },
    button(label) { return nodes(h.render()).find(node => node.type === 'Button' && node.props.children.includes(label)); } };
}
test('QR authorization saves once, and failed saves retry the same credentials', async ctx => {
  const first = deferred(); let attempt = 0;
  const x = harness(ctx, () => ++attempt === 1 ? first.promise : Promise.resolve()); await flush();
  const confirmed = x.qr().props.onConfirmed;
  confirmed({ account_id: 'a', credentials: { token: 'secret' } }); confirmed({ account_id: 'duplicate' });
  assert.equal(x.calls.length, 1);
  assert.equal(x.calls[0][1].selection.base_url, 'base');
  first.reject(new Error('save failed')); await flush();
  assert.equal(x.completed, 0); assert.equal(x.closed, 0);
  x.button('Retry saving').props.onClick(); await flush();
  assert.equal(x.calls.length, 2); assert.deepEqual(x.calls[0], x.calls[1]);
  assert.equal(x.completed, 1); assert.equal(x.closed, 1);
});
test('switched Agent ignores late authorization and pending save callbacks', async ctx => {
  const saving = deferred(); const x = harness(ctx, () => saving.promise); await flush();
  const confirm = x.qr().props.onConfirmed;
  confirm({ account_id: 'a' }); x.h.dispose(); saving.resolve(); await flush();
  confirm({ account_id: 'late' });
  assert.equal(x.calls.length, 1); assert.equal(x.closed, 0); assert.equal(x.completed, 0);
});
test('regenerating a QR invalidates the previous authorization callback', async ctx => {
  const x = harness(ctx, async () => {}); await flush();
  const old = x.qr().props.onConfirmed;
  x.button('New QR code').props.onClick(); x.h.render(); await flush(); x.h.render();
  old({ account_id: 'old' }); assert.equal(x.calls.length, 0);
  x.qr().props.onConfirmed({ account_id: 'new' }); await flush(); assert.equal(x.calls.length, 1);
});
test('closed QR panels discard late poll responses and cancel their session', async ctx => {
  const previous = globalThis.window;
  const timers = new Map(); globalThis.window = { setInterval: fn => { timers.set(1, fn); return 1; }, clearInterval: id => timers.delete(id) };
  const poll = deferred(), confirmed = [], cancelled = [];
  const h = componentHarness('components/QrAuthPanel.tsx', 'QrAuthPanel', {
    '../context/LocaleContext': { useLocale: () => ({ t }) },
    '../lib/api': { startChannelQr: async () => ({ session_id: 's' }), pollChannelQr: () => poll.promise,
      cancelChannelQr: async (...args) => cancelled.push(args) },
  });
  ctx.after(() => { h.dispose(); globalThis.window = previous; });
  h.render({ channel: 'weixin', onConfirmed: value => confirmed.push(value) }); await flush(); h.render();
  h.dispose(); poll.resolve({ status: 'confirmed', result: { account_id: 'late' } }); await flush();
  assert.equal(confirmed.length, 0); assert.equal(cancelled.length, 1); assert.equal(timers.size, 0);
});

test('Feishu renders the locally generated QR and submits only the authorized session', async ctx => {
  const previous = globalThis.window;
  globalThis.window = { setInterval: () => 1, clearInterval() {} };
  const confirmed = [];
  const h = componentHarness('components/QrAuthPanel.tsx', 'QrAuthPanel', {
    '../context/LocaleContext': { useLocale: () => ({ t }) },
    '../lib/api': {
      startChannelQr: async channel => {
        assert.equal(channel, 'feishu');
        return { session_id: 's', qr_url: 'https://example.test/auth', qr_image: 'data:image/png;base64,AA==' };
      },
      pollChannelQr: async () => ({ session_id: 's', status: 'confirmed', result: { session_id: 's' } }),
      cancelChannelQr: async () => {},
    },
  });
  ctx.after(() => { h.dispose(); globalThis.window = previous; });
  h.render({ channel: 'feishu', onConfirmed: value => confirmed.push(value) });
  await flush();
  assert.equal(nodes(h.render()).find(node => node.type === 'img').props.src, 'data:image/png;base64,AA==');
  await flush();
  assert.deepEqual(confirmed, [{ session_id: 's' }]);
});
