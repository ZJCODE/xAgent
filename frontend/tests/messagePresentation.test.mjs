import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/lib/messagePresentation.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const {
  SCHEDULED_PROMPT_PREFIX,
  buildPersonDirectory,
  describeMessagePresentation,
  formatShortMessageTime,
  matchesMessageCategory,
} = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`);

test("resolves speaker and recipient names across multi-user Weixin & Web stream", () => {
  const messages = [
    {
      role: "user",
      type: "message",
      sender_id: "o9cq809abcdef123456@im.wechat",
      sender_name: "林知远",
      recipient_id: "agent",
      channel: "weixin",
      content: "周末一起去爬山吗？",
      timestamp: 1764426900,
    },
    {
      role: "assistant",
      type: "message",
      sender_id: "agent",
      recipient_id: "o9cq809abcdef123456@im.wechat",
      channel: "weixin",
      content: "好呀，周六天气不错！",
      timestamp: 1764426910,
    },
    {
      role: "user",
      type: "message",
      sender_id: "web_user",
      recipient_id: "agent",
      channel: "api",
      content: "帮我查下明天日程",
      timestamp: 1764426920,
    },
  ];

  const directory = buildPersonDirectory(messages);

  const userMsg = describeMessagePresentation(messages[0], {
    agentLabel: "Assistant",
    directory,
    locale: "zh",
  });
  assert.equal(userMsg.visualKind, "person");
  assert.equal(userMsg.actorLabel, "林知远");
  assert.equal(userMsg.channelLabel, "微信");

  const replyMsg = describeMessagePresentation(messages[1], {
    agentLabel: "Assistant",
    directory,
    locale: "zh",
  });
  assert.equal(replyMsg.visualKind, "assistant");
  assert.equal(replyMsg.actorLabel, "Assistant");
  assert.equal(replyMsg.targetLabel, "林知远");
  assert.equal(replyMsg.channelLabel, "微信");
  assert.equal(replyMsg.originBadge, null);

  const webMsg = describeMessagePresentation(messages[2], {
    agentLabel: "Assistant",
    directory,
    locale: "zh",
  });
  assert.equal(webMsg.actorLabel, "web_user");
  assert.equal(webMsg.channelLabel, "网页");
});

test("classifies scheduled triggers, scheduled deliveries, subconscious outreach, and environment events", () => {
  const trigger = {
    role: "user",
    type: "message",
    sender_id: "web_user",
    channel: "api",
    content: `${SCHEDULED_PROMPT_PREFIX}汇总今日重要新闻`,
    metadata: { inbox_kind: "scheduled_turn", source: "scheduled_task" },
  };
  const delivery = {
    role: "assistant",
    type: "message",
    sender_id: "agent",
    recipient_id: "web_user",
    channel: "api",
    content: "这是今日新闻摘要……",
    metadata: { scheduled_run_id: "run_1", scheduled_task: { id: "t1", name: "早报" } },
  };
  const subconscious = {
    role: "assistant",
    type: "message",
    sender_id: "agent",
    recipient_id: "wxid_9988776655443322",
    channel: "weixin",
    content: "上次说的书看完了吗？",
    metadata: {
      subconscious: {
        source: "subconscious",
        recipient: {
          channel: "weixin",
          user_id: "wxid_9988776655443322",
          target: { sender_name: "苏晴" },
        },
      },
    },
  };
  const deviceEvent = {
    role: "environment",
    type: "context_event",
    content: "书房温度 24.5°C",
    metadata: { source: "device", device_id: "desk-sensor", event_type: "telemetry" },
  };

  const directory = buildPersonDirectory([trigger, delivery, subconscious, deviceEvent]);

  const pTrigger = describeMessagePresentation(trigger, { agentLabel: "Nova", directory, locale: "zh" });
  assert.equal(pTrigger.visualKind, "scheduled_trigger");
  assert.equal(pTrigger.category, "chat");
  assert.equal(pTrigger.displayContent, "汇总今日重要新闻");

  const pDelivery = describeMessagePresentation(delivery, { agentLabel: "Nova", directory, locale: "zh" });
  assert.equal(pDelivery.visualKind, "assistant");
  assert.equal(pDelivery.originBadge, "scheduled_delivery");
  assert.equal(pDelivery.targetLabel, "web_user");

  const pSub = describeMessagePresentation(subconscious, { agentLabel: "Nova", directory, locale: "zh" });
  assert.equal(pSub.visualKind, "assistant");
  assert.equal(pSub.originBadge, "subconscious");
  assert.equal(pSub.targetLabel, "苏晴");

  const pEnv = describeMessagePresentation(deviceEvent, { agentLabel: "Nova", directory, locale: "zh" });
  assert.equal(pEnv.visualKind, "environment");
  assert.equal(pEnv.category, "environment");
  assert.equal(pEnv.actorLabel, "环境 · 设备");
  assert.equal(pEnv.deviceMeta, "desk-sensor · telemetry");
  assert.equal(matchesMessageCategory(pEnv, "environment"), true);
  assert.equal(matchesMessageCategory(pEnv, "chat"), false);
});

test("shortens opaque anonymous Weixin IDs and formats concise timestamps", () => {
  const unknownWx = {
    role: "user",
    type: "message",
    sender_id: "o9cq809998887776665559a2f@im.wechat",
    sender_name: "Weixin user",
    channel: "weixin",
    content: "你好",
  };
  const directory = buildPersonDirectory([unknownWx]);
  const p = describeMessagePresentation(unknownWx, { agentLabel: "Assistant", directory, locale: "zh" });
  assert.equal(p.actorLabel, "微信联系人 · 9a2f");
  assert.equal(p.actorRawId, "o9cq809998887776665559a2f@im.wechat");

  const fixedNow = new Date(2026, 10, 29, 23, 0, 0).getTime();
  const sameDaySec = Math.floor(new Date(2026, 10, 29, 22, 35, 12).getTime() / 1000);
  const sameYearSec = Math.floor(new Date(2026, 9, 5, 9, 8, 0).getTime() / 1000);
  assert.equal(formatShortMessageTime(sameDaySec, fixedNow), "22:35");
  assert.equal(formatShortMessageTime(sameYearSec, fixedNow), "10-05 09:08");
});

test("shows the room title on both sides of a group conversation and falls back to the routing ID", () => {
  const options = { agentLabel: "Test", directory: buildPersonDirectory([]), locale: "zh" };
  const message = { channel: "feishu", room_name: "oc_group/thread", metadata: { room_display_name: "示例群" } };
  const speaker = describeMessagePresentation({ ...message, role: "user", sender_id: "ou_member", sender_name: "小周" }, options);
  assert.equal(speaker.roomLabel, "示例群");
  assert.equal(speaker.actorLabel, "小周");
  assert.equal(speaker.actorRawId, "ou_member");
  const reply = describeMessagePresentation({ ...message, role: "assistant" }, options);
  assert.equal(reply.targetLabel, "示例群");
  assert.equal(reply.targetRawId, "oc_group/thread");
  assert.equal(describeMessagePresentation({ ...message, role: "assistant", metadata: {} }, options).targetLabel, "oc_group/thread");
});
