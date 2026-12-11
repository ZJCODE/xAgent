import { ArrowUpRight, Globe2, MessageCircle, Play, RefreshCw } from "lucide-react";
import { useRef, useState } from "react";
import { useAgentRuntime } from "../context/AgentRuntimeContext";
import { FeishuSetupDialog } from "../components/FeishuSetupDialog";
import { WeixinSetupDialog } from "../components/WeixinSetupDialog";
import { Button, IconButton, PageShell, PageToolbar } from "../components/ui";
import { useAgentSession } from "../context/AgentSessionContext";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useToast } from "../context/ToastContext";
import { connectChannel, disconnectChannel } from "../lib/api";
import type { ChannelId, ChannelStatus } from "../types";

type ConnectionAction = "connect" | "disconnect";
type RuntimeAction = "start" | "restart";

function isSetupChannel(channel: ChannelId): channel is "weixin" | "feishu" {
  return channel === "weixin" || channel === "feishu";
}

const CHANNEL_ICONS = { api: Globe2, weixin: MessageCircle, feishu: MessageCircle };

function ChannelRow({
  channel,
  onSetup,
  onConnection,
  pending,
  disabled,
}: {
  channel: ChannelStatus;
  onSetup: (channel: "weixin" | "feishu") => void;
  onConnection: (channel: ChannelId, action: ConnectionAction) => void;
  pending?: ConnectionAction;
  disabled: boolean;
}) {
  const { t, trBackend } = useLocale();
  const failed = channel.status === "error" || channel.status === "failed";
  const connected = channel.status === "running" || channel.status === "connected";
  const Icon = CHANNEL_ICONS[channel.id];

  const descriptions = {
    api: t("为网页、语音、智能硬件与第三方应用提供本地连接服务", "Powers Web UI, live voice, paired devices, and local apps"),
    feishu: t("私聊智能体，或把它加入群聊，让它根据对话自然接话", "Message your Agent directly or add it to a group to join the conversation"),
    weixin: t("绑定个人微信号，在微信中随时与同一个智能体聊天", "Chat with your Agent directly in WeChat"),
  };

  const stateLabel = () => {
    if (!channel.ready) {
      return channel.configured ? t("需检查配置", "Check configuration") : t("未绑定", "Not configured");
    }
    if (channel.status === "running" || channel.status === "connected") return t("已连接", "Connected");
    if (["starting", "connecting"].includes(channel.status)) return t("连接中…", "Connecting…");
    if (channel.status === "disconnecting") return t("断开中…", "Disconnecting…");
    if (channel.status === "disconnected") return t("可连接", "Available");
    if (channel.status === "reconnecting") return t("重连中…", "Reconnecting…");
    if (failed) return t("需要关注", "Needs attention");
    return t("已停止", "Stopped");
  };

  return (
    <div className={`connection-row connection-row-${channel.status}`}>
      <span className="connection-icon" aria-hidden="true">
        <Icon size={19} strokeWidth={1.65} />
      </span>
      <div className="connection-copy">
        <h3>{trBackend(channel.label)}</h3>
        <p>{(failed || !channel.ready) && channel.detail ? channel.detail : descriptions[channel.id]}</p>
        {channel.id === "feishu" && (
          <details className="group-permission-help">
            <summary>{t("飞书权限说明", "Feishu permissions")}</summary>
            <p>
              {t("扫码绑定会自动申请以下权限，缺少时才需到", "QR setup requests these permissions automatically. If any are missing, enable them in the ")}
              <a href="https://open.feishu.cn/app" target="_blank" rel="noreferrer" className="underline">
                {t("飞书开放平台", "Feishu Developer Console")}
              </a>
              {t("补开并发布应用新版本。", " and publish a new app version.")}
            </p>
            <p>{t("如需接收群内普通消息，请开通", "To receive ordinary group messages, enable")} <code>im:message.group_msg</code>{t("权限。", ".")}</p>
            <p>{t("如需显示群成员姓名，请开通", "To display group members' names, enable")} <code>im:chat.members:read</code>{t("权限。", ".")}</p>
            <p>{t("如需下载收到的图片和文件，请开通", "To download incoming images and files, enable")} <code>im:message:readonly</code>{t("权限。", ".")}</p>
            <p>{t("如需发送图片和文件，请开通", "To send images and files, enable")} <code>im:resource</code>{t("权限。", ".")}</p>
          </details>
        )}
      </div>
      <span className={`connection-state ${failed ? "is-failed" : connected ? "is-connected" : ""}`}>
        <span aria-hidden="true" />
        {stateLabel()}
      </span>
      <div className="connection-action">
        {channel.can_disconnect || pending === "disconnect" || channel.status === "disconnecting" ? (
          <Button
            type="button"
            variant="secondary"
            disabled={disabled || Boolean(pending) || channel.status === "disconnecting"}
            onClick={() => onConnection(channel.id, "disconnect")}
          >
            {pending === "disconnect" || channel.status === "disconnecting"
              ? t("断开中…", "Disconnecting…")
              : t("断开", "Disconnect")}
          </Button>
        ) : channel.ready ? (
          <Button
            type="button"
            variant="secondary"
            disabled={disabled || Boolean(pending) || !channel.can_connect}
            onClick={() => onConnection(channel.id, "connect")}
          >
            {pending === "connect" ? t("连接中…", "Connecting…") : t("连接", "Connect")}
          </Button>
        ) : null}
        {isSetupChannel(channel.id) ? (
          <Button type="button" variant={channel.ready ? "ghost" : "primary"} onClick={() => { if (isSetupChannel(channel.id)) onSetup(channel.id); }}>
            {channel.ready ? t("重新扫码配置", "Configure") : t("扫码绑定", "Scan QR to bind")}
            <ArrowUpRight size={14} />
          </Button>
        ) : null}
      </div>
    </div>
  );
}

