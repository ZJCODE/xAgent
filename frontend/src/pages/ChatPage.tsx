import {
  ArrowUp,
  Eye,
  FileIcon,
  History,
  Mic,
  Paperclip,
  Play,
  RefreshCw,
  Sparkles,
  Square,
  UploadCloud,
  UserRound,
  X,
} from "lucide-react";
import {
  FormEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
  type ReactNode,
} from "react";
import { Markdown } from "../components/Markdown";
import { Button, EmptyState, IconButton, ImageLightbox, StatusBadge } from "../components/ui";
import { useAgentSession } from "../context/AgentSessionContext";
import { DEFAULT_WEB_USER_ID, useChat } from "../context/ChatContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useApiChannel } from "../lib/useApiChannel";
import { useApiHealth } from "../lib/useApiHealth";
import { classNames, formatBytes } from "../lib/format";
import type { AgentRuntimeStatus, AttachmentAsset, ChatPanelState } from "../types";

function attachmentUrl(attachment: AttachmentAsset): string {
  return attachment.blob_url || (attachment.path ? `/api/workspace/blob?path=${encodeURIComponent(attachment.path)}` : "");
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

function isImageAttachment(attachment: AttachmentAsset): boolean {
  return attachment.kind === "image" || Boolean(attachment.mime_type?.startsWith("image/"));
}

function imageUrlsFromAttachments(attachments?: AttachmentAsset[]): string[] {
  return (attachments || []).filter(isImageAttachment).map(attachmentUrl).filter(Boolean);
}

function imageUrlsForMessage(message: ChatPanelState["messages"][number]): string[] {
  const urls = [...(message.images || []), ...imageUrlsFromAttachments(message.attachments)];
  return urls.filter((url, index) => url && urls.indexOf(url) === index);
}

function fileAttachments(attachments?: AttachmentAsset[]): AttachmentAsset[] {
  return (attachments || []).filter((attachment) => !isImageAttachment(attachment));
}

function agentInitial(label: string): string {
  const trimmed = label.trim();
  if (!trimmed) return "A";
  return Array.from(trimmed)[0]?.toUpperCase() || "A";
}

function FilePreviewBubble({ attachment }: { attachment: AttachmentAsset }) {
  const url = attachmentUrl(attachment);
  const label = attachmentLabel(attachment);
  const size = formatBytes(attachment.size_bytes);
  return (
    <a className="file-preview-bubble" href={url} target="_blank" rel="noreferrer" download={label}>
      <span className="file-preview-icon" aria-hidden="true">
        <FileIcon size={22} />
      </span>
      <span className="file-preview-meta">
        <span className="file-preview-name">{label}</span>
        {size ? <span className="file-preview-size">{size}</span> : null}
      </span>
    </a>
  );
}

function ChatMessageView({
  message,
  agentLabel,
  showSpeakerHeader,
  showProgress,
  onOpenImage,
}: {
  message: ChatPanelState["messages"][number];
  agentLabel: string;
  showSpeakerHeader: boolean;
  showProgress: boolean;
  onOpenImage: (src: string) => void;
}) {
  const { t, trBackend } = useLocale();
  const isUser = message.role === "user";
  const isObservation = message.role === "observation";
  const images = imageUrlsForMessage(message);
  const files = fileAttachments(message.attachments);
  const hasTextBubble = Boolean(message.content || (message.pending && !showProgress));
  const persistedImageCount = !images.length ? message.imageCount || 0 : 0;
  const persistedAttachmentCount = !message.attachments?.length ? message.attachmentCount || 0 : 0;

  const formattedMeta = useMemo(() => {
    if (!message.meta) return "";
    if (message.meta === "Subconscious") return t("主动想起", "Thought of you");
    if (message.meta === "Scheduled") return t("定时提醒", "Reminder");
    return trBackend(message.meta);
  }, [message.meta, t, trBackend]);

  return (
    <div className={classNames("chat-message-group", isUser && "from-user")}>
      {!isUser && showSpeakerHeader ? (
        <div className="assistant-speaker-row">
          <span className="assistant-speaker-dot" aria-hidden="true">
            {agentInitial(agentLabel)}
          </span>
          <span>{ isObservation ? t("环境感知", "Observation") : agentLabel }</span>
          {formattedMeta ? (
            <span className="message-meta-pill">
              <Sparkles size={11} />
              {formattedMeta}
            </span>
          ) : null}
        </div>
      ) : formattedMeta ? (
        <span className="message-meta-pill">{formattedMeta}</span>
      ) : null}

      {hasTextBubble ? (
        <div
          className={classNames(
            "message-bubble",
            isUser ? "user-bubble" : isObservation ? "observation-bubble" : "assistant-bubble",
            message.error && "error-bubble",
          )}
        >
          {message.pending && !message.content ? (
            <div className="thinking-shimmer" role="status">
              <span className="thinking-dots" aria-hidden="true">
                <i />
                <i />
                <i />
              </span>
              <span>{t("正在思考…", "Thinking…")}</span>
            </div>
          ) : (
            <Markdown content={message.content} renderImages={false} />
          )}
          {message.pending && message.content ? <span className="typing-cursor" /> : null}
        </div>
      ) : null}

      {images.length > 0 ? (
        <div className="message-media-grid">
          {images.map((src, index) => (
            <button
              key={`${message.id}-${index}`}
              type="button"
              className="message-image-button"
              onClick={() => onOpenImage(src)}
              aria-label={t("放大预览图片", "Zoom image")}
            >
              <img src={src} alt="" className="message-image-preview" />
            </button>
          ))}
        </div>
      ) : null}

      {files.map((attachment, index) => (
        <FilePreviewBubble key={`${attachmentUrl(attachment)}-${index}`} attachment={attachment} />
      ))}

      {persistedImageCount ? (
        <div className="attachment-count-bubble">
          {t(`附带 ${persistedImageCount} 张图片`, `Attached ${persistedImageCount} ${persistedImageCount === 1 ? "image" : "images"}`)}
        </div>
      ) : null}
      {persistedAttachmentCount ? (
        <div className="attachment-count-bubble">
          {t(`附带 ${persistedAttachmentCount} 个文件`, `Attached ${persistedAttachmentCount} ${persistedAttachmentCount === 1 ? "file" : "files"}`)}
        </div>
      ) : null}
    </div>
  );
}

function PendingAttachmentPreview({ attachment, onRemove }: { attachment: AttachmentAsset; onRemove: () => void }) {
  const { t } = useLocale();
  const url = attachmentUrl(attachment);
  const isImage = isImageAttachment(attachment);
  return (
    <span className={isImage ? "image-chip" : "file-chip"}>
      {isImage ? (
        <img src={url} alt="" />
      ) : (
        <span className="pending-file-icon" aria-hidden="true">
          <FileIcon size={16} />
        </span>
      )}
      <span>{attachmentLabel(attachment)}</span>
      <button
        type="button"
        className="chip-remove-btn"
        onClick={onRemove}
        title={t("移除附件", "Remove attachment")}
        aria-label={t("移除附件", "Remove attachment")}
      >
        <X size={12} />
      </button>
    </span>
  );
}

function ChatChannelBlocked({
  agentLabel,
  runtime,
  starting,
  loading,
  error,
  onStart,
  onRetry,
  onOpenSettings,
  variant,
}: {
  agentLabel: string;
  runtime: AgentRuntimeStatus | null;
  starting: boolean;
  loading: boolean;
  error: string;
  onStart: () => void;
  onRetry: () => void;
  onOpenSettings: () => void;
  variant: "empty" | "banner";
}) {
  const { t } = useLocale();
  const preparing = starting || runtime?.status === "starting";
  const title = loading
    ? t("正在连接智能体…", "Checking status…")
    : error && !runtime
      ? t("暂时无法联系智能体", "Cannot reach Agent")
      : preparing
        ? t(`正在唤醒 ${agentLabel}…`, `Waking ${agentLabel}…`)
        : runtime?.runtime_running
          ? t(`${agentLabel} 正在准备就绪`, `${agentLabel} is getting ready`)
          : t(`${agentLabel} 正在休息`, `${agentLabel} is resting`);

  const description =
    error ||
    runtime?.error ||
    (preparing
      ? t("稍等片刻即可开始对话。", "Chat will be ready in just a moment.")
      : runtime?.runtime_running
        ? t("智能体已启动，正在准备对话连接。", "Your Agent is running, finishing setup.")
        : t("唤醒智能体即可随时开始对话、语音或安排提醒。", "Wake your Agent to begin a conversation."));

  return (
    <div
      className={variant === "banner" ? "chat-channel-banner" : "empty-state chat-channel-empty"}
      role="status"
      aria-busy={preparing || loading}
    >
      {variant === "empty" ? (
        <div className="chat-greeting-avatar" aria-hidden="true">
          {agentInitial(agentLabel)}
        </div>
      ) : null}
      <div className="chat-channel-copy">
        <h2 className="chat-channel-title">{title}</h2>
        <span className="chat-channel-description">{description}</span>
      </div>
      <div className="chat-channel-actions">
        {runtime && !runtime.runtime_running ? (
          <Button type="button" variant="primary" disabled={starting || loading} onClick={onStart}>
            <Play size={15} aria-hidden="true" />
            {starting ? t("正在唤醒…", "Waking…") : t("唤醒智能体", "Wake Agent")}
          </Button>
        ) : null}
        {!preparing ? (
          <Button type="button" variant="secondary" disabled={loading} onClick={onRetry}>
            <RefreshCw size={14} aria-hidden="true" />
            {t("刷新状态", "Refresh")}
          </Button>
        ) : null}
        {runtime?.runtime_running && !preparing ? (
          <Button type="button" variant="ghost" onClick={onOpenSettings}>
            {t("查看设置", "Open Settings")}
          </Button>
        ) : null}
      </div>
    </div>
  );
}

function ChatPanel({
  agentLabel,
  panel,
  chatEnabled,
  statusReady,
  channelBlock,
}: {
  agentLabel: string;
  panel: ChatPanelState;
  chatEnabled: boolean;
  statusReady: boolean;
  channelBlock?: ReactNode;
}) {
  const { updateSettings, addAttachments, removeAttachment, sendMessage, stopTurn, currentTurnId, sendObservation } =
    useChat();
  const { t } = useLocale();
  const { navigate, debugControlsEnabled } = useNavigation();
  const health = useApiHealth();
  const [messageText, setMessageText] = useState("");
  const [observeText, setObserveText] = useState("");
  const [observeOpen, setObserveOpen] = useState(false);
  const [userIdOpen, setUserIdOpen] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [lightboxSrc, setLightboxSrc] = useState<string | null>(null);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const dragDepthRef = useRef(0);

  const customUserId = panel.settings.userId !== DEFAULT_WEB_USER_ID;
  const showDebugTools = debugControlsEnabled || customUserId;

  useEffect(() => {
    const node = scrollRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [
    panel.messages.length,
    panel.messages[panel.messages.length - 1]?.content,
    panel.messages[panel.messages.length - 1]?.meta,
  ]);

  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 168)}px`;
  }, [messageText]);

  useEffect(() => {
    if (!chatEnabled) setUserIdOpen(false);
  }, [chatEnabled]);

  const submitMessage = (event?: FormEvent) => {
    event?.preventDefault();
    if (!chatEnabled) return;
    const text = messageText.trim();
    if (!text && !panel.pendingAttachments.length) return;
    setMessageText("");
    void sendMessage(text);
  };

  const submitObservation = (event?: FormEvent) => {
    event?.preventDefault();
    if (!chatEnabled) return;
    const text = observeText.trim();
    if (!text) return;
    setObserveText("");
    void sendObservation(text);
    setObserveOpen(false);
  };

  const handlePaste = useCallback(
    (event: ClipboardEvent<HTMLTextAreaElement>) => {
      if (!chatEnabled || !statusReady) return;
      const files = Array.from(event.clipboardData?.files || []);
      if (files.length > 0) {
        event.preventDefault();
        addAttachments(files);
      }
    },
    [addAttachments, chatEnabled, statusReady],
  );

  const onDragEnter = (event: DragEvent<HTMLElement>) => {
    if (!chatEnabled || !event.dataTransfer?.types?.includes("Files")) return;
    event.preventDefault();
    dragDepthRef.current += 1;
    setDragging(true);
  };

  const onDragLeave = (event: DragEvent<HTMLElement>) => {
    if (!chatEnabled) return;
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) setDragging(false);
  };

  const onDrop = (event: DragEvent<HTMLElement>) => {
    event.preventDefault();
    dragDepthRef.current = 0;
    setDragging(false);
    if (!chatEnabled || !statusReady) return;
    if (event.dataTransfer?.files?.length) {
      addAttachments(event.dataTransfer.files);
    }
  };

  const starterPrompts = [
    t("今晚八点提醒我整理今日笔记", "Remind me at 8pm to review today's notes"),
    t("你还记得我最近在忙什么吗？", "What do you remember I've been working on lately?"),
    t("帮我把想法梳理成一份清晰的清单", "Help me turn rough thoughts into a clear plan"),
  ];

  const canSend = statusReady && chatEnabled && (Boolean(messageText.trim()) || panel.pendingAttachments.length > 0);

  return (
    <section
      className="chat-panel"
      onDragEnter={onDragEnter}
      onDragOver={(event) => {
        if (dragging) event.preventDefault();
      }}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      {/* Calm, Minimal Header: Zero clutter when healthy, quick access to cross-channel History */}
      <div className="chat-topbar">
        <div className="chat-topbar-left">
          {customUserId ? (
            <StatusBadge tone="info" title={t("当前模拟其他用户 ID", "Simulated user ID")}>
              <UserRound size={13} />
              <span>{panel.settings.userId}</span>
            </StatusBadge>
          ) : health === "degraded" ? (
            <StatusBadge tone="info">{t("智能体状态需关注", "Needs attention")}</StatusBadge>
          ) : null}
        </div>
        <div className="chat-topbar-right">
          <Button
            type="button"
            variant="ghost"
            onClick={() => navigate("/message")}
            title={t("查看网页、微信与语音的完整对话足迹", "Browse full conversation history across channels")}
          >
            <History size={15} />
            <span>{t("历史足迹", "History")}</span>
          </Button>
        </div>
      </div>

      {/* Centered 780px Conversation Stream */}
      <div ref={scrollRef} className="chat-scroll-viewport">
        <div className={classNames("chat-stream-column", !panel.messages.length && "is-empty")}>
          {panel.messages.length ? (
            panel.messages.map((message, index) => {
              const prev = index > 0 ? panel.messages[index - 1] : null;
              const showSpeakerHeader = message.role !== "user" && prev?.role !== message.role;
              return (
                <ChatMessageView
                  key={message.id}
                  message={message}
                  agentLabel={agentLabel}
                  showSpeakerHeader={showSpeakerHeader}
                  showProgress={Boolean(panel.sending && panel.progress)}
                  onOpenImage={setLightboxSrc}
                />
              );
            })
          ) : !statusReady ? (
            <EmptyState
              icon={<RefreshCw size={22} className="spin-icon" />}
              title={t("正在准备对话…", "Preparing chat…")}
            />
          ) : chatEnabled ? (
            <div className="chat-greeting-state">
              <div className="chat-greeting-avatar" aria-hidden="true">
                {agentInitial(agentLabel)}
              </div>
              <h2>{t(`你好，我是 ${agentLabel}`, `Hi, I'm ${agentLabel}`)}</h2>
              <p>
                {t(
                  "随时和我聊聊想法、直接粘贴截图提问，或者让我帮你记下提醒。",
                  "Ask anything, paste a screenshot, or set a reminder.",
                )}
              </p>
              <div className="chat-starter-chips">
                {starterPrompts.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    className="chat-starter-chip"
                    onClick={() => {
                      setMessageText(prompt);
                      textareaRef.current?.focus();
                    }}
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            channelBlock
          )}
        </div>
      </div>

      {/* Floating Capsule Composer */}
      <div className="chat-composer-shell">
        <div className="chat-composer-column">
          {!chatEnabled && statusReady && panel.messages.length ? channelBlock : null}

          {userIdOpen && chatEnabled ? (
            <div className="observe-panel">
              <input
                id="chat-user-id"
                value={panel.settings.userId}
                onChange={(event) => updateSettings({ userId: event.target.value })}
                placeholder={t("默认 web_user — 仅用于调试其他用户视角", "web_user by default")}
                spellCheck={false}
                autoComplete="off"
                disabled={!statusReady || panel.sending}
              />
              <div className="observe-actions">
                <Button
                  type="button"
                  variant="secondary"
                  disabled={!statusReady || panel.sending || !customUserId}
                  onClick={() => updateSettings({ userId: DEFAULT_WEB_USER_ID })}
                >
                  {t("重置", "Reset")}
                </Button>
                <IconButton
                  type="button"
                  title={t("关闭", "Close")}
                  aria-label={t("关闭", "Close")}
                  onClick={() => setUserIdOpen(false)}
                >
                  <X size={15} />
                </IconButton>
              </div>
            </div>
          ) : null}

          {observeOpen ? (
            <form onSubmit={submitObservation} className="observe-panel">
              <textarea
                rows={1}
                placeholder={t("输入要静默注入的环境观察信息…", "Inject environmental observation...")}
                value={observeText}
                disabled={!statusReady || !chatEnabled || panel.sending}
                onChange={(event) => setObserveText(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey) submitObservation(event);
                }}
              />
              <div className="observe-actions">
                <Button
                  type="submit"
                  variant="secondary"
                  disabled={!statusReady || !chatEnabled || panel.sending || !observeText.trim()}
                >
                  {t("注入", "Observe")}
                </Button>
                <IconButton
                  type="button"
                  title={t("关闭", "Close")}
                  aria-label={t("关闭", "Close")}
                  onClick={() => {
                    setObserveText("");
                    setObserveOpen(false);
                  }}
                >
                  <X size={15} />
                </IconButton>
              </div>
            </form>
          ) : null}

          {panel.sending && panel.progress ? (
            <div className="chat-progress" role="status" aria-live="polite">
              <RefreshCw size={13} className="chat-progress-icon" aria-hidden="true" />
              <span>{panel.progress}</span>
            </div>
          ) : null}

          <form
            onSubmit={submitMessage}
            className={classNames("composer-capsule", (!statusReady || !chatEnabled) && "is-disabled")}
          >
            {panel.pendingAttachments.length ? (
              <div className="composer-attachments-row">
                {panel.pendingAttachments.map((attachment, index) => (
                  <PendingAttachmentPreview
                    key={`${attachmentUrl(attachment).slice(0, 24)}-${index}`}
                    attachment={attachment}
                    onRemove={() => removeAttachment(index)}
                  />
                ))}
              </div>
            ) : null}

            <textarea
              ref={textareaRef}
              rows={1}
              className="composer-textarea"
              placeholder={
                !statusReady
                  ? t("正在连接…", "Connecting…")
                  : !chatEnabled
                    ? t(`唤醒 ${agentLabel} 后即可发送消息…`, `Wake ${agentLabel} to send a message…`)
                    : t(`给 ${agentLabel} 发消息…（支持直接粘贴截图）`, `Message ${agentLabel}…`)
              }
              value={messageText}
              disabled={!statusReady || !chatEnabled}
              onPaste={handlePaste}
              onChange={(event) => setMessageText(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  submitMessage(event);
                }
              }}
            />

            <div className="composer-toolbar-row">
              <div className="composer-left-tools">
                <IconButton
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  title={t("添加图片或文件", "Attach photos or files")}
                  aria-label={t("添加图片或文件", "Attach photos or files")}
                  disabled={!statusReady || !chatEnabled}
                >
                  <Paperclip size={17} />
                </IconButton>
                <input
                  ref={fileInputRef}
                  type="file"
                  className="hidden"
                  multiple
                  onChange={(event) => {
                    if (event.target.files) addAttachments(event.target.files);
                    event.currentTarget.value = "";
                  }}
                />

                {showDebugTools ? (
                  <>
                    <IconButton
                      type="button"
                      className={classNames(userIdOpen && "text-blue-600")}
                      onClick={() => {
                        setObserveOpen(false);
                        setUserIdOpen((value) => !value);
                      }}
                      title={t("调试：切换 User ID", "Debug: User ID")}
                      aria-label="User ID"
                      disabled={!statusReady || !chatEnabled || panel.sending}
                    >
                      <UserRound size={16} />
                    </IconButton>
                    <IconButton
                      type="button"
                      className={classNames(observeOpen && "text-blue-600")}
                      onClick={() => {
                        setUserIdOpen(false);
                        setObserveOpen((value) => !value);
                      }}
                      title={t("调试：注入环境观察 (Observe)", "Debug: Inject observation")}
                      aria-label="Add observation"
                      disabled={!statusReady || !chatEnabled || panel.sending}
                    >
                      <Eye size={16} />
                    </IconButton>
                  </>
                ) : null}
              </div>

              <div className="composer-right-tools">
                {!panel.sending && !messageText.trim() && !panel.pendingAttachments.length ? (
                  <IconButton
                    type="button"
                    onClick={() => navigate("/voice")}
                    title={t("切换到实时语音通话", "Switch to live voice")}
                    aria-label={t("实时语音通话", "Live voice")}
                  >
                    <Mic size={17} />
                  </IconButton>
                ) : null}

                {panel.sending ? (
                  <button
                    type="button"
                    className="composer-circle-stop"
                    disabled={!currentTurnId}
                    onClick={() => void stopTurn()}
                  >
                    <Square size={12} />
                    <span>{t("停止", "Stop")}</span>
                  </button>
                ) : (
                  <button
                    type="submit"
                    className="composer-circle-send"
                    disabled={!canSend}
                    title={t("发送消息", "Send")}
                    aria-label={t("发送消息", "Send")}
                  >
                    <ArrowUp size={17} />
                  </button>
                )}
              </div>
            </div>
          </form>
        </div>
      </div>

      {dragging ? (
        <div className="chat-drop-overlay" aria-hidden="true">
          <div className="chat-drop-card">
            <UploadCloud size={32} />
            <span>{t("松开即可添加图片或文件", "Drop photos or files to attach")}</span>
          </div>
        </div>
      ) : null}

      <ImageLightbox src={lightboxSrc} onClose={() => setLightboxSrc(null)} />
    </section>
  );
}

