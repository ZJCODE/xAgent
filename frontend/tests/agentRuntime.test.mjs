import assert from 'node:assert/strict';
import test from 'node:test';
import { componentHarness, deferred, flush } from './componentHarness.mjs';

function harness(t, overrides = {}) {
  const timers = new Map(); let nextTimer = 0;
  const previousWindow = globalThis.window;
  globalThis.window = { setInterval: fn => { timers.set(++nextTimer, fn); return nextTimer; }, clearInterval: id => timers.delete(id) };
  const calls = [], refreshes = [];
  const api = { getChannels: signal => { const d = deferred(); calls.push({ ...d, signal }); return d.promise; },
    startRuntime: async () => ({ status: 'running', runtime_ready: true }),
    stopRuntime: async () => ({ status: 'stopped' }), restartRuntime: async () => ({ status: 'running' }), ...overrides };
  const h = componentHarness('context/AgentRuntimeContext.tsx', 'AgentRuntimeProvider', {
    './AgentSessionContext': { useAgentSession: () => ({ selectedAgent: 'a', refresh: async () => { refreshes.push(true); await overrides.refreshAgents?.(); } }) },
    '../lib/api': api,
  });
  h.render();
  t.after(() => { h.dispose(); globalThis.window = previousWindow; });
  return { h, calls, refreshes, timers, value() { return h.render().props.value; } };
}
const snapshot = status => ({ channels: [], runtime: { status, runtime_ready: status === 'running' } });

test('shared polling deduplicates refreshes, retains snapshots on failure and recovers', async t => {
  const x = harness(t);
  assert.equal(x.timers.size, 1);
  void x.value().refresh(); for (const fn of x.timers.values()) fn();
  assert.equal(x.calls.length, 1);
  x.calls[0].resolve(snapshot('running')); await flush();
  assert.equal(x.value().runtime.status, 'running');
  const failing = x.value().refresh(); x.calls[1].reject(new Error('offline')); await failing;
  assert.equal(x.value().runtime.status, 'running'); assert.equal(x.value().error, 'offline');
  const retry = x.value().refresh(); x.calls[2].resolve(snapshot('stopped')); await retry;
  assert.equal(x.value().runtime.status, 'stopped'); assert.equal(x.value().error, '');
});
test('actions invalidate old polls and do not overlap', async t => {
  const start = deferred(); const x = harness(t, { startRuntime: () => start.promise });
  const action = x.value().runAction('start');
  assert.equal(x.calls[0].signal.aborted, true);
  assert.equal(await x.value().runAction('stop'), undefined);
  for (const fn of x.timers.values()) fn(); assert.equal(x.calls.length, 1);
  start.resolve(snapshot('running').runtime); await flush();
  x.calls[0].resolve(snapshot('stopped')); await flush();
  assert.equal(x.value().runtime?.status, undefined);
  x.calls[1].resolve(snapshot('running')); await action;
  assert.equal(x.value().runtime.status, 'running'); assert.equal(x.value().pending, null);
  assert.equal(x.refreshes.length, 1);
});
test('unmounted Agent ignores late actions and responses', async t => {
  const start = deferred(); const x = harness(t, { startRuntime: () => start.promise });
  const action = x.value().runAction('start'); x.h.dispose();
  start.resolve(snapshot('running').runtime); x.calls[0].resolve(snapshot('stopped')); await action; await flush();
  assert.equal(x.refreshes.length, 0); assert.equal(x.calls.length, 1); assert.equal(x.timers.size, 0);
});
test('failed start exposes an error without inventing a stopped snapshot', async t => {
  const x = harness(t, { startRuntime: async () => { throw new Error('start failed'); } });
  await x.value().runAction('start');
  assert.equal(x.value().runtime, null); assert.equal(x.value().error, 'start failed'); assert.equal(x.value().pending, null);
});

test('switching during the final Agent refresh cannot report success to the old page', async t => {
  const refreshing = deferred(); const x = harness(t, { refreshAgents: () => refreshing.promise });
  const action = x.value().runAction('start'); await flush();
  x.calls[1].resolve(snapshot('running')); await flush();
  x.h.dispose(); refreshing.resolve();
  assert.equal(await action, undefined);
});
