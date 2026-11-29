import { ChevronRight, FileIcon, RefreshCw, Wrench } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Markdown } from "../components/Markdown";
import {
  Button,
  EmptyState,
  IconButton,
  ImageLightbox,
  PageShell,
  PageToolbar,
  SearchField,
  SegmentedControl,
} from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { getMessages, searchMessages } from "../lib/api";
import { classNames, formatBytes, formatTimestamp } from "../lib/format";
import { isScheduledWork, scheduledTaskDisplayContent } from "../lib/scheduledMessage";
import type { AttachmentAsset, MessageItem, MessageSearchResult } from "../types";

const PAGE_SIZE = 50;
type RoleFilter = "all" | "chat" | "tools";

function roleClass(role: string): string {
  const normalized = role.toLowerCase();
  if (normalized.includes("user")) return "role-user";
  if (normalized.includes("assistant")) return "role-assistant";
  if (normalized.includes("system")) return "role-system";
  if (normalized.includes("tool")) return "role-tool";
  if (normalized.includes("scheduled")) return "role-scheduled";
  return "role-observation";
}

function messageRoleClass(message: MessageItem): string {
  if (isScheduledWork(message.metadata)) return "role-scheduled";
  if (message.metadata?.event_type === "tool_call") return "role-tool";
  return roleClass(message.role);
}

function extractToolDisclosure(message: MessageItem): {
  toolName: string;
  payload: unknown;
  collapseContent: boolean;
} | null {
  const direct =
    message.tool_call ??
    (message.metadata?.tool_call as Record<string, unknown> | undefined) ??
    (message.metadata?.tool_calls as unknown);
  if (direct) {
    const firstItem = Array.isArray(direct) ? direct[0] : direct;
    const fnObj = (firstItem as { function?: { name?: unknown } } | undefined)?.function;
    const nameCandidate =
      (firstItem as { name?: unknown } | undefined)?.name ??
      fnObj?.name ??
      message.metadata?.tool_name;
    return {
      toolName: typeof nameCandidate === "string" ? nameCandidate : "",
      payload: direct,
      collapseContent: false,
    };
  }
  const r = message.role.toLowerCase();
  if (r === "tool" || message.metadata?.event_type === "tool_call" || typeof message.metadata?.tool_name === "string") {
    return {
      toolName: typeof message.metadata?.tool_name === "string" ? message.metadata.tool_name : "",
      payload: message.content || message.metadata,
      collapseContent: true,
    };
  }
  return null;
}

function isConversationalMessage(message: MessageItem): boolean {
  if (isScheduledWork(message.metadata)) return true;
  const r = message.role.toLowerCase();
  return r === "user" || r === "assistant";
}

function messageDisplayContent(message: MessageItem): string {
  if (isScheduledWork(message.metadata)) {
    return scheduledTaskDisplayContent(message.content, message.metadata);
  }
  return message.content;
}

function messageSenderName(message: MessageItem): string {
  if (typeof message.sender_name === "string" && message.sender_name.trim()) {
    return message.sender_name.trim();
  }
  const metaName = message.metadata?.sender_name;
  return typeof metaName === "string" ? metaName.trim() : "";
}

function isDistinctDisplayName(name: string, identity?: string): boolean {
  const trimmed = name.trim();
  if (!trimmed) return false;
  if (identity && trimmed === identity.trim()) return false;
  return !/^(ou_|on_|cli_|oc_)/.test(trimmed);
}

function messageMetaChips(message: MessageItem): {
  channel?: string;
  name?: string;
  identity?: string;
  group?: string;
} {
  const identity = message.sender_id || undefined;
  const displayName = messageSenderName(message);
  const named = isDistinctDisplayName(displayName, identity) ? displayName : undefined;

  if (isScheduledWork(message.metadata)) {
    return {
      channel: message.channel,
      name: named ? `→ ${named}` : identity ? `→ ${identity}` : undefined,
      group: message.room_name && message.room_name !== message.sender_id ? message.room_name : undefined,
    };
  }

  if (message.role === "user") {
    return {
      channel: message.channel,
      name: named,
      identity: named ? undefined : identity,
      group: message.room_name && message.room_name !== message.sender_id ? message.room_name : undefined,
    };
  }

  if (message.role === "assistant") {
    if (message.recipient_id) {
      const isGroup = Boolean(message.room_name);
      const label = isGroup ? `→ ${message.room_name}` : `→ ${message.recipient_id}`;
      return {
        channel: message.channel,
        name: label,
      };
    }
    return {
      channel: message.channel,
      name: message.room_name ? `→ ${message.room_name}` : undefined,
    };
  }

  return { channel: message.channel };
}

