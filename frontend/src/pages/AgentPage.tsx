import {
  BookOpen,
  ChevronRight,
  Cpu,
  Edit3,
  FileCode2,
  FileText,
  History,
  MessageCircle,
  Puzzle,
  RotateCcw,
  Save,
  Trash2,
  X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AgentRuntimeOverview } from "../components/AgentRuntimeOverview";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { FeatureSetupModal } from "../components/FeatureSetupModal";
import { VoiceSettingsDialog } from "../components/VoiceSettingsDialog";
import { Button, EmptyState, IconButton, PageShell, PageToolbar, PanelHeader, Switch } from "../components/ui";
import { useAgentSession } from "../context/AgentSessionContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useToast } from "../context/ToastContext";
import { useUnsavedChanges } from "../context/UnsavedChangesContext";
import {
  clearMemory,
  clearMessages,
  clearWorkspace,
  getAgentConfig,
  getAgentEditSetupSchema,
  getAgentIdentity,
  getAgentInfo,
  getAgentVoiceSettings,
  getChannels,
  getDevices,
  getRuntimeLogs,
  getSkillsInfo,
  updateAgentConfig,
  updateAgentIdentity,
} from "../lib/api";
import type {
  AgentConfig,
  AgentEditSetupFeature,
  AgentEditSetupFeatureId,
  AgentEditSetupResponse,
  AgentEditSetupSchema,
  AgentIdentity,
  AgentInfo,
} from "../types";

function SetupFeatureRow({
  feature,
  onEdit,
  trBackend,
}: {
  feature: AgentEditSetupFeature;
  onEdit: (featureId: AgentEditSetupFeatureId) => void;
  trBackend: (raw?: string | null) => string;
}) {
  return (
    <button
      type="button"
      className="agent-setting-row"
      disabled={feature.disabled}
      aria-label={`${feature.label}: ${feature.status}`}
      title={feature.disabled ? feature.disabled_reason || undefined : feature.description}
      onClick={() => onEdit(feature.id)}
    >
      <span className="agent-setting-label">{trBackend(feature.label)}</span>
      <span className="agent-setting-copy">
        <span className="agent-setting-value">{trBackend(feature.status)}</span>
        {feature.disabled && feature.disabled_reason ? (
          <span className="agent-setting-hint">{feature.disabled_reason}</span>
        ) : null}
      </span>
      <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
    </button>
  );
}

function MaintenanceRow({
  title,
  description,
  actionLabel,
  onClear,
}: {
  title: string;
  description: string;
  actionLabel: string;
  onClear: () => void;
}) {
  return (
    <div className="maintenance-row">
      <div>
        <h4>{title}</h4>
        <p>{description}</p>
      </div>
      <Button type="button" variant="danger" onClick={onClear}>
        <Trash2 size={14} />
        {actionLabel}
      </Button>
    </div>
  );
}

function FieldLike({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="wizard-field">
      <span>{label}</span>
      {children}
    </label>
  );
}

type MaintenanceAction = "memory" | "messages" | "workspace";

