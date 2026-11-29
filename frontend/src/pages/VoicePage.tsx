import { Mic, MicOff, Play, SlidersHorizontal } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { VoiceSettingsDialog } from "../components/VoiceSettingsDialog";
import { Button, EmptyState, PageShell, PageToolbar, Panel, SegmentedControl, StatusBadge } from "../components/ui";
import { useAgentSession } from "../context/AgentSessionContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { classNames } from "../lib/format";
import { VoiceSessionController, initialVoiceSnapshot } from "../lib/voiceSessionController";

export function VoicePage() {
  const { agents, selectedAgent, refresh } = useAgentSession();
  const { t } = useLocale();
  const currentAgent = agents.find((agent) => agent.name === selectedAgent);
  const configuredApiUrl = currentAgent?.api_url || "";
  const agentLabel = agentDisplayName(currentAgent) || "Agent";

  if (!selectedAgent) {
    return (
      <PageShell className="channels-page voice-page">
        <PageToolbar title={t("实时语音", "Voice")} subtitle={t("像打电话一样自然交谈。", "Talk with your Agent, your way.")} />
        <div className="channels-content voice-content">
          <EmptyState
            icon={<Mic size={22} />}
            title={t("还没有智能体", "No Agent yet")}
          >
            {t("先创建一个智能体即可开启语音通话。", "Create an agent first to start voice conversations.")}
          </EmptyState>
        </div>
      </PageShell>
    );
  }

  return (
    <VoiceSession
      key={selectedAgent}
      agentLabel={agentLabel}
      configuredApiUrl={configuredApiUrl}
      refreshAgents={refresh}
    />
  );
}

