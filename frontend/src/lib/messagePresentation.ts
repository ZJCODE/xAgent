import type { MessageItem } from "../types";

export type MessageCategoryFilter = "all" | "chat" | "environment";
export type MessageVisualKind = "person" | "assistant" | "scheduled_trigger" | "environment";
export type MessageOriginBadge = "subconscious" | "scheduled_delivery" | "private_reflection" | null;

export const SCHEDULED_PROMPT_PREFIX =
  "This scheduled task is now due. Execute it and return the message to deliver.\n\nTask: ";

const GENERIC_DISPLAY_NAMES = new Set(["weixin user", "wechat user", "unknown"]);
const IDENTITY_CHANNELS = new Set(["weixin", "wechat", "api", "voice", "feishu"]);

export interface PersonDirectory {
  byScopedKey: Map<string, string>;
  byUserId: Map<string, string>;
}

export interface MessagePresentation {
  category: "chat" | "environment";
  visualKind: MessageVisualKind;
  actorLabel: string;
  actorRawId?: string;
  targetLabel?: string;
  targetRawId?: string;
  roomLabel?: string;
  channelLabel?: string;
  deviceMeta?: string;
  originBadge: MessageOriginBadge;
  displayContent: string;
}

export function isScheduledTriggerMessage(message: Pick<MessageItem, "role" | "metadata">): boolean {
  if (String(message.role || "").toLowerCase() !== "user") return false;
  const meta = message.metadata;
  if (!meta || typeof meta !== "object") return false;
  if (String(meta.inbox_kind || "").trim() === "scheduled_turn") return true;
  return String(meta.source || "").trim() === "scheduled_task";
}

export function isScheduledDeliveryMessage(message: Pick<MessageItem, "role" | "metadata">): boolean {
  if (String(message.role || "").toLowerCase() !== "assistant") return false;
  const meta = message.metadata;
  if (!meta || typeof meta !== "object") return false;
  if (String(meta.inbox_kind || "").trim() === "scheduled_turn") return true;
  if (String(meta.source || "").trim() === "scheduled_task") return true;
  return Boolean(meta.scheduled_task || meta.scheduled_run_id);
}

export function isSubconsciousMessage(message: Pick<MessageItem, "role" | "metadata">): boolean {
  if (String(message.role || "").toLowerCase() !== "assistant") return false;
  const meta = message.metadata;
  if (!meta || typeof meta !== "object") return false;
  if (String(meta.source || "").trim() === "subconscious") return true;
  const sub = meta.subconscious;
  return Boolean(sub && typeof sub === "object");
}

export function cleanScheduledContent(
  content?: string | null,
  metadata?: Record<string, unknown> | null,
): string {
  const stored = String(metadata?.task_content || "").trim();
  if (stored) return stored;
  const text = String(content || "");
  if (text.startsWith(SCHEDULED_PROMPT_PREFIX)) {
    return text.slice(SCHEDULED_PROMPT_PREFIX.length).trim();
  }
  return text.trim();
}

export function cleanHumanDisplayName(value: unknown, userId = ""): string {
  const name = String(value || "").trim();
  if (!name) return "";
  const trimmedId = String(userId || "").trim();
  if (trimmedId && name === trimmedId) return "";
  if (GENERIC_DISPLAY_NAMES.has(name.toLowerCase())) return "";
  const colonIdx = name.indexOf(":");
  if (colonIdx > 0) {
    const prefix = name.slice(0, colonIdx).toLowerCase();
    const rest = name.slice(colonIdx + 1).trim();
    if (IDENTITY_CHANNELS.has(prefix) && rest) return "";
  }
  if (/^(ou_|on_|cli_|oc_|wxid_)/i.test(name) || /@im\.wechat$/i.test(name)) {
    return "";
  }
  return name;
}

export function formatReadableIdentifier(rawId: string, channel?: string, locale: "zh" | "en" = "zh"): string {
  const trimmed = String(rawId || "").trim();
  if (!trimmed) {
    const ch = String(channel || "").trim().toLowerCase();
    if (ch === "weixin" || ch === "wechat") return locale === "zh" ? "微信联系人" : "Weixin contact";
    if (ch === "feishu") return locale === "zh" ? "飞书联系人" : "Feishu contact";
    if (ch === "voice") return locale === "zh" ? "语音访客" : "Voice user";
    return locale === "zh" ? "访客" : "Visitor";
  }

  const withoutSuffix = trimmed.replace(/@(im\.wechat|chatroom)$/i, "");
  const isOpaque =
    /@(im\.wechat|chatroom)$/i.test(trimmed) ||
    /^(wxid_|ou_|on_|oc_|cli_|gh_)/i.test(withoutSuffix) ||
    (withoutSuffix.length > 20 && /^[a-zA-Z0-9_-]+$/.test(withoutSuffix));

  if (!isOpaque) {
    return trimmed;
  }

  const tail = withoutSuffix.slice(-4);
  const ch = String(channel || "").trim().toLowerCase();
  if (ch === "weixin" || ch === "wechat" || /@im\.wechat$/i.test(trimmed) || /^wxid_/i.test(withoutSuffix)) {
    return locale === "zh" ? `微信联系人 · ${tail}` : `Weixin · ${tail}`;
  }
  return `${withoutSuffix.slice(0, 4)}…${tail}`;
}