function isSearchResult(message: MessageItem | MessageSearchResult): message is MessageSearchResult {
  return Array.isArray((message as MessageSearchResult).matched_in);
}

function workspaceBlobUrlFromPath(path: string): string {
  return `/api/workspace/blob?path=${encodeURIComponent(path)}`;
}

function attachmentUrl(attachment: AttachmentAsset): string {
  return attachment.blob_url || (attachment.path ? workspaceBlobUrlFromPath(attachment.path) : "");
}

function attachmentLabel(attachment: AttachmentAsset): string {
  return (
    attachment.caption ||
    attachment.original_name ||
    attachment.file_name ||
    attachment.path?.split("/").pop() ||
    "Attachment"
  );
}

function messageImageUrls(message: MessageItem | MessageSearchResult): string[] {
  const attachmentImages = (message.attachments || [])
    .filter((attachment) => attachment.kind === "image" || Boolean(attachment.mime_type?.startsWith("image/")))
    .map((attachment) => attachmentUrl(attachment));
  return [
    ...(message.images || []).map((image) => image.blob_url || image.external_url || "").filter(Boolean),
    ...attachmentImages,
  ].filter((url, index, urls) => url && urls.indexOf(url) === index);
}

function messageFileAttachments(message: MessageItem | MessageSearchResult): AttachmentAsset[] {
  return (message.attachments || []).filter(
    (attachment) => !(attachment.kind === "image" || attachment.mime_type?.startsWith("image/")),
  );
}

function FileArchivePreview({ attachment }: { attachment: AttachmentAsset }) {
  const url = attachmentUrl(attachment);
  const label = attachmentLabel(attachment);
  const size = formatBytes(attachment.size_bytes);
  return (
    <a className="file-preview-bubble archive-file-preview" href={url} target="_blank" rel="noreferrer" download={label}>
      <span className="file-preview-icon" aria-hidden="true">
        <FileIcon size={28} />
      </span>
      <span className="file-preview-meta">
        <span className="file-preview-name">{label}</span>
        {size ? <span className="file-preview-size">{size}</span> : null}
      </span>
    </a>
  );
}