export function ChatPage() {
  const { agents, selectedAgent, loading: agentsLoading } = useAgentSession();
  const { navigate } = useNavigation();
  const { panel } = useChat();
  const { runtime, loading: channelLoading, starting, error, start, refresh } = useApiChannel();

  const currentAgent = agents.find((a) => a.name === selectedAgent) || agents[0];
  const agentLabel = agentDisplayName(currentAgent) || "xAgent";
  const statusReady = !agentsLoading && !channelLoading;
  const chatEnabled = Boolean(runtime?.runtime_ready);

  const channelBlock =
    statusReady && !chatEnabled ? (
      <ChatChannelBlocked
        agentLabel={agentLabel}
        runtime={runtime}
        starting={starting}
        loading={channelLoading}
        error={error}
        onStart={() => void start()}
        onRetry={() => void refresh()}
        onOpenSettings={() => navigate("/agent")}
        variant="empty"
      />
    ) : null;

  const channelBanner =
    statusReady && !chatEnabled ? (
      <ChatChannelBlocked
        agentLabel={agentLabel}
        runtime={runtime}
        starting={starting}
        loading={channelLoading}
        error={error}
        onStart={() => void start()}
        onRetry={() => void refresh()}
        onOpenSettings={() => navigate("/agent")}
        variant="banner"
      />
    ) : null;

  return (
    <div className="h-full min-h-0 single-chat-grid">
      <ChatPanel
        agentLabel={agentLabel}
        panel={panel}
        chatEnabled={chatEnabled}
        statusReady={statusReady}
        channelBlock={panel.messages.length ? channelBanner : channelBlock}
      />
    </div>
  );
}