export function formatChannelLabel(channel?: string | null, locale: "zh" | "en" = "zh"): string {
  const normalized = String(channel || "").trim().toLowerCase();
  if (!normalized) return "";
  if (normalized === "weixin" || normalized === "wechat") return locale === "zh" ? "微信" : "Weixin";
  if (normalized === "api" || normalized === "web") return locale === "zh" ? "网页" : "Web";
  if (normalized === "voice") return locale === "zh" ? "语音" : "Voice";
  if (normalized === "cli" || normalized === "local") return locale === "zh" ? "本地" : "CLI";
  if (normalized === "feishu" || normalized === "lark") return locale === "zh" ? "飞书" : "Feishu";
  if (normalized === "telegram") return "Telegram";
  return String(channel || "").trim();
}

export function buildPersonDirectory(messages: ReadonlyArray<MessageItem>): PersonDirectory {
  const byScopedKey = new Map<string, string>();
  const byUserId = new Map<string, string>();

  const recordName = (channel: string, userId: string, rawName: unknown) => {
    const id = String(userId || "").trim();
    if (!id || id === "agent") return;
    const clean = cleanHumanDisplayName(rawName, id);
    if (!clean) return;
    const ch = String(channel || "").trim().toLowerCase();
    if (ch && !byScopedKey.has(`${ch}:${id}`)) {
      byScopedKey.set(`${ch}:${id}`, clean);
    }
    if (!byUserId.has(id)) {
      byUserId.set(id, clean);
    }
  };

  for (const msg of messages) {
    const channel = String(msg.channel || "").trim().toLowerCase();
    const meta = msg.metadata || {};

    if (String(msg.role || "").toLowerCase() === "user" && !isScheduledTriggerMessage(msg)) {
      recordName(channel, msg.sender_id || "", msg.sender_name ?? meta.sender_name);
    } else if (String(msg.role || "").toLowerCase() === "environment") {
      const envSpeakerId = String(meta.speaker_id || msg.sender_id || "").trim();
      recordName(channel, envSpeakerId, meta.speaker_name ?? msg.sender_name ?? meta.sender_name);
    }

    const sub = meta.subconscious;
    if (sub && typeof sub === "object") {
      const recipient = (sub as Record<string, unknown>).recipient;
      if (recipient && typeof recipient === "object") {
        const recObj = recipient as Record<string, unknown>;
        const target =
          recObj.target && typeof recObj.target === "object"
            ? (recObj.target as Record<string, unknown>)
            : {};
        const subChannel = String(recObj.channel || channel || "").trim().toLowerCase();
        const subUserId = String(recObj.user_id || target.user_id || msg.recipient_id || "").trim();
        recordName(subChannel, subUserId, target.sender_name ?? target.display_name);
      }
    }
  }

  return { byScopedKey, byUserId };
}

function resolvePersonName(
  userId: string,
  explicitName: unknown,
  channel: string | undefined,
  directory: PersonDirectory,
  locale: "zh" | "en",
): { label: string; rawId?: string } {
  const trimmedId = String(userId || "").trim();
  const ch = String(channel || "").trim().toLowerCase();

  const direct = cleanHumanDisplayName(explicitName, trimmedId);
  if (direct) {
    return { label: direct, rawId: trimmedId && trimmedId !== direct ? trimmedId : undefined };
  }

  if (trimmedId) {
    const scoped = ch ? directory.byScopedKey.get(`${ch}:${trimmedId}`) : undefined;
    const known = scoped || directory.byUserId.get(trimmedId);
    if (known) {
      return { label: known, rawId: trimmedId !== known ? trimmedId : undefined };
    }
  }

  const fallback = formatReadableIdentifier(trimmedId, channel, locale);
  return {
    label: fallback,
    rawId: trimmedId && trimmedId !== fallback ? trimmedId : undefined,
  };
}