export function AgentPage() {
  const { agents, selectedAgent, deleteAgent, refresh: refreshAgents } = useAgentSession();
  const { t, trBackend } = useLocale();
  const { navigate, debugControlsEnabled, setDebugControlsEnabled, openApiHelp, openDeviceHelp } = useNavigation();
  const toast = useToast();
  const { setDirty, confirmDiscard } = useUnsavedChanges();

  const currentAgent = agents.find((agent) => agent.name === selectedAgent);
  const displayName = agentDisplayName(currentAgent) || selectedAgent;

  const [info, setInfo] = useState<AgentInfo | null>(null);
  const [identity, setIdentity] = useState<AgentIdentity | null>(null);
  const [editorValue, setEditorValue] = useState("");
  const [editingPersona, setEditingPersona] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  // Connections summary
  const [weixinSummary, setWeixinSummary] = useState<string>("");
  const [devicesSummary, setDevicesSummary] = useState<string>("");
  const [skillsSummary, setSkillsSummary] = useState<string>("");

  // Advanced config & logs
  const [configExpanded, setConfigExpanded] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(() => window.location.hash === "#advanced");
  const [configData, setConfigData] = useState<AgentConfig | null>(null);
  const [configEditorValue, setConfigEditorValue] = useState("");
  const [configSaving, setConfigSaving] = useState(false);
  const [logs, setLogs] = useState<string | null>(null);
  const [logsBusy, setLogsBusy] = useState(false);
  const logsSequence = useRef(0);

  // Modals
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState("");
  const [deleteAcknowledged, setDeleteAcknowledged] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [maintenanceOpen, setMaintenanceOpen] = useState<MaintenanceAction | null>(null);
  const [maintenanceAcknowledged, setMaintenanceAcknowledged] = useState(false);
  const [maintenanceClearing, setMaintenanceClearing] = useState(false);
  const [setupSchema, setSetupSchema] = useState<AgentEditSetupSchema | null>(null);
  const [setupFeature, setSetupFeature] = useState<AgentEditSetupFeatureId | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const [voiceSettingsOpen, setVoiceSettingsOpen] = useState(false);
  const [voiceConfigured, setVoiceConfigured] = useState<boolean | null>(null);

  const dirty = useMemo(() => editorValue !== (identity?.identity || ""), [editorValue, identity]);
  const dirtyConfig = useMemo(
    () => Boolean(configData && configEditorValue !== configData.config),
    [configEditorValue, configData],
  );
  const dirtyAny = dirty || dirtyConfig;
  const editable = Boolean(info?.identity_editable);

  useEffect(() => {
    setDirty(dirtyAny);
    return () => setDirty(false);
  }, [dirtyAny, setDirty]);

  const loadSummaries = useCallback(async () => {
    void getChannels()
      .then((res) => {
        const wx = res.channels.find((c) => c.id === "weixin");
        if (!wx) setWeixinSummary(t("点击管理连接", "Manage connections"));
        else if (wx.status === "running" || wx.status === "connected") setWeixinSummary(t("微信已连接", "Weixin connected"));
        else if (wx.configured) setWeixinSummary(t("微信已配置 · 待连接", "Weixin configured"));
        else setWeixinSummary(t("扫码绑定微信账号", "Scan QR to connect Weixin"));
      })
      .catch(() => setWeixinSummary(t("管理微信与通道连接", "Manage Weixin & channels")));

    void getDevices()
      .then((res) => {
        const total = res.devices.length;
        const online = res.devices.filter((d) => d.online).length;
        if (total === 0) setDevicesSummary(t("尚未配对硬件设备", "No paired devices yet"));
        else setDevicesSummary(t(`已配对 ${total} 台（${online} 台在线）`, `${total} paired (${online} online)`));
      })
      .catch(() => setDevicesSummary(t("配对音箱、摄像头或传感器", "Pair speakers, cameras, or sensors")));

    void getSkillsInfo()
      .then((res) => {
        if (res.count === 0) setSkillsSummary(t("暂无自定义技能", "No skills yet"));
        else setSkillsSummary(t(`已启用 ${res.enabled_count} / ${res.count} 项技能`, `${res.enabled_count} of ${res.count} enabled`));
      })
      .catch(() => setSkillsSummary(t("开启或管理扩展技能", "Enable or customize skills")));
  }, [t]);

  const loadSetupSchema = useCallback(async () => {
    try {
      const [schema, voice] = await Promise.all([getAgentEditSetupSchema(), getAgentVoiceSettings()]);
      setSetupSchema(schema);
      setVoiceConfigured(voice.configured);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const load = useCallback(async () => {
    setError("");
    try {
      const [agentInfo, identityData] = await Promise.all([
        getAgentInfo(),
        getAgentIdentity().catch(() => null),
      ]);
      setInfo(agentInfo);
      setIdentity(identityData);
      setEditorValue(identityData?.identity || agentInfo.identity || "");
      await loadSetupSchema();
      void loadSummaries();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [loadSetupSchema, loadSummaries]);

  const loadConfig = async () => {
    try {
      const data = await getAgentConfig();
      setConfigData(data);
      setConfigEditorValue(data.config);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const loadLogs = useCallback(async () => {
    const seq = ++logsSequence.current;
    setLogsBusy(true);
    try {
      const res = await getRuntimeLogs();
      if (seq === logsSequence.current) setLogs(res.text);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (seq === logsSequence.current) setLogsBusy(false);
    }
  }, []);

  useEffect(() => {
    if (logs === null) return;
    const timer = window.setInterval(() => void loadLogs(), 3000);
    return () => window.clearInterval(timer);
  }, [logs, loadLogs]);

  useEffect(() => {
    setVoiceSettingsOpen(window.location.hash === "#voice");
    setVoiceConfigured(null);
    setRestartRequired(false);
    setEditingPersona(false);
    setConfigExpanded(false);
    setConfigData(null);
    setConfigEditorValue("");
    setLogs(null);
    void load();
  }, [load, selectedAgent]);

  useEffect(() => {
    if (configExpanded && !configData) {
      void loadConfig();
    }
  }, [configData, configExpanded]);

  const saveIdentity = async () => {
    const value = editorValue.trim();
    if (!value) {
      setError(t("人设描述不能为空", "Personality instructions cannot be empty"));
      return;
    }
    setSaving(true);
    setError("");
    try {
      const updated = await updateAgentIdentity(value);
      setIdentity(updated);
      setEditorValue(updated.identity);
      setEditingPersona(false);
      toast.success(t("性格与身份已保存", "Personality saved"));
      setRestartRequired(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const saveConfig = async () => {
    const value = configEditorValue.trim();
    if (!value) {
      setError(t("配置文件内容不能为空", "Config cannot be empty"));
      return;
    }
    setConfigSaving(true);
    setError("");
    try {
      const updated = await updateAgentConfig(value);
      setConfigData(updated);
      setConfigEditorValue(updated.config);
      toast.success(t("底层配置文件已保存", "Configuration saved"));
      setRestartRequired(true);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setConfigSaving(false);
    }
  };

  const onSetupSaved = async (result: AgentEditSetupResponse) => {
    setSetupFeature(null);
    if (!result.changed) {
      toast.info(t("未修改任何配置项", "No changes made"));
      return;
    }
    setRestartRequired((previous) => previous || result.restart_required);
    toast.success(t("设置已保存", "Settings saved"));
    await load();
    if (configExpanded) await loadConfig();
  };

  const maintenanceCopy: Record<
    MaintenanceAction,
    { title: string; description: string; confirmLabel: string; path?: string }
  > = {
    memory: {
      title: t("确定清空全部记忆？", "Clear all memory?"),
      description: t("将永久移除此智能体的所有日记、人物关系与长期笔记文件。", "Permanently removes all memory files for this Agent."),
      confirmLabel: t("确认清空记忆", "Clear memory"),
      path: info?.memory_dir,
    },
    messages: {
      title: t("确定清空全部对话记录？", "Clear all conversation history?"),
      description: t("将永久清空此智能体的历史消息记录。", "Permanently removes all stored message history."),
      confirmLabel: t("确认清空消息", "Clear messages"),
    },
    workspace: {
      title: t("确定清空工作区文件？", "Clear workspace files?"),
      description: t("将永久移除此智能体工作区中的所有文档与图片。", "Permanently removes all files from the workspace."),
      path: info?.workspace_dir,
      confirmLabel: t("确认清空文件", "Clear files"),
    },
  };

  const runMaintenanceClear = async () => {
    if (!maintenanceOpen || !maintenanceAcknowledged) return;
    setMaintenanceClearing(true);
    setError("");
    try {
      if (maintenanceOpen === "memory") await clearMemory();
      if (maintenanceOpen === "messages") {
        await clearMessages();
        await load();
      }
      if (maintenanceOpen === "workspace") await clearWorkspace();
      toast.success(t("清理完成", "Cleared successfully"));
      setMaintenanceOpen(null);
      setMaintenanceAcknowledged(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setMaintenanceClearing(false);
    }
  };

  const runDeleteAgent = async () => {
    if (!selectedAgent || deleteConfirm !== selectedAgent || !deleteAcknowledged) return;
    setDeleting(true);
    setError("");
    try {
      await deleteAgent(selectedAgent, deleteConfirm);
      toast.success(t(`已删除智能体「${displayName}」`, `Deleted agent "${displayName}"`));
      setDeleteOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setDeleting(false);
    }
  };

  const personaSummaryText = useMemo(() => {
    const cleaned = editorValue
      .replace(/^#+\s+.*$/gm, "")
      .trim();
    return cleaned || t("暂未填写性格描述。", "No personality description yet.");
  }, [editorValue, t]);

  if (!selectedAgent) {
    return (
      <PageShell className="agent-page">
        <PageToolbar title={t("设置", "Settings")} subtitle={t("管理智能体的性格、大脑与外部连接。", "Manage personality, model, and connections.")} />
        <EmptyState title={t("尚未选择智能体", "No Agent selected")}>
          {t("请先在左上角创建一个智能体。", "Create an agent first to configure its settings.")}
        </EmptyState>
      </PageShell>
    );
  }

  const observabilityFeature = (setupSchema?.features || []).find((f) => f.id === "observability");

  return (
    <PageShell className="agent-page">
      <PageToolbar
        title={t("智能体设置", "Settings")}
        subtitle={t(`定制 ${displayName} 的性格、大脑模型、微信连接与扩展能力。`, `Customize ${displayName}'s personality, brain, and connections.`)}
      />
      {error ? <div className="error-strip">{error}</div> : null}

      <div className="agent-scroll-body">
        <div className="agent-grid">
          {/* Section 1: Live Status & Brain Capabilities */}
          <AgentRuntimeOverview
            key={selectedAgent}
            restartRequired={restartRequired}
            onSettingsApplied={() => {
              setRestartRequired(false);
              void getAgentInfo().then(setInfo).catch(() => {});
            }}
          >
            <div className="mt-5 pt-5 border-t border-[var(--border)]">
              <h4 className="settings-section-title">{t("大脑与感官", "Brain & Senses")}</h4>
              <p className="settings-section-subtitle">
                {t("选择思考模型，开启联网搜索、绘图与语音音色。", "Choose the reasoning model, web search, image generation, and voice.")}
              </p>
              <div className="agent-setting-list">
                {(setupSchema?.features || [])
                  .filter((feature) => feature.id !== "observability")
                  .map((feature) => (
                    <SetupFeatureRow
                      key={feature.id}
                      feature={feature}
                      onEdit={setSetupFeature}
                      trBackend={trBackend}
                    />
                  ))}
                <button type="button" className="agent-setting-row" onClick={() => setVoiceSettingsOpen(true)}>
                  <span className="agent-setting-label">{t("语音音色与唤醒", "Voice")}</span>
                  <span className="agent-setting-value">
                    {voiceConfigured === null
                      ? t("读取中…", "Loading…")
                      : voiceConfigured
                        ? t("已配置", "Configured")
                        : t("待配置", "Needs setup")}
                  </span>
                  <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
                </button>
              </div>
            </div>
          </AgentRuntimeOverview>

          {/* Section 2: Personality & Instructions (Friendly Card first, Editor on demand) */}
          <section className="settings-card">
            <PanelHeader
              title={t("性格与身份设定", "Personality & Identity")}
              meta={t("决定智能体是谁、说话的语气，以及它如何看待与你的关系。", "Shapes who your Agent is and how it speaks.")}
              actions={
                !editingPersona ? (
                  <Button type="button" variant="secondary" disabled={!editable} onClick={() => setEditingPersona(true)}>
                    <Edit3 size={14} />
                    {t("编辑人设", "Edit")}
                  </Button>
                ) : (
                  <div className="toolbar-actions">
                    <Button type="button" variant="primary" disabled={!editable || !dirty || saving} onClick={() => void saveIdentity()}>
                      <Save size={14} />
                      {saving ? t("保存中…", "Saving…") : t("保存", "Save")}
                    </Button>
                    <IconButton
                      type="button"
                      disabled={!dirty || saving}
                      onClick={() => setEditorValue(identity?.identity || "")}
                      title={t("还原修改", "Revert")}
                    >
                      <RotateCcw size={15} />
                    </IconButton>
                    <IconButton
                      type="button"
                      disabled={saving}
                      onClick={async () => {
                        if (dirty && !(await confirmDiscard())) return;
                        setEditorValue(identity?.identity || "");
                        setEditingPersona(false);
                      }}
                      title={t("收起编辑器", "Close editor")}
                    >
                      <X size={15} />
                    </IconButton>
                  </div>
                )
              }
            />
            {editingPersona ? (
              <textarea
                className="identity-editor"
                value={editorValue}
                disabled={!editable || saving}
                onChange={(event) => setEditorValue(event.target.value)}
              />
            ) : (
              <div className="persona-preview-box">{personaSummaryText}</div>
            )}
          </section>

          {/* Section 3: Connections & Extensions (Weixin, Devices, Skills with Live Status!) */}
          <section className="settings-card">
            <h3 className="settings-section-title">{t("连接世界与能力扩展", "Connections & Extensions")}</h3>
            <p className="settings-section-subtitle">
              {t("把同一个智能体接入微信聊天、房间智能硬件，或为它开启新技能。", "Connect Weixin, pair smart devices, or enable skills.")}
            </p>
            <div className="agent-setting-list">
              <button type="button" className="settings-hub-link" onClick={() => navigate("/channels")}>
                <span className="agent-setting-label">
                  <MessageCircle size={16} className="text-emerald-600" />
                  {t("微信与外部通道", "Weixin & Channels")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">{weixinSummary}</span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>

              <button type="button" className="settings-hub-link" onClick={() => navigate("/devices")}>
                <span className="agent-setting-label">
                  <Cpu size={16} className="text-sky-600" />
                  {t("智能硬件设备", "Smart Devices")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">{devicesSummary}</span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>

              <button type="button" className="settings-hub-link" onClick={() => navigate("/skills")}>
                <span className="agent-setting-label">
                  <Puzzle size={16} className="text-amber-600" />
                  {t("技能扩展包", "Skills")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">{skillsSummary}</span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>
            </div>
          </section>

          {/* Section 4 (Layer 3 Deep Entry): Advanced & Developer Options */}
          <details
            className="advanced-disclosure-card"
            open={advancedOpen}
            onToggle={(event) => setAdvancedOpen((event.currentTarget as HTMLDetailsElement).open)}
          >
            <summary className="advanced-disclosure-summary">
              <div>
                <h3 className="settings-section-title m-0">{t("高级与开发者选项", "Advanced & Developer")}</h3>
                <p className="settings-section-subtitle m-0">
                  {t(
                    "跨端原始流水、对话调试开关、API 与硬件协议文档、底层 config.yaml、运行日志及数据清理",
                    "Activity logs, debug controls, API docs, raw config.yaml, runtime logs, and data reset",
                  )}
                </p>
              </div>
              <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
            </summary>

            <div className="advanced-disclosure-body">
              <div>
                <div className="advanced-row">
                  <div className="advanced-row-copy">
                    <h4>{t("完整消息与工具调用流水", "Message & Tool Activity Log")}</h4>
                    <p>{t("查阅所有渠道的原始消息记录、系统事件与工具调用参数。", "Inspect raw messages and tool invocations across all channels.")}</p>
                  </div>
                  <Button type="button" variant="secondary" onClick={() => navigate("/message")}>
                    <History size={14} />
                    {t("打开流水", "Open log")}
                  </Button>
                </div>

                <div className="advanced-row">
                  <div className="advanced-row-copy">
                    <h4>{t("在聊天栏显示调试工具", "Show chat debug tools")}</h4>
                    <p>{t("开启后，聊天输入框旁会显示「切换模拟 User ID」与「注入环境观察 (Observe)」按钮。", "Adds User ID switching and Observation injection buttons to the chat composer.")}</p>
                  </div>
                  <Switch
                    checked={debugControlsEnabled}
                    ariaLabel={t("在聊天栏显示调试工具", "Show chat debug tools")}
                    onChange={setDebugControlsEnabled}
                  />
                </div>

                {observabilityFeature ? (
                  <div className="advanced-row">
                    <div className="advanced-row-copy">
                      <h4>{t("调用链追踪 (Langfuse)", "Observability (Langfuse)")}</h4>
                      <p>{trBackend(observabilityFeature.status)}</p>
                    </div>
                    <Button
                      type="button"
                      variant="secondary"
                      disabled={observabilityFeature.disabled}
                      onClick={() => setSetupFeature("observability")}
                    >
                      {t("配置", "Configure")}
                    </Button>
                  </div>
                ) : null}

                <div className="advanced-row">
                  <div className="advanced-row-copy">
                    <h4>{t("HTTP / WebSocket 接口与硬件协议文档", "API & Hardware Developer Guides")}</h4>
                    <p>{t("查看直接调用智能体的代码示例，以及 ESP32 / 树莓派硬件接入指南。", "Code examples for HTTP/WebSocket chat and ESP32/Raspberry Pi device endpoints.")}</p>
                  </div>
                  <div className="toolbar-actions">
                    <Button type="button" variant="secondary" onClick={openApiHelp}>
                      <BookOpen size={14} />
                      {t("API 文档", "API Help")}
                    </Button>
                    <Button type="button" variant="ghost" onClick={openDeviceHelp}>
                      {t("硬件接入指南", "Hardware Guide")}
                    </Button>
                  </div>
                </div>

                <div className="advanced-row">
                  <div className="advanced-row-copy">
                    <h4>{t("运行日志与已加载工具", "Runtime Logs & Tools")}</h4>
                    <p>
                      {info
                        ? t(`当前已配置 ${info.tools?.length || 0} 个工具 · 目录 ${currentAgent?.path || ""}`, `${info.tools?.length || 0} tools · ${currentAgent?.path || ""}`)
                        : t("查看后台实时日志输出", "Inspect live background runtime logs")}
                    </p>
                  </div>
                  <Button
                    type="button"
                    variant="secondary"
                    disabled={logsBusy}
                    onClick={() => (logs === null ? void loadLogs() : setLogs(null))}
                  >
                    <FileText size={14} />
                    {logs !== null ? t("收起日志", "Hide logs") : logsBusy ? t("读取中…", "Loading…") : t("查看日志", "View logs")}
                  </Button>
                </div>

                {logs !== null ? (
                  <div className="channel-log-panel">
                    <div className="channel-log-header">
                      <span>{t("智能体运行日志 · 每 3 秒自动刷新", "Agent runtime logs · Auto refresh")}</span>
                      <IconButton title={t("关闭日志", "Close logs")} onClick={() => { logsSequence.current += 1; setLogs(null); }}>
                        <X size={15} />
                      </IconButton>
                    </div>
                    <pre className="channel-log-output">{logs.trim() || t("暂无日志输出。", "No log output yet.")}</pre>
                  </div>
                ) : null}

                {info?.tools?.length ? (
                  <div className="pt-3">
                    <div className="chip-list">
                      {info.tools.map((tool) => (
                        <span key={tool} className="data-chip">
                          {tool}
                        </span>
                      ))}
                    </div>
                  </div>
                ) : null}

                <div className="advanced-row mt-2">
                  <div className="advanced-row-copy">
                    <h4>{t("底层配置文件 (config.yaml)", "Raw Configuration (config.yaml)")}</h4>
                    <p>{configData?.path || t("直接查看或编辑 YAML 原始配置。", "Inspect or edit the raw YAML file directly.")}</p>
                  </div>
                  <Button
                    type="button"
                    variant="secondary"
                    onClick={async () => {
                      if (configExpanded && dirtyConfig && !(await confirmDiscard())) return;
                      setConfigExpanded((v) => !v);
                    }}
                  >
                    <FileCode2 size={14} />
                    {configExpanded ? t("收起源码", "Hide YAML") : t("编辑 config.yaml", "Edit YAML")}
                  </Button>
                </div>

                {configExpanded ? (
                  <div className="mt-3 grid gap-3">
                    <div className="toolbar-actions justify-end">
                      <Button type="button" variant="primary" disabled={!dirtyConfig || configSaving} onClick={() => void saveConfig()}>
                        <Save size={14} />
                        {configSaving ? t("保存中…", "Saving…") : t("保存 YAML", "Save YAML")}
                      </Button>
                      <IconButton
                        type="button"
                        disabled={!dirtyConfig || configSaving}
                        onClick={() => setConfigEditorValue(configData?.config || "")}
                        title={t("还原修改", "Revert")}
                      >
                        <RotateCcw size={15} />
                      </IconButton>
                    </div>
                    <textarea
                      className="identity-editor"
                      value={configEditorValue}
                      disabled={configSaving}
                      onChange={(event) => setConfigEditorValue(event.target.value)}
                    />
                  </div>
                ) : null}
              </div>

              {/* Danger Zone inside Advanced */}
              <div className="pt-4 border-t border-[var(--border)]">
                <h4 className="settings-section-title text-[var(--danger)]">{t("数据清理与删除", "Data Reset & Danger Zone")}</h4>
                <div className="maintenance-list">
                  <MaintenanceRow
                    title={t("清空记忆库", "Clear memory")}
                    description={t("移除所有日记、人物关系与长期笔记文件。", "Remove all stored memory files.")}
                    actionLabel={t("清空", "Clear")}
                    onClear={() => setMaintenanceOpen("memory")}
                  />
                  <MaintenanceRow
                    title={t("清空消息记录", "Clear messages")}
                    description={t("移除所有历史消息与工具流水记录。", "Remove stored message history.")}
                    actionLabel={t("清空", "Clear")}
                    onClear={() => setMaintenanceOpen("messages")}
                  />
                  <MaintenanceRow
                    title={t("清空工作区文件", "Clear files")}
                    description={t("移除智能体工作区内的全部本地文件。", "Remove all files from the local workspace.")}
                    actionLabel={t("清空", "Clear")}
                    onClear={() => setMaintenanceOpen("workspace")}
                  />
                  <div className="maintenance-row">
                    <div>
                      <h4>{t("删除此智能体", "Delete Agent")}</h4>
                      <p>
                        {t(
                          `永久移除「${displayName}」及其位于 ${currentAgent?.path || "本地目录"} 的全部数据。`,
                          `Permanently remove "${displayName}" and all local data at ${currentAgent?.path || "its directory"}.`,
                        )}
                      </p>
                    </div>
                    <Button type="button" variant="danger" disabled={!selectedAgent} onClick={() => setDeleteOpen(true)}>
                      <Trash2 size={14} />
                      {t("删除智能体", "Delete")}
                    </Button>
                  </div>
                </div>
              </div>
            </div>
          </details>
        </div>
      </div>

      {maintenanceOpen ? (
        <ConfirmDialog
          open
          title={maintenanceCopy[maintenanceOpen].title}
          description={
            <>
              <p>{maintenanceCopy[maintenanceOpen].description}</p>
              {maintenanceCopy[maintenanceOpen].path ? (
                <code className="confirm-path">{maintenanceCopy[maintenanceOpen].path}</code>
              ) : null}
            </>
          }
          confirmLabel={maintenanceClearing ? t("清理中…", "Clearing...") : maintenanceCopy[maintenanceOpen].confirmLabel}
          confirmDisabled={maintenanceClearing || !maintenanceAcknowledged}
          cancelLabel={t("取消", "Cancel")}
          onCancel={() => {
            if (maintenanceClearing) return;
            setMaintenanceOpen(null);
            setMaintenanceAcknowledged(false);
          }}
          onConfirm={() => void runMaintenanceClear()}
        >
          <label className="wizard-checkbox">
            <input
              type="checkbox"
              checked={maintenanceAcknowledged}
              onChange={(event) => setMaintenanceAcknowledged(event.target.checked)}
            />
            <span>{t("我了解此操作不可恢复", "I understand this cannot be undone")}</span>
          </label>
        </ConfirmDialog>
      ) : null}

      <ConfirmDialog
        open={deleteOpen}
        title={t(`永久删除智能体「${displayName}」？`, `Delete agent "${displayName}"?`)}
        description={
          <>
            {currentAgent?.channel_running ? (
              <div className="warning-strip">
                {t("智能体当前正在运行，删除前将自动停止。", "The Agent is currently running and will be stopped before deletion.")}
              </div>
            ) : null}
            <p>
              {t(
                "此操作将永久删除人设、配置、记忆、对话记录、文件、技能与提醒任务：",
                "This permanently removes config, identity, memory, messages, workspace, skills, and tasks at:",
              )}
            </p>
            <code className="confirm-path">{currentAgent?.path}</code>
          </>
        }
        confirmLabel={deleting ? t("删除中…", "Deleting...") : t("确认永久删除", "Delete agent")}
        cancelLabel={t("取消", "Cancel")}
        confirmDisabled={deleting || deleteConfirm !== selectedAgent || !deleteAcknowledged || !selectedAgent}
        onCancel={() => {
          if (deleting) return;
          setDeleteOpen(false);
          setDeleteConfirm("");
          setDeleteAcknowledged(false);
        }}
        onConfirm={() => void runDeleteAgent()}
      >
        <label className="wizard-checkbox">
          <input
            type="checkbox"
            checked={deleteAcknowledged}
            onChange={(event) => setDeleteAcknowledged(event.target.checked)}
          />
          <span>{t("我了解此操作不可恢复", "I understand this cannot be undone")}</span>
        </label>
        <FieldLike label={t(`请输入标识 ID「${selectedAgent}」确认`, `Type "${selectedAgent}" to confirm`)}>
          <input
            value={deleteConfirm}
            placeholder={selectedAgent}
            onChange={(event) => setDeleteConfirm(event.target.value)}
          />
        </FieldLike>
      </ConfirmDialog>

      {setupFeature && setupSchema ? (
        <FeatureSetupModal
          open={Boolean(setupFeature)}
          feature={setupFeature}
          schema={setupSchema}
          onClose={() => setSetupFeature(null)}
          onSaved={(result) => void onSetupSaved(result)}
        />
      ) : null}

      {voiceSettingsOpen ? (
        <VoiceSettingsDialog
          key={`${selectedAgent}:voice`}
          onClose={() => {
            setVoiceSettingsOpen(false);
            if (window.location.hash === "#voice") {
              window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}`);
              window.dispatchEvent(new Event("xagent:locationchange"));
            }
          }}
          onSaved={(result) => {
            toast.success(
              !result.changed
                ? t("语音设置已是最新", "Voice settings are up to date")
                : t("语音设置已保存", "Voice settings saved"),
            );
            setRestartRequired((previous) => previous || result.restart_required);
            void loadSetupSchema();
            void refreshAgents();
            if (configExpanded && !dirtyConfig) void loadConfig();
          }}
        />
      ) : null}
    </PageShell>
  );
}
