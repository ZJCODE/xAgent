import { ContextInspector } from "./ContextInspector";
import { Play, RefreshCw, Square } from "lucide-react";
import { type ReactNode } from "react";
import { useAgentRuntime, type RuntimeAction } from "../context/AgentRuntimeContext";
import { useAgentSession } from "../context/AgentSessionContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useToast } from "../context/ToastContext";
import { Button, Panel, StatusBadge } from "./ui";

export function AgentRuntimeOverview({ children }: { children?: ReactNode }) {
  const { agents, selectedAgent } = useAgentSession();
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const toast = useToast();
  const { runtime, error, pending, refresh, runAction } = useAgentRuntime();
  const currentAgent = agents.find((a) => a.name === selectedAgent);
  const displayName = agentDisplayName(currentAgent) || selectedAgent;
  const act = async (action: RuntimeAction) => {
    const result = await runAction(action);
    if (!result) return;
    const message = action === "stop" ? t("智能体已进入休息状态", "Agent paused")
      : action === "restart" ? t("智能体已重新启动", "Agent restarted") : t("智能体已唤醒", "Agent awake");
    toast.success([message, ...(result.restart_warnings || [])].join(" "));
  };

  const running = Boolean(runtime?.runtime_running);
  const state = runtime?.status;
  const busy = Boolean(pending) || state === "starting" || state === "stopping";
  const ready = running && runtime?.runtime_ready;
  const journal = runtime?.journal ?? runtime?.memory;
  const waiting = journal?.projection?.retry_waiting ?? 0;
  const reviewBatches = journal?.projection?.review_batches ?? 0;
  const projectionError = journal?.projection?.error || journal?.last_maintenance?.projection_error;
  const review = runtime?.tasks?.needs_review;
  const reviewCount = Array.isArray(review) ? review.length : review || 0;

  const statusText = !runtime
    ? error
      ? t("暂不可用", "Unavailable")
      : t("读取中…", "Loading…")
    : state === "degraded"
      ? t("需要关注", "Needs attention")
      : state === "starting"
        ? t("正在唤醒…", "Starting…")
        : state === "stopping"
          ? t("正在休息…", "Stopping…")
          : ready
            ? t("在线陪伴中", "Awake")
            : running
              ? t("准备中…", "Preparing…")
              : t("休息中", "Resting");

  return (
    <Panel className="runtime-overview">
      <div className="runtime-heading">
        <div className="runtime-heading-copy">
          <h3>{displayName}</h3>
          <p>
            {ready
              ? t("可随时进行对话、实时语音与自动执行提醒任务。", "Ready for chat, live voice, and scheduled tasks.")
              : running
                ? t("正在启动并建立连接，请稍候…", "Starting up and preparing connections…")
                : t("当前处于休息状态，唤醒后即可响应消息与提醒。", "Currently resting. Wake to respond to messages and tasks.")}
          </p>
        </div>
        <StatusBadge tone={state === "degraded" ? "info" : ready ? "good" : "muted"} role="status">
          <span className="runtime-status-dot" aria-hidden="true" />
          {statusText}
        </StatusBadge>
      </div>

      <div className="runtime-controls">
        {running ? (
          <Button type="button" variant="secondary" disabled={busy} onClick={() => void act("stop")}>
            <Square size={13} />
            {pending === "stop" ? t("正在暂停…", "Pausing…") : t("暂停休息", "Pause Agent")}
          </Button>
        ) : (
          <Button type="button" variant="primary" disabled={!runtime || busy} onClick={() => void act("start")}>
            <Play size={13} />
            {pending === "start" ? t("正在唤醒…", "Waking…") : t("唤醒智能体", "Wake Agent")}
          </Button>
        )}
        {running ? (
          <Button type="button" variant="ghost" disabled={busy} onClick={() => void act("restart")}>
            <RefreshCw size={14} />
            {pending === "restart" ? t("重启中…", "Restarting…") : t("重启以应用新设置", "Restart")}
          </Button>
        ) : null}
      </div>

      {error ? (
        <div className="error-strip" role="alert">
          {error}{" "}
          <Button type="button" variant="ghost" onClick={() => void refresh()}>
            {t("重试", "Retry")}
          </Button>
        </div>
      ) : null}

      {runtime?.needs_restart ? (
        <div className="warning-strip">
          {running
            ? t("设置已保存，点击上方「重启」后对新对话生效。", "Settings saved. Restart the Agent to apply them.")
            : t("设置已保存，下次唤醒智能体时自动生效。", "Settings saved. They will apply when the Agent wakes up.")}
        </div>
      ) : null}

      {runtime?.error ? (
        <p className="task-error-copy" role="alert">
          {runtime.error}
        </p>
      ) : null}

      {waiting + reviewBatches > 0 ? (
        <div className="warning-strip" role="status">
          {t(`记忆整理 · ${waiting} 批待重试，${reviewBatches} 批需复核。未通过的内容已保留为草稿。`,
             `Memory updates · ${waiting} pending retry, ${reviewBatches} awaiting review. Rejected drafts are saved.`)}
        </div>
      ) : null}
      {projectionError ? (
        <div className="warning-strip" role="alert">
          {t(`记忆整理暂缓：${projectionError}`, `Memory update deferred: ${projectionError}`)}
        </div>
      ) : null}

      {reviewCount ? (
        <div className="warning-strip">
          <button
            type="button"
            className="underline font-semibold"
            onClick={() => navigate("/tasks")}
          >
            {t(`${reviewCount} 项提醒任务需要确认`, `${reviewCount} task${reviewCount === 1 ? "" : "s"} need checking`)}
          </button>
        </div>
      ) : null}

      <ContextInspector reports={runtime?.context_reports ?? []} />
      {children}
    </Panel>
  );
}