function VoiceSession({
  agentLabel,
  configuredApiUrl,
  refreshAgents,
}: {
  agentLabel: string;
  configuredApiUrl: string;
  refreshAgents: () => Promise<void>;
}) {
  const { t } = useLocale();
  const toast = useToast();
  const [state, setState] = useState(initialVoiceSnapshot);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const controller = useRef<VoiceSessionController | null>(null);
  const transcriptRef = useRef<HTMLUListElement>(null);
  const followTranscript = useRef(true);

  useEffect(() => {
    const session = new VoiceSessionController(configuredApiUrl, refreshAgents);
    controller.current = session;
    const unsubscribe = session.subscribe(setState);
    const visibility = () => (document.visibilityState === "hidden" ? session.hide() : session.show());
    const hide = () => session.hide();
    const show = () => session.show();
    const blur = () => session.release();
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", show);
    window.addEventListener("blur", blur);
    if (document.visibilityState === "hidden") session.hide();
    void session.open();
    return () => {
      unsubscribe();
      session.dispose();
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", show);
      window.removeEventListener("blur", blur);
      if (controller.current === session) controller.current = null;
    };
  }, [configuredApiUrl, refreshAgents]);

  const { mode, started, muted, level, lines, error, floor } = state;

  useLayoutEffect(() => {
    const transcript = transcriptRef.current;
    if (transcript && followTranscript.current) transcript.scrollTop = transcript.scrollHeight;
  }, [lines]);

  const phase = state.connection;
  const live = phase === "live";
  const continuous = mode === "continuous";
  const holding = !continuous && (state.capture === "opening" || state.capture === "recording");
  const playing = state.playback !== "idle";
  const capturing = state.capture === "recording";
  const connecting = ["checking", "connecting", "reconnecting"].includes(phase);

  const talkLabel = continuous
    ? started
      ? t("结束通话", "End call")
      : state.resumable
        ? t("继续通话", "Resume")
        : t("开始自由对话", "Start conversation")
    : holding
      ? t("松开结束发言", "Release to send")
      : playing
        ? t("正在回应…", "Speaking…")
        : t("按住说话", "Hold to talk");

  const activity =
    state.paused || state.resumable
      ? t("已暂停", "Paused")
      : phase === "reconnecting"
        ? t("重连中…", "Reconnecting…")
        : connecting
          ? t("连接中…", "Connecting…")
          : continuous && !started
            ? t("待开始", "Ready to start")
            : muted && continuous
              ? t("已静音", "Muted")
              : playing
                ? t("正在回应", "Speaking")
                : floor === "thinking"
                  ? t("思考中…", "Thinking…")
                  : capturing
                    ? t("正在倾听", "Listening")
                    : t("就绪", "Ready");

  const statusBadgeText =
    state.paused || state.resumable
      ? t("已暂停", "Paused")
      : live
        ? t("已就绪", "Ready")
        : phase === "idle"
          ? t("待开始", "Idle")
          : phase === "reconnecting"
            ? t("重连中…", "Reconnecting…")
            : connecting
              ? t("连接中…", "Connecting…")
              : phase === "failed"
                ? t("连接中断", "Disconnected")
                : phase === "unconfigured"
                  ? t("待配置语音", "Needs setup")
                  : phase === "restart"
                    ? t("需重启生效", "Restart required")
                    : t("休息中", "Offline");

  const canStart = !state.paused && ["idle", "live", "failed"].includes(phase);
  const releaseHold = () => controller.current?.release();
  const beginHold = () => controller.current?.press();

  const orbScale = 1 + Math.min(1, Math.max(0, level)) * 0.48;
  const orbStyle = { "--orb-scale": orbScale.toFixed(3) } as CSSProperties;

  return (
    <PageShell className="channels-page voice-page">
      <PageToolbar
        title={t("实时语音", "Voice")}
        subtitle={t(`与 ${agentLabel} 自然交谈，随时调节音色与语速。`, `Talk naturally with ${agentLabel}.`)}
        actions={
          <div className="toolbar-actions">
            <StatusBadge tone={live ? "good" : connecting ? "info" : phase === "failed" ? "danger" : "muted"}>
              {statusBadgeText}
            </StatusBadge>
            <Button type="button" variant="secondary" onClick={() => setSettingsOpen(true)}>
              <SlidersHorizontal size={14} />
              <span>{t("音色与设置", "Voice settings")}</span>
            </Button>
          </div>
        }
      />

      <div className="channels-content voice-content">
        {error ? (
          <div className="error-strip" role="alert">
            {error}
          </div>
        ) : null}

        {phase === "failed" && !continuous ? (
          <div>
            <Button type="button" variant="secondary" onClick={() => void controller.current?.open()}>
              {t("重新连接语音", "Retry connection")}
            </Button>
          </div>
        ) : null}

        {phase === "unconfigured" ? (
          <div className="device-readiness-banner">
            <p className="wizard-hint">
              {t("首次使用语音只需配置一次语音密钥与音色，立刻即可开聊。", "Set up your voice key and tone once to start talking right here.")}
            </p>
            <Button type="button" variant="primary" onClick={() => setSettingsOpen(true)}>
              <SlidersHorizontal size={14} />
              {t("立即配置语音", "Set up voice")}
            </Button>
          </div>
        ) : null}

        {phase === "stopped" || phase === "restart" ? (
          <div className="device-readiness-banner">
            <p className="wizard-hint">
              {phase === "restart"
                ? t("语音设置已更新，重启智能体后即可生效。", "Restart your Agent to apply the new voice settings.")
                : t(`唤醒 ${agentLabel} 即可开始实时语音通话。`, `Wake ${agentLabel} to use live voice.`)}
            </p>
            <Button type="button" variant="primary" onClick={() => void controller.current?.prepareAgent()}>
              <Play size={14} />
              {phase === "restart" ? t("重启智能体", "Restart Agent") : t("唤醒智能体", "Wake Agent")}
            </Button>
          </div>
        ) : null}

        <Panel className="voice-panel">
          <div className="voice-top-controls">
            <SegmentedControl
              value={mode}
              ariaLabel={t("通话模式", "Conversation mode")}
              options={[
                { value: "hold", label: t("按住说话", "Hold to talk") },
                { value: "continuous", label: t("自由连续对话", "Continuous") },
              ]}
              onChange={(nextMode) => controller.current?.setMode(nextMode)}
            />
            <StatusBadge tone={capturing ? "good" : playing || floor === "thinking" ? "info" : "muted"}>
              {activity}
            </StatusBadge>
          </div>

          <div className="talk-stage">
            <div
              className={classNames(
                "orb-halo-wrap",
                capturing && "is-listening",
                playing && "is-speaking",
                floor === "thinking" && "is-thinking",
              )}
              style={orbStyle}
            >
              <span className="orb-ring orb-ring-outer" aria-hidden="true" />
              <span className="orb-ring" aria-hidden="true" />
              {continuous ? (
                <button
                  type="button"
                  className={classNames("talk-button", started && "holding", playing && "playing")}
                  disabled={!started && !canStart}
                  aria-label={talkLabel}
                  onClick={() => (started ? controller.current?.end() : controller.current?.start())}
                >
                  <Mic size={28} />
                  <span>{talkLabel}</span>
                </button>
              ) : (
                <button
                  type="button"
                  className={classNames("talk-button", holding && "holding", playing && "playing")}
                  disabled={!live}
                  aria-pressed={holding}
                  aria-label={talkLabel}
                  onPointerDown={(event) => {
                    if (event.button !== 0) return;
                    event.preventDefault();
                    event.currentTarget.setPointerCapture(event.pointerId);
                    beginHold();
                  }}
                  onPointerUp={releaseHold}
                  onPointerCancel={releaseHold}
                  onLostPointerCapture={releaseHold}
                  onContextMenu={(event) => event.preventDefault()}
                  onKeyDown={(event) => {
                    if (event.repeat) return;
                    if (event.key === " " || event.key === "Enter") {
                      event.preventDefault();
                      beginHold();
                    }
                  }}
                  onKeyUp={(event) => {
                    if (event.key === " " || event.key === "Enter") {
                      event.preventDefault();
                      releaseHold();
                    }
                  }}
                  onBlur={releaseHold}
                >
                  <Mic size={28} />
                  <span>{talkLabel}</span>
                </button>
              )}
            </div>

            {continuous && started ? (
              <Button
                type="button"
                variant={muted ? "danger" : "secondary"}
                aria-pressed={muted}
                onClick={() => controller.current?.mute(!muted)}
              >
                {muted ? <MicOff size={15} /> : <Mic size={15} />}
                {muted ? t("取消静音", "Unmute") : t("静音麦克风", "Mute mic")}
              </Button>
            ) : null}

            <p className="voice-caption">
              {continuous
                ? t("开启后可自然来回交谈；外放扩音较大时建议佩戴耳机防回声。", "Speak naturally back and forth. Headphones help avoid speaker echo.")
                : t("按住中心圆球说话，松开后智能体即刻回应（支持空格键按住）。", "Press and hold the orb to speak; release to hear a reply.")}
            </p>
          </div>

          <ul
            className="voice-transcript"
            ref={transcriptRef}
            onScroll={(event) => {
              const element = event.currentTarget;
              followTranscript.current = element.scrollHeight - element.scrollTop - element.clientHeight <= 48;
            }}
          >
            {lines.length === 0 ? (
              <li className="voice-transcript-empty">
                {t("开始说话后，实时对话字幕会显示在这里。", "Live conversation transcripts appear here as you speak.")}
              </li>
            ) : null}
            {lines.map((line) => (
              <li key={line.id} className={classNames(line.role === "user" && "from-user")}>
                <span className="role">{line.role === "user" ? t("你", "You") : agentLabel}</span>
                {line.text}
              </li>
            ))}
          </ul>
        </Panel>
      </div>

      {settingsOpen ? (
        <VoiceSettingsDialog
          onClose={() => setSettingsOpen(false)}
          onSaved={(result) => {
            toast.success(
              !result.changed
                ? t("语音设置已是最新", "Voice settings are up to date")
                : t("语音设置已保存", "Voice settings saved"),
            );
            void refreshAgents().then(() => controller.current?.open());
          }}
        />
      ) : null}
    </PageShell>
  );
}
