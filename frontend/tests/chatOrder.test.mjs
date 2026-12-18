import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";
import { componentHarness } from "./componentHarness.mjs";

const source = readFileSync(new URL("../src/lib/chatOrder.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const { insertUserBeforeRunningReply, placeQueuedFollowup, placeSteeredUser } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);

function message(id, role, content) {
  return { id, role, content };
}

test("a steered user message is inserted above the running reply", () => {
  const messages = [
    message("user-1", "user", "今天杭州有什么新闻"),
    message("assistant-1", "assistant", "正在查杭州新闻"),
  ];
  const steer = message("user-2", "user", "财经方向");
  assert.deepEqual(
    insertUserBeforeRunningReply(messages, steer).map((item) => item.content),
    ["今天杭州有什么新闻", "财经方向", "正在查杭州新闻"],
  );
});

test("a steer stays above every assistant bubble already in the running turn", () => {
  const messages = [
    message("user-1", "user", "今天杭州有什么新闻"),
    message("assistant-interim", "assistant", "先看综合新闻"),
    message("assistant-final", "assistant", "财经方面"),
  ];
  const placed = placeSteeredUser([...messages, message("user-2", "user", "财经方向")], "user-2");
  assert.deepEqual(
    placed.map((item) => item.id),
    ["user-1", "user-2", "assistant-interim", "assistant-final"],
  );
  assert.equal(placed[1].meta, undefined);
  assert.equal(
    placed.some((item) => item.meta === "Added to the running task" || item.meta === "Will be handled next"),
    false,
  );
});

test("a second steer lines up with the earlier user messages", () => {
  const messages = [
    message("user-1", "user", "今天杭州有什么新闻"),
    message("user-2", "user", "财经方向"),
    message("assistant-1", "assistant", "财经方面"),
  ];
  const placed = insertUserBeforeRunningReply(messages, message("user-3", "user", "只要上市公司"));
  assert.deepEqual(
    placed.map((item) => item.id),
    ["user-1", "user-2", "user-3", "assistant-1"],
  );
});

test("placing an already ordered steer does not move it again", () => {
  const messages = [
    message("user-1", "user", "今天杭州有什么新闻"),
    message("user-2", "user", "财经方向"),
    message("assistant-1", "assistant", "财经方面"),
  ];
  const placed = placeSteeredUser(messages, "user-2");
  assert.deepEqual(
    placed.map((item) => item.id),
    ["user-1", "user-2", "assistant-1"],
  );
  assert.equal(placed[1].meta, undefined);
});

test("a rejected steer falls back below the running reply with its own assistant bubble", () => {
  const messages = [
    message("user-1", "user", "今天杭州有什么新闻"),
    message("user-2", "user", "财经方向"),
    message("assistant-1", "assistant", "财经方面"),
  ];
  const queued = placeQueuedFollowup(messages, "user-2", message("assistant-2", "assistant", ""));
  assert.deepEqual(
    queued.map((item) => item.id),
    ["user-1", "assistant-1", "user-2", "assistant-2"],
  );
  assert.equal(queued[2].meta, undefined);
  assert.equal(
    queued.some((item) => item.meta === "Added to the running task" || item.meta === "Will be handled next"),
    false,
  );
});

test("older turns stay above the running reply when a new steer arrives", () => {
  const messages = [
    message("user-old", "user", "你好"),
    message("assistant-old", "assistant", "你好"),
    message("user-1", "user", "今天杭州有什么新闻"),
    message("assistant-1", "assistant", ""),
  ];
  const placed = insertUserBeforeRunningReply(messages, message("user-2", "user", "财经方向"));
  assert.deepEqual(
    placed.map((item) => item.id),
    ["user-old", "assistant-old", "user-1", "user-2", "assistant-1"],
  );
});

function chatSocketHarness(ctx) {
  const sockets = [];
  class Socket extends EventTarget {
    static OPEN = 1;
    readyState = Socket.OPEN;
    constructor(url) {
      super();
      if (new URL(url).pathname === "/ws/chat") sockets.push(this);
    }
    send(data) { this.payload = JSON.parse(data); }
    receive(frame) { this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(frame) })); }
    close() { this.readyState = 3; }
  }
  const globals = { WebSocket: Socket, window: { location: { origin: "http://localhost", search: "" } },
    localStorage: { setItem() {}, removeItem() {}, getItem() { return null; } } };
  for (const [key, value] of Object.entries(globals)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    ctx.after(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key]);
  }
  let nextId = 0;
  const h = componentHarness("context/ChatContext.tsx", "ChatProvider", {
    "../lib/format": { makeId: prefix => prefix + ++nextId },
    "../lib/api": { getAgentInfo: async () => ({}) },
    "../lib/chatOrder": { insertUserBeforeRunningReply, placeQueuedFollowup, placeSteeredUser },
  });
  ctx.after(() => h.dispose());
  const state = () => h.render().props.value;
  function send(text) {
    const result = state().sendMessage(text);
    const socket = sockets.at(-1);
    socket.dispatchEvent(new Event("open"));
    const event_id = socket.payload.event_id;
    return { socket, result, ids: { event_id, request_id: event_id, turn_id: "live" } };
  }
  return { state, send };
}

