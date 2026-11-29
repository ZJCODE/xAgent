import { Clock3, FileIcon, Radio, RefreshCw } from "lucide-react";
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
import { useAgentSession } from "../context/AgentSessionContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { getMessages, searchMessages } from "../lib/api";
import { classNames, formatBytes, formatTimestamp } from "../lib/format";
import {
  buildPersonDirectory,
  describeMessagePresentation,
  formatShortMessageTime,
  matchesMessageCategory,
  type MessageCategoryFilter,
} from "../lib/messagePresentation";
import type { AttachmentAsset, MessageItem, MessageSearchResult } from "../types";

const PAGE_SIZE = 50;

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
        <FileIcon size={26} />
      </span>
      <span className="file-preview-meta">
        <span className="file-preview-name">{label}</span>
        {size ? <span className="file-preview-size">{size}</span> : null}
      </span>
    </a>
  );
}

export function MessagePage() {
  const { agents, selectedAgent } = useAgentSession();
  const { locale, t } = useLocale();
  const { navigate } = useNavigation();

  const currentAgent = agents.find((agent) => agent.name === selectedAgent);
  const agentLabel = agentDisplayName(currentAgent) || "Agent";

  const [messages, setMessages] = useState<MessageItem[]>([]);
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<MessageSearchResult[]>([]);
  const [searchActive, setSearchActive] = useState(false);
  const [categoryFilter, setCategoryFilter] = useState<MessageCategoryFilter>("all");
  const [expandedTriggers, setExpandedTriggers] = useState<Record<string, boolean>>({});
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
  }, [selectedAgent]);

  const runSearch = async () => {
    const text = query.trim();
    if (!text) {
      clearSearch();
      return;
    }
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

  const personDirectory = useMemo(
    () => buildPersonDirectory([...messages, ...results]),
    [messages, results],
  );

  const activeItems = useMemo(() => {
    const base: Array<MessageItem | MessageSearchResult> = searchActive ? results : messages;
    return base
      .map((message) => ({
        message,
        presentation: describeMessagePresentation(message, {
          agentLabel,
          directory: personDirectory,
          locale,
        }),
      }))
      .filter(({ presentation }) => matchesMessageCategory(presentation, categoryFilter));
  }, [messages, results, searchActive, agentLabel, personDirectory, locale, categoryFilter]);

  const emptyStateTitle = loading
    ? t("正在读取记录…", "Loading…")
    : searchActive
      ? t("没有找到匹配的消息", "No matching messages")
      : categoryFilter === "environment"
        ? t("暂无环境感知记录", "No environment records yet")
        : categoryFilter === "chat"
          ? t("暂无对话记录", "No conversation records yet")
          : t("还没有历史记录", "No history yet");

  return (
    <PageShell>
      <PageToolbar
        title={t("历史足迹", "History")}
        backLabel={t("返回对话", "Chat")}
        onBack={() => navigate("/")}
        actions={
          <>
            <SegmentedControl<MessageCategoryFilter>
              ariaLabel={t("筛选消息分类", "Filter message category")}
              value={categoryFilter}
              onChange={setCategoryFilter}
              options={[
                { value: "all", label: t("全部", "All") },
                { value: "chat", label: t("对话", "Chats") },
                { value: "environment", label: t("环境", "Environment") },
              ]}
            />
            <div className="toolbar-search-group">
              <SearchField
                placeholder={t("搜索消息…", "Search…")}
                value={query}
                onChange={(event) => {
                  const next = event.target.value;
                  setQuery(next);
                  if (!next.trim() && searchActive) {
                    setResults([]);
                    setSearchActive(false);
                  }
                }}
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
            </div>
          </>
        }
      />

      {error ? <div className="error-strip">{error}</div> : null}

      <div className="message-stream-viewport">
        <div className="message-stream">
          {activeItems.length ? (
            activeItems.map(({ message, presentation }, index) => {
              const rowKey = `${message.timestamp || 0}-${index}`;
              const shortTime = formatShortMessageTime(message.timestamp);
              const fullTime = formatTimestamp(message.timestamp);

              // Lightweight inline row for internal scheduled wake prompts
              if (presentation.visualKind === "scheduled_trigger") {
                const isExpanded = Boolean(expandedTriggers[rowKey]);
                const summaryLine = presentation.displayContent.replace(/\s+/g, " ").trim();
                const canExpand =
                  presentation.displayContent.includes("\n") || summaryLine.length > 56;

                return (
                  <div
                    key={rowKey}
                    className={classNames("message-trigger-row", isExpanded && "is-expanded")}
                  >
                    <button
                      type="button"
                      className="message-trigger-button"
                      onClick={() => {
                        if (!canExpand) return;
                        setExpandedTriggers((prev) => ({ ...prev, [rowKey]: !prev[rowKey] }));
                      }}
                      title={canExpand ? t("点击展开或收起完整内容", "Click to toggle full text") : undefined}
                    >
                      <Clock3 size={13} className="message-trigger-icon" aria-hidden="true" />
                      <span className="message-trigger-label">{presentation.actorLabel}</span>
                      {summaryLine ? (
                        <>
                          <span className="message-meta-dot" aria-hidden="true">·</span>
                          <span className="message-trigger-text">
                            {isExpanded ? presentation.displayContent : summaryLine}
                          </span>
                        </>
                      ) : null}
                    </button>
                    {shortTime ? (
                      <time className="message-time-label" title={fullTime}>
                        {shortTime}
                      </time>
                    ) : null}
                  </div>
                );
              }

              const imageUrls = messageImageUrls(message);
              const files = messageFileAttachments(message);
              const metaSegments = [
                presentation.deviceMeta,
                presentation.roomLabel,
                presentation.channelLabel,
              ].filter(Boolean) as string[];

              const originBadgeText =
                presentation.originBadge === "subconscious"
                  ? t("主动消息", "Proactive")
                  : presentation.originBadge === "scheduled_delivery"
                    ? t("定时提醒", "Reminder")
                    : null;

              return (
                <article
                  key={rowKey}
                  className={classNames("message-row", `is-${presentation.visualKind}`)}
                >
                  <header className="message-row-header">
                    <div className="message-actor-line">
                      {presentation.visualKind === "environment" ? (
                        <Radio size={13} className="message-env-icon" aria-hidden="true" />
                      ) : null}
                      <span className="message-actor-name" title={presentation.actorRawId}>
                        {presentation.actorLabel}
                      </span>

                      {presentation.targetLabel ? (
                        <>
                          <span className="message-flow-arrow" aria-hidden="true">
                            →
                          </span>
                          <span className="message-target-name" title={presentation.targetRawId}>
                            {presentation.targetLabel}
                          </span>
                        </>
                      ) : null}

                      {metaSegments.map((seg) => (
                        <span key={seg} className="message-context-meta">
                          <span className="message-meta-dot" aria-hidden="true">·</span>
                          {seg}
                        </span>
                      ))}

                      {originBadgeText ? (
                        <span
                          className={classNames(
                            "message-origin-tag",
                            presentation.originBadge === "subconscious" && "is-proactive",
                          )}
                        >
                          {originBadgeText}
                        </span>
                      ) : null}

                      {isSearchResult(message)
                        ? message.matched_in.map((match) => (
                            <span key={`${message.timestamp}-${match}`} className="message-origin-tag">
                              {match}
                            </span>
                          ))
                        : null}
                    </div>

                    {shortTime ? (
                      <time className="message-time-label" title={fullTime}>
                        {shortTime}
                      </time>
                    ) : null}
                  </header>

                  {presentation.displayContent ? (
                    <Markdown content={presentation.displayContent} renderImages={false} />
                  ) : null}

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
                </article>
              );
            })
          ) : (
            <EmptyState title={emptyStateTitle}>
              {!loading && !searchActive && categoryFilter !== "all" ? (
                <div className="mt-2 flex flex-wrap justify-center gap-2">
                  <Button type="button" variant="secondary" onClick={() => setCategoryFilter("all")}>
                    {t("查看全部记录", "Show all")}
                  </Button>
                  {hasMore ? (
                    <Button type="button" variant="ghost" onClick={() => void load(true)}>
                      {t("继续往前查找", "Load older records")}
                    </Button>
                  ) : null}
                </div>
              ) : null}
            </EmptyState>
          )}

          {!searchActive && hasMore && activeItems.length > 0 ? (
            <Button
              type="button"
              variant="secondary"
              className="mx-auto my-2"
              onClick={() => void load(true)}
              disabled={loading}
            >
              {t("加载更多历史记录", "Load more")}
            </Button>
          ) : null}
        </div>
      </div>

      <ImageLightbox src={lightboxSrc} onClose={() => setLightboxSrc(null)} />
    </PageShell>
  );
}