export function MessagePage() {
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const [messages, setMessages] = useState<MessageItem[]>([]);
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<MessageSearchResult[]>([]);
  const [searchActive, setSearchActive] = useState(false);
  const [roleFilter, setRoleFilter] = useState<RoleFilter>("all");
  const [lightboxSrc, setLightboxSrc] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = async (append = false) => {
    setLoading(true);
    setError("");
    try {
      const nextOffset = append ? offset : 0;
      const data = await getMessages(PAGE_SIZE, nextOffset);
      setMessages((current) => (append ? [...current, ...data.messages] : data.messages));
      setOffset(nextOffset + data.count);
      setHasMore(data.has_more);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load(false);
  }, []);

  const runSearch = async () => {
    const text = query.trim();
    if (!text) return;
    setLoading(true);
    setError("");
    setSearchActive(true);
    try {
      const data = await searchMessages(text);
      setResults(data.results || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  const clearSearch = () => {
    setQuery("");
    setResults([]);
    setSearchActive(false);
  };

  const activeMessages: Array<MessageItem | MessageSearchResult> = useMemo(() => {
    const base = searchActive ? results : messages;
    if (roleFilter === "all") return base;
    if (roleFilter === "chat") return base.filter((m) => isConversationalMessage(m));
    return base.filter((m) => !isConversationalMessage(m));
  }, [messages, results, roleFilter, searchActive]);

  const roleLabel = (message: MessageItem) => {
    if (isScheduledWork(message.metadata)) return t("定时提醒", "Reminder");
    if (message.metadata?.event_type === "tool_call") return t("工具调用", "Tool");
    const r = message.role.toLowerCase();
    if (r === "user") return t("我", "You");
    if (r === "assistant") return t("智能体", "Agent");
    if (r === "tool") return t("工具调用", "Tool");
    if (r === "environment") return t("环境感知", "Context");
    if (r === "system") return t("系统", "System");
    return message.role;
  };

  return (
    <PageShell>
      <PageToolbar
        title={t("历史足迹", "History")}
        subtitle={t("网页、微信、语音与提醒的完整记录。", "Persistent history across Web, Weixin, Voice, and Reminders.")}
        backLabel={t("返回对话", "Chat")}
        onBack={() => navigate("/")}
        actions={
          <>
            <SegmentedControl<RoleFilter>
              ariaLabel={t("筛选消息类型", "Filter message type")}
              value={roleFilter}
              onChange={setRoleFilter}
              options={[
                { value: "all", label: t("全部", "All") },
                { value: "chat", label: t("仅对话", "Chat") },
                { value: "tools", label: t("工具与系统", "Tools") },
              ]}
            />
            <SearchField
              placeholder={t("搜索历史消息…", "Search history…")}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onSubmit={() => void runSearch()}
              onClear={clearSearch}
            />
            <IconButton
              type="button"
              onClick={() => {
                if (searchActive && query.trim()) {
                  void runSearch();
                  return;
                }
                void load(false);
              }}
              title={t("刷新", "Refresh")}
            >
              <RefreshCw size={15} />
            </IconButton>
          </>
        }
      />
      {error ? <div className="error-strip">{error}</div> : null}

      <div className="message-stream-viewport">
        <div className="message-stream">
          {activeMessages.length ? (
            activeMessages.map((message, index) => {
              const imageUrls = messageImageUrls(message);
              const files = messageFileAttachments(message);
              const displayContent = messageDisplayContent(message);
              const chips = messageMetaChips(message);
              const roleChipClass = messageRoleClass(message);
              const toolDisclosure = extractToolDisclosure(message);
              const showBodyMarkdown = Boolean(displayContent) && !toolDisclosure?.collapseContent;

              return (
                <article key={`${message.timestamp}-${index}`} className={classNames("message-row", roleChipClass)}>
                  <div className="message-row-meta">
                    <span className={classNames("meta-chip", roleChipClass)}>{roleLabel(message)}</span>
                    {chips.channel ? <span className="meta-chip">{chips.channel}</span> : null}
                    {chips.name ? <span className="meta-chip">{chips.name}</span> : null}
                    {chips.identity ? <span className="meta-chip">{chips.identity}</span> : null}
                    {chips.group ? <span className="meta-chip">{chips.group}</span> : null}
                    <span className="meta-chip">{formatTimestamp(message.timestamp)}</span>
                    {isSearchResult(message)
                      ? message.matched_in.map((match) => (
                          <span key={`${message.timestamp}-${match}`} className="meta-chip">
                            {match}
                          </span>
                        ))
                      : null}
                  </div>

                  {showBodyMarkdown ? <Markdown content={displayContent} renderImages={false} /> : null}

                  {imageUrls.length ? (
                    <div className="message-archive-media">
                      {imageUrls.map((url, imageIndex) => (
                        <button
                          key={`${message.timestamp}-${imageIndex}-${url}`}
                          type="button"
                          onClick={() => setLightboxSrc(url)}
                          className="message-image-link archive-image-link cursor-zoom-in"
                        >
                          <img src={url} alt="" className="message-image-preview" />
                        </button>
                      ))}
                    </div>
                  ) : null}

                  {files.length ? (
                    <div className="message-archive-media">
                      {files.map((attachment, attachmentIndex) => (
                        <FileArchivePreview
                          key={`${message.timestamp}-${attachmentIndex}-${attachmentUrl(attachment)}`}
                          attachment={attachment}
                        />
                      ))}
                    </div>
                  ) : null}

                  {toolDisclosure ? (
                    <details className="tool-call-disclosure">
                      <summary>
                        <Wrench size={13} />
                        <span>
                          {toolDisclosure.toolName
                            ? t(`查看工具调用详情 · ${toolDisclosure.toolName}`, `Tool call details · ${toolDisclosure.toolName}`)
                            : t("查看工具调用详情", "Tool call details")}
                        </span>
                        <ChevronRight size={13} className="ml-auto" />
                      </summary>
                      <pre>
                        {typeof toolDisclosure.payload === "string"
                          ? toolDisclosure.payload
                          : JSON.stringify(toolDisclosure.payload, null, 2)}
                      </pre>
                    </details>
                  ) : null}
                </article>
              );
            })
          ) : (
            <EmptyState
              title={
                loading
                  ? t("正在读取历史记录…", "Loading...")
                  : searchActive
                    ? t("没有找到匹配的历史消息", "No matching messages")
                    : t("还没有历史对话记录", "No messages yet")
              }
            >
              {!loading && !searchActive && roleFilter !== "all" ? (
                <div className="mt-2 flex justify-center">
                  <Button type="button" variant="secondary" onClick={() => setRoleFilter("all")}>
                    {t("查看全部记录", "Show all records")}
                  </Button>
                </div>
              ) : null}
            </EmptyState>
          )}

          {!searchActive && hasMore ? (
            <Button type="button" variant="secondary" className="mx-auto my-2" onClick={() => void load(true)} disabled={loading}>
              {t("加载更多历史记录", "Load more")}
            </Button>
          ) : null}
        </div>
      </div>

      <ImageLightbox src={lightboxSrc} onClose={() => setLightboxSrc(null)} />
    </PageShell>
  );
}