export function describeMessagePresentation(
  message: MessageItem,
  options: {
    agentLabel: string;
    directory: PersonDirectory;
    locale: "zh" | "en";
  },
): MessagePresentation {
  const { agentLabel, directory, locale } = options;
  const role = String(message.role || "").trim().toLowerCase();
  const type = String(message.type || "").trim().toLowerCase();
  const meta = message.metadata || {};
  const channelLabel = formatChannelLabel(message.channel, locale) || undefined;
  const roomId = String(message.room_name || "").trim();
  const roomName = roomId && (String(meta.room_display_name || "").trim() || roomId);

  // 1. External environment / device observations
  if (role === "environment" || (type === "context_event" && role !== "assistant")) {
    const source = String(meta.source || "").trim().toLowerCase();
    const isDevice = source === "device";
    const deviceId = String(meta.device_id || "").trim();
    const eventType = String(meta.event_type || "").trim();
    const deviceParts = [
      deviceId,
      eventType && eventType !== "observation" ? eventType : "",
    ].filter(Boolean);

    return {
      category: "environment",
      visualKind: "environment",
      actorLabel: isDevice
        ? locale === "zh"
          ? "环境 · 设备"
          : "Environment · Device"
        : locale === "zh"
          ? "环境感知"
          : "Environment",
      roomLabel: roomName || undefined,
      channelLabel,
      deviceMeta: deviceParts.length ? deviceParts.join(" · ") : undefined,
      originBadge: null,
      displayContent: String(message.content || "").trim(),
    };
  }

  // 2. Scheduled turn trigger prompt (role="user", internal wake prompt)
  if (isScheduledTriggerMessage(message)) {
    return {
      category: "chat",
      visualKind: "scheduled_trigger",
      actorLabel: locale === "zh" ? "定时触发" : "Scheduled trigger",
      channelLabel,
      originBadge: null,
      displayContent: cleanScheduledContent(message.content, meta),
    };
  }

  // 3. Agent speech (regular reply, subconscious proactive outreach, scheduled delivery, or reflection)
  if (role === "assistant") {
    if (type === "context_event") {
      return {
        category: "chat",
        visualKind: "scheduled_trigger",
        actorLabel: locale === "zh" ? `${agentLabel} · 内部思考` : `${agentLabel} · Reflection`,
        channelLabel,
        originBadge: "private_reflection",
        displayContent: String(message.content || "").trim(),
      };
    }

    const originBadge: MessageOriginBadge = isSubconsciousMessage(message)
      ? "subconscious"
      : isScheduledDeliveryMessage(message)
        ? "scheduled_delivery"
        : null;

    let targetLabel: string | undefined;
    let targetRawId: string | undefined;

    if (roomName) {
      targetLabel = roomName;
      targetRawId = roomName !== roomId ? roomId : undefined;
    } else {
      const sub = meta.subconscious as Record<string, unknown> | undefined;
      const subRecipient =
        sub && typeof sub.recipient === "object" ? (sub.recipient as Record<string, unknown>) : undefined;
      const subTarget =
        subRecipient && typeof subRecipient.target === "object"
          ? (subRecipient.target as Record<string, unknown>)
          : undefined;
      const rawRecipientId = String(
        message.recipient_id || subRecipient?.user_id || subTarget?.user_id || "",
      ).trim();

      if (rawRecipientId && rawRecipientId !== "agent") {
        const resolved = resolvePersonName(
          rawRecipientId,
          subTarget?.sender_name ?? subTarget?.display_name,
          message.channel,
          directory,
          locale,
        );
        targetLabel = resolved.label;
        targetRawId = resolved.rawId;
      }
    }

    return {
      category: "chat",
      visualKind: "assistant",
      actorLabel: agentLabel,
      targetLabel,
      targetRawId,
      channelLabel,
      originBadge,
      displayContent: String(message.content || ""),
    };
  }

  // 4. Person speaking to the Agent (role="user")
  const resolvedSpeaker = resolvePersonName(
    message.sender_id || "",
    message.sender_name ?? meta.sender_name,
    message.channel,
    directory,
    locale,
  );

  return {
    category: "chat",
    visualKind: "person",
    actorLabel: resolvedSpeaker.label,
    actorRawId: resolvedSpeaker.rawId,
    roomLabel: roomName && roomId !== message.sender_id ? roomName : undefined,
    channelLabel,
    originBadge: null,
    displayContent: String(message.content || ""),
  };
}

export function matchesMessageCategory(
  presentation: Pick<MessagePresentation, "category">,
  filter: MessageCategoryFilter,
): boolean {
  if (filter === "all") return true;
  return presentation.category === filter;
}

export function formatShortMessageTime(timestamp?: number, nowMs = Date.now()): string {
  if (!timestamp) return "";
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date(nowMs);

  const pad = (n: number) => String(n).padStart(2, "0");
  const hhmm = `${pad(date.getHours())}:${pad(date.getMinutes())}`;

  if (
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  ) {
    return hhmm;
  }

  const mmdd = `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hhmm}`;
  if (date.getFullYear() === now.getFullYear()) {
    return mmdd;
  }

  return `${date.getFullYear()}-${mmdd}`;
}
