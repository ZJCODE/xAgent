import { Play, RefreshCw, Square } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { useAgentSession } from "../context/AgentSessionContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useToast } from "../context/ToastContext";
import { getRuntime, restartRuntime, startRuntime, stopRuntime } from "../lib/api";
import type { AgentRuntimeStatus } from "../types";
import { Button, Panel, StatusBadge } from "./ui";

type RuntimeAction = "start" | "stop" | "restart";

export function AgentRuntimeOverview({
  restartRequired,
  settingsNotice,
  onSettingsApplied,
  children,
}: {
  restartRequired: boolean;
  settingsNotice?: string;
  children?: ReactNode;
  onSettingsApplied: () => void;
}) {
  const { agents, selectedAgent, refresh: refreshAgents } = useAgentSession();
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const toast = useToast();
  const [runtime, setRuntime] = useState<AgentRuntimeStatus | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<RuntimeAction | null>(null);
  const mounted = useRef(false);
  const loadSequence = useRef(0);
  const actionPending = useRef(false);

  const currentAgent = agents.find((a) => a.name === selectedAgent);
  const displayName = agentDisplayName(currentAgent) || selectedAgent;

  const load = useCallback(async (silent = false) => {
    const sequence = ++loadSequence.current;
    try {
      const result = await getRuntime();
      if (mounted.current && sequence === loadSequence.current) {
        setRuntime(result);
        setError("");
      }
    } catch (err) {
      if (!silent && mounted.current && sequence === loadSequence.current) {
        setError(err instanceof Error ? err.message : String(err));
      }
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void load();
    const interval = window.setInterval(() => {
      if (!actionPending.current) void load(true);
    }, 5000);
    return () => {
      mounted.current = false;
      loadSequence.current += 1;
      window.clearInterval(interval);
    };
  }, [load]);

  useEffect(() => {
    if (restartRequired) void load(true);
  }, [restartRequired, load]);

  const runAction = async (action: RuntimeAction) => {
    if (actionPending.current) return;
    actionPending.current = true;
    loadSequence.current += 1;
    setPending(action);
    setError("");
    try {
      const result = await (action === "start" ? startRuntime() : action === "stop" ? stopRuntime() : restartRuntime());
      if (!mounted.current) return;
      setRuntime(result);
      if (action === "restart" || action === "start") onSettingsApplied();
      const baseMsg =
        action === "stop"
          ? t("智能体已进入休息状态", "Agent paused")
          : action === "restart"
            ? t("智能体已重新启动", "Agent restarted")
            : t("智能体已唤醒", "Agent awake");
      toast.success([baseMsg, ...(result.restart_warnings || [])].join(" "));
      await load(true);
      if (mounted.current) await refreshAgents();
    } catch (err) {
      if (mounted.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      actionPending.current = false;
      if (mounted.current) setPending(null);
    }
  };

  const running = Boolean(runtime?.runtime_running);
  const state = runtime?.status;
  const busy = Boolean(pending) || state === "starting" || state === "stopping";
  const ready = running && runtime?.runtime_ready;
  const journal = runtime?.journal ?? runtime?.memory;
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
          <Button type="button" variant="secondary" disabled={busy} onClick={() => void runAction("stop")}>
            <Square size={13} />
            {pending === "stop" ? t("正在暂停…", "Pausing…") : t("暂停休息", "Pause Agent")}
          </Button>
        ) : (
          <Button type="button" variant="primary" disabled={!runtime || busy} onClick={() => void runAction("start")}>
            <Play size={13} />
            {pending === "start" ? t("正在唤醒…", "Waking…") : t("唤醒智能体", "Wake Agent")}
          </Button>
        )}
        {running ? (
          <Button type="button" variant="ghost" disabled={busy} onClick={() => void runAction("restart")}>
            <RefreshCw size={14} />
            {pending === "restart" ? t("重启中…", "Restarting…") : t("重启以应用新设置", "Restart")}
          </Button>
        ) : null}
      </div>

      {error ? (
        <div className="error-strip" role="alert">
          {error}{" "}
          <Button type="button" variant="ghost" onClick={() => void load()}>
            {t("重试", "Retry")}
          </Button>
        </div>
      ) : null}

      {settingsNotice ? (
        <div className="success-strip" role="status">
          {settingsNotice}
        </div>
      ) : null}

      {runtime?.needs_restart || restartRequired ? (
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

      {children}
    </Panel>
  );
}