test("a historical duplicate and its done cannot end the active reply", async ctx => {
  const { state, send } = chatSocketHarness(ctx);
  const previous = send("earlier");
  previous.socket.receive({ type: "steered", ...previous.ids });
  previous.socket.receive({ type: "done", steered: true, ...previous.ids });
  await previous.result;
  const { socket, ids, result } = send("hello");
  socket.receive({ type: "accepted", ...ids });
  socket.receive({ type: "message_delta", delta: "one", ...ids });
  for (const other of [
    { turn_id: "old", event_id: previous.ids.event_id, request_id: "old-request" },
    { ...ids, event_id: "other" }, { ...ids, turn_id: "old" }, { ...ids, request_id: "other" },
  ]) {
    socket.receive({ type: "duplicate", state: "interrupted", needs_review: true, ...other });
    socket.receive({ type: "done", ...other });
    assert.equal(state().currentTurnId, "live");
    assert.equal(state().status, "sending");
    assert.equal(socket.readyState, WebSocket.OPEN);
    assert.deepEqual(state().panel.messages.filter(m => m.needsReview).map(m => m.content), ["earlier"]);
  }
  socket.receive({ type: "duplicate", state: "running", ...ids });
  socket.receive({ type: "message_delta", delta: " two", ...ids });
  socket.receive({ type: "done", ...ids });
  await result;
  assert.equal(state().status, "idle");
  assert.equal(state().panel.messages.at(-1).content, "one two");
});

test("an interrupted follow-up marks only the affected message for review", async ctx => {
  const { state, send } = chatSocketHarness(ctx);
  const parent = send("parent");
  parent.socket.receive({ type: "accepted", ...parent.ids });
  const retry = send("follow-up");
  const old = { ...retry.ids, turn_id: "old", request_id: "previous" };
  retry.socket.receive({ type: "duplicate", state: "interrupted", needs_review: true, ...old });
  retry.socket.receive({ type: "done", ...old });
  await retry.result;
  assert.equal(state().currentTurnId, "live");
  assert.equal(state().status, "sending");
  assert.deepEqual(state().panel.messages.filter(m => m.needsReview).map(m => m.content), ["follow-up"]);
  parent.socket.receive({ type: "message_done", content: "answer", ...parent.ids });
  parent.socket.receive({ type: "done", ...parent.ids });
  await parent.result;
  assert.deepEqual(state().panel.messages.map(m => m.content), ["parent", "follow-up", "answer"]);
});

test("standalone duplicate is visible for review and legacy unkeyed streams still finish", async ctx => {
  const { state, send } = chatSocketHarness(ctx);
  const retry = send("previous");
  retry.socket.receive({ type: "duplicate", needs_review: true, ...retry.ids });
  retry.socket.receive({ type: "done", ...retry.ids });
  await retry.result;
  assert.equal(state().status, "idle");
  assert.equal(state().panel.messages.length, 1);
  assert.equal(state().panel.messages[0].needsReview, true);
  const current = send("hello");
  current.socket.receive({ type: "message_done", content: "answer" });
  current.socket.receive({ type: "done" });
  await current.result;
  assert.equal(state().status, "idle");
  assert.equal(state().panel.messages.at(-1).content, "answer");
});