export function ChannelPage() {
  const { selectedAgent, refresh: refreshAgents } = useAgentSession();
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const toast = useToast();
  const { data, runtime, error: runtimeError, pending, refresh: load, runAction: runtimeAction } = useAgentRuntime();
  const [error, setError] = useState("");
  const [connectionPending, setConnectionPending] = useState<Partial<Record<ChannelId, ConnectionAction>>>({});
  const currentAgent = useRef(selectedAgent);
  const sessionEpoch = useRef(0);
  if (currentAgent.current !== selectedAgent) {
    currentAgent.current = selectedAgent;
    sessionEpoch.current += 1;
  }
  const [setup, setSetup] = useState<{ channel: "weixin" | "feishu"; epoch: number } | null>(null);
  const setupChannelId = setup?.epoch === sessionEpoch.current ? setup.channel : null;
  const SetupDialog = setupChannelId === "feishu" ? FeishuSetupDialog : WeixinSetupDialog;
  const runAction = async (action: RuntimeAction) => {
    const result = await runtimeAction(action);
    if (!result) return;
    toast.success([action === "restart" ? t("智能体已重启。", "Agent restarted.") : t("智能体已唤醒。", "Agent started."),
      ...(result.restart_warnings || [])].join(" "));
  };

  const runConnection = async (channel: ChannelId, action: ConnectionAction) => {
    const agent = currentAgent.current;
    const epoch = sessionEpoch.current;
    setConnectionPending((previous) => ({ ...previous, [channel]: action }));
    setError("");
    try {
      if (action === "connect") await connectChannel(channel);
      else await disconnectChannel(channel);
      if (agent !== currentAgent.current || epoch !== sessionEpoch.current) return;
      await load();
    } catch (err) {
      if (agent === currentAgent.current && epoch === sessionEpoch.current) {
        setError(err instanceof Error ? err.message : String(err));
        await load();
      }
    } finally {
      if (agent === currentAgent.current && epoch === sessionEpoch.current) {
        setConnectionPending((previous) => {
          const next = { ...previous };
          delete next[channel];
          return next;
        });
      }
    }
  };

  const running = Boolean(runtime?.runtime_running);
  const state = runtime?.status || "stopped";
  const transitioning = state === "starting" || state === "stopping";
  const busy = Boolean(pending) || transitioning;
  const renderEpoch = sessionEpoch.current;

  return (
    <PageShell className="channels-page">
      <PageToolbar
        title={t("聊天渠道", "Chat channels")}
        subtitle={t("管理智能体的微信、飞书和网页连接。", "One Agent, connected everywhere.")}
        backLabel={t("返回设置", "Settings")}
        onBack={() => navigate("/agent")}
        actions={
          <IconButton type="button" onClick={() => void load()} title={t("刷新状态", "Refresh")}>
            <RefreshCw size={16} />
          </IconButton>
        }
      />
      <div className="channels-content">
        {error || runtimeError ? (
          <div className="error-strip mb-4" role="alert">
            {error || runtimeError}
          </div>
        ) : null}

        {runtime && (!runtime.runtime_ready || runtime.needs_restart) ? (
          <div className="channel-runtime-notice">
            <p>
              {transitioning
                ? t("智能体正在切换状态，稍后即可管理连接。", "Agent is changing state.")
                : runtime.needs_restart && running
                  ? t("通道配置已更新，重启智能体后即可生效。", "Settings saved. Restart the Agent to apply them.")
                  : running
                    ? t("智能体正在准备中，请稍候。", "Agent is preparing.")
                    : t("请先唤醒智能体，再连接微信或其他通道。", "Wake the Agent to connect your channels.")}
            </p>
            <div className="toolbar-actions">
              {!running ? (
                <Button type="button" variant="primary" disabled={busy} onClick={() => void runAction("start")}>
                  <Play size={13} />
                  {pending === "start" ? t("唤醒中…", "Starting…") : t("唤醒智能体", "Wake Agent")}
                </Button>
              ) : runtime.needs_restart ? (
                <Button type="button" variant="primary" disabled={busy} onClick={() => void runAction("restart")}>
                  <RefreshCw size={14} />
                  {pending === "restart" ? t("重启中…", "Restarting…") : t("立即重启生效", "Restart Agent")}
                </Button>
              ) : null}
            </div>
          </div>
        ) : null}

        {runtime?.error ? (
          <div className="error-strip mb-4" role="alert">
            {runtime.error}
          </div>
        ) : null}

        <div className="connection-list">
          {data?.channels.map((channel) => (
            <ChannelRow
              key={channel.id}
              channel={channel}
              onSetup={id => setSetup({ channel: id, epoch: renderEpoch })}
              onConnection={(id, action) => void runConnection(id, action)}
              pending={connectionPending[channel.id]}
              disabled={busy || !runtime?.runtime_ready}
            />
          ))}
        </div>
      </div>

      {setupChannelId ? (
        <SetupDialog key={selectedAgent}
          onClose={() => setSetup(null)}
          onComplete={() => {
            if (renderEpoch !== sessionEpoch.current) return;
            toast.success(t("绑定设置已保存，重启智能体后生效。", "Channel settings saved. Restart the Agent to apply."));
            void load();
            void refreshAgents();
          }}
        />
      ) : null}
    </PageShell>
  );
}
