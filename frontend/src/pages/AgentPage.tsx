import {
  Activity,
  BookOpen,
  ChevronRight,
  Cpu,
  Edit3,
  Eraser,
  FileCode2,
  FileText,
  MessageCircle,
  Puzzle,
  RefreshCw,
  RotateCcw,
  Save,
  Terminal,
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
import { classNames } from "../lib/format";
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

function FieldLike({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="wizard-field">
      <span>{label}</span>
      {children}
    </label>
  );
}

type MaintenanceAction = "messages" | "memory" | "workspace";

const DATA_RESET_ORDER: MaintenanceAction[] = ["messages", "memory", "workspace"];

export function AgentPage() {
  const { agents, selectedAgent, deleteAgent, refresh: refreshAgents } = useAgentSession();
  const { t, trBackend } = useLocale();
  const { navigate, debugControlsEnabled, setDebugControlsEnabled, openApiHelp } = useNavigation();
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

  // Developer section & modals
  const [advancedOpen, setAdvancedOpen] = useState(() => window.location.hash === "#advanced");
  const [logsModalOpen, setLogsModalOpen] = useState(false);
  const [logs, setLogs] = useState<string>("");
  const [logsBusy, setLogsBusy] = useState(false);
  const logsSequence = useRef(0);

  const [configModalOpen, setConfigModalOpen] = useState(false);
  const [configLoading, setConfigLoading] = useState(false);
  const [configData, setConfigData] = useState<AgentConfig | null>(null);
  const [configEditorValue, setConfigEditorValue] = useState("");
  const [configSaving, setConfigSaving] = useState(false);

  // Data management & delete modals
  const [dataResetOpen, setDataResetOpen] = useState(false);
  const [selectedClearScopes, setSelectedClearScopes] = useState<Set<MaintenanceAction>>(() => new Set());
  const [maintenanceAcknowledged, setMaintenanceAcknowledged] = useState(false);
  const [maintenanceClearing, setMaintenanceClearing] = useState(false);

  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState("");
  const [deleteAcknowledged, setDeleteAcknowledged] = useState(false);
  const [deleting, setDeleting] = useState(false);

  // Feature setup & voice modals
  const [setupSchema, setSetupSchema] = useState<AgentEditSetupSchema | null>(null);
  const [setupFeature, setSetupFeature] = useState<AgentEditSetupFeatureId | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const [voiceSettingsOpen, setVoiceSettingsOpen] = useState(false);
  const [voiceConfigured, setVoiceConfigured] = useState<boolean | null>(null);

  const dirty = useMemo(() => editorValue !== (identity?.identity || ""), [editorValue, identity]);
  const dirtyConfig = useMemo(
    () => Boolean(configModalOpen && configData && configEditorValue !== configData.config),
    [configData, configEditorValue, configModalOpen],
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

  const loadConfig = useCallback(async () => {
    setConfigLoading(true);
    try {
      const data = await getAgentConfig();
      setConfigData(data);
      setConfigEditorValue(data.config);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setConfigLoading(false);
    }
  }, []);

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
    if (!logsModalOpen) return;
    void loadLogs();
    const timer = window.setInterval(() => void loadLogs(), 3000);
    return () => {
      logsSequence.current += 1;
      window.clearInterval(timer);
    };
  }, [logsModalOpen, loadLogs]);

  useEffect(() => {
    if (!logsModalOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setLogsModalOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [logsModalOpen]);

  const requestCloseConfigModal = useCallback(async () => {
    if (configSaving) return;
    if (dirtyConfig && !(await confirmDiscard())) return;
    if (configData) setConfigEditorValue(configData.config);
    setConfigModalOpen(false);
  }, [configData, configSaving, confirmDiscard, dirtyConfig]);

  useEffect(() => {
    if (!configModalOpen) return;
    if (!configData) void loadConfig();
  }, [configData, configModalOpen, loadConfig]);

  useEffect(() => {
    if (!configModalOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        void requestCloseConfigModal();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [configModalOpen, requestCloseConfigModal]);

  useEffect(() => {
    setVoiceSettingsOpen(window.location.hash === "#voice");
    setVoiceConfigured(null);
    setRestartRequired(false);
    setEditingPersona(false);
    setConfigModalOpen(false);
    setConfigData(null);
    setConfigEditorValue("");
    setLogsModalOpen(false);
    setLogs("");
    void load();
  }, [load, selectedAgent]);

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
      setConfigModalOpen(false);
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
    if (configData) await loadConfig();
  };

  const openDataResetDialog = () => {
    setSelectedClearScopes(new Set());
    setMaintenanceAcknowledged(false);
    setDataResetOpen(true);
  };

  const toggleClearScope = (scope: MaintenanceAction) => {
    setSelectedClearScopes((prev) => {
      const next = new Set(prev);
      if (next.has(scope)) next.delete(scope);
      else next.add(scope);
      return next;
    });
  };

  const runMaintenanceClear = async () => {
    if (selectedClearScopes.size === 0 || !maintenanceAcknowledged) return;
    setMaintenanceClearing(true);
    setError("");
    try {
      if (selectedClearScopes.has("messages")) {
        await clearMessages();
      }
      if (selectedClearScopes.has("memory")) {
        await clearMemory();
      }
      if (selectedClearScopes.has("workspace")) {
        await clearWorkspace();
      }
      await load();
      toast.success(t("已清理所选数据", "Cleared selected data"));
      setDataResetOpen(false);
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
  const toolCount = info?.tools?.length || 0;

  const clearScopeOptions: Record<MaintenanceAction, { label: string; desc: string }> = {
    messages: {
      label: t("对话与环境记录", "Conversation & Environment History"),
      desc: t("清空所有渠道的历史聊天与环境事件记录", "Remove stored chat and environment history"),
    },
    memory: {
      label: t("长期记忆库", "Memory"),
      desc: t("移除日记、人物关系与长期笔记文件", "Remove journals, relationships, and notes"),
    },
    workspace: {
      label: t("工作区文件", "Workspace Files"),
      desc: t("移除工作区内的全部本地文档与图片", "Remove local documents and images in workspace"),
    },
  };

  return (
    <PageShell className="agent-page">
      <PageToolbar
        title={t("设置", "Settings")}
        subtitle={t(`管理 ${displayName} 的模型、性格与外部连接。`, `Manage ${displayName}'s model, personality, and connections.`)}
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

          {/* Section 2: Personality & Instructions */}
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

          {/* Section 3: Connections & Extensions */}
          <section className="settings-card">
            <h3 className="settings-section-title">{t("连接与扩展", "Connections & Extensions")}</h3>
            <p className="settings-section-subtitle">
              {t("接入微信聊天、配对智能硬件，或启用扩展技能。", "Connect Weixin, pair smart devices, or enable skills.")}
            </p>
            <div className="agent-setting-list">
              <button type="button" className="settings-hub-link" onClick={() => navigate("/channels")}>
                <span className="agent-setting-label">
                  <MessageCircle size={16} className="text-[var(--text-muted)]" />
                  {t("微信与通道", "Weixin & Channels")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">{weixinSummary}</span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>

              <button type="button" className="settings-hub-link" onClick={() => navigate("/devices")}>
                <span className="agent-setting-label">
                  <Cpu size={16} className="text-[var(--text-muted)]" />
                  {t("智能设备", "Smart Devices")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">{devicesSummary}</span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>

              <button type="button" className="settings-hub-link" onClick={() => navigate("/skills")}>
                <span className="agent-setting-label">
                  <Puzzle size={16} className="text-[var(--text-muted)]" />
                  {t("技能扩展", "Skills")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">{skillsSummary}</span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>
            </div>
          </section>

          {/* Section 4: Data Management (Clean 2-row user lifecycle card) */}
          <section className="settings-card">
            <h3 className="settings-section-title">{t("数据管理", "Data Management")}</h3>
            <p className="settings-section-subtitle">
              {t("按需清理历史数据，或移除当前智能体。", "Clear stored history and files, or remove this Agent.")}
            </p>
            <div className="agent-setting-list">
              <button type="button" className="agent-setting-row" onClick={openDataResetDialog}>
                <span className="agent-setting-label">
                  <Eraser size={16} className="text-[var(--text-muted)]" />
                  {t("清理数据", "Clear Data")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">
                    {t("对话记录、记忆库或工作区文件", "Messages, memory, or workspace files")}
                  </span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>

              <button
                type="button"
                className="agent-setting-row agent-setting-row-danger"
                disabled={!selectedAgent}
                onClick={() => setDeleteOpen(true)}
              >
                <span className="agent-setting-label">
                  <Trash2 size={16} />
                  {t("删除此智能体", "Delete Agent")}
                </span>
                <span className="agent-setting-copy">
                  <span className="agent-setting-value">
                    {t(`永久移除「${displayName}」及其本地数据`, `Permanently remove "${displayName}" and its local data`)}
                  </span>
                </span>
                <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
              </button>
            </div>
          </section>

          {/* Section 5: Developer Options (Collapsed by default, concise single-line rows) */}
          <details
            className="advanced-disclosure-card"
            open={advancedOpen}
            onToggle={(event) => setAdvancedOpen((event.currentTarget as HTMLDetailsElement).open)}
          >
            <summary className="advanced-disclosure-summary">
              <div>
                <h3 className="settings-section-title m-0">{t("开发者选项", "Developer")}</h3>
                <p className="settings-section-subtitle m-0">
                  {t(
                    "运行日志、底层配置、接口文档与调试开关",
                    "Runtime logs, raw config, API docs, and debug controls",
                  )}
                </p>
              </div>
              <ChevronRight size={16} className="agent-setting-chevron advanced-summary-chevron" aria-hidden="true" />
            </summary>

            <div className="advanced-disclosure-body">
              <div className="agent-setting-list">
                <button type="button" className="agent-setting-row" onClick={() => setLogsModalOpen(true)}>
                  <span className="agent-setting-label">
                    <FileText size={16} className="text-[var(--text-muted)]" />
                    {t("运行日志", "Runtime Logs")}
                  </span>
                  <span className="agent-setting-copy">
                    <span className="agent-setting-value">
                      {info
                        ? t(`实时输出 · 已加载 ${toolCount} 项工具`, `Live output · ${toolCount} tools loaded`)
                        : t("查看后台实时输出", "Inspect live background output")}
                    </span>
                  </span>
                  <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
                </button>

                <button type="button" className="agent-setting-row" onClick={() => setConfigModalOpen(true)}>
                  <span className="agent-setting-label">
                    <FileCode2 size={16} className="text-[var(--text-muted)]" />
                    {t("底层配置", "Raw Config")}
                  </span>
                  <span className="agent-setting-copy">
                    <span className="agent-setting-value">config.yaml</span>
                  </span>
                  <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
                </button>

                {observabilityFeature ? (
                  <button
                    type="button"
                    className="agent-setting-row"
                    disabled={observabilityFeature.disabled}
                    onClick={() => setSetupFeature("observability")}
                  >
                    <span className="agent-setting-label">
                      <Activity size={16} className="text-[var(--text-muted)]" />
                      {t("调用链追踪", "Observability")}
                    </span>
                    <span className="agent-setting-copy">
                      <span className="agent-setting-value">Langfuse · {trBackend(observabilityFeature.status)}</span>
                    </span>
                    <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
                  </button>
                ) : null}

                <button type="button" className="agent-setting-row" onClick={openApiHelp}>
                  <span className="agent-setting-label">
                    <BookOpen size={16} className="text-[var(--text-muted)]" />
                    {t("接口与接入文档", "API & Device Docs")}
                  </span>
                  <span className="agent-setting-copy">
                    <span className="agent-setting-value">
                      {t("HTTP / WebSocket 与硬件接入说明", "HTTP, WebSocket, and hardware guides")}
                    </span>
                  </span>
                  <ChevronRight size={16} className="agent-setting-chevron" aria-hidden="true" />
                </button>

                <div className="agent-setting-row agent-setting-row-static">
                  <span className="agent-setting-label">
                    <Terminal size={16} className="text-[var(--text-muted)]" />
                    {t("聊天调试栏", "Chat Debug Bar")}
                  </span>
                  <span className="agent-setting-copy">
                    <span className="agent-setting-value">
                      {t("在输入框旁显示模拟 User ID 与环境注入", "Show User ID & Observation controls in chat")}
                    </span>
                  </span>
                  <Switch
                    checked={debugControlsEnabled}
                    ariaLabel={t("聊天调试栏", "Chat Debug Bar")}
                    onChange={setDebugControlsEnabled}
                  />
                </div>
              </div>
            </div>
          </details>
        </div>
      </div>

      {/* Modal 1: Consolidated Data Reset Dialog */}
      <ConfirmDialog
        open={dataResetOpen}
        title={t("清理数据", "Clear Data")}
        description={t("选择需要清空的数据范围（智能体的人设、模型与通道配置会保留）：", "Choose which stored data to clear (persona, model, and channel settings are kept):")}
        confirmLabel={maintenanceClearing ? t("清理中…", "Clearing…") : t("确认清理", "Clear selected")}
        confirmDisabled={maintenanceClearing || selectedClearScopes.size === 0 || !maintenanceAcknowledged}
        cancelLabel={t("取消", "Cancel")}
        onCancel={() => {
          if (maintenanceClearing) return;
          setDataResetOpen(false);
          setMaintenanceAcknowledged(false);
        }}
        onConfirm={() => void runMaintenanceClear()}
      >
        <div className="data-reset-options">
          {DATA_RESET_ORDER.map((scope) => {
            const checked = selectedClearScopes.has(scope);
            return (
              <label key={scope} className={classNames("data-reset-option", checked && "is-selected")}>
                <input
                  type="checkbox"
                  checked={checked}
                  disabled={maintenanceClearing}
                  onChange={() => toggleClearScope(scope)}
                />
                <div className="data-reset-option-copy">
                  <strong>{clearScopeOptions[scope].label}</strong>
                  <span>{clearScopeOptions[scope].desc}</span>
                </div>
              </label>
            );
          })}
        </div>
        <label className="wizard-checkbox">
          <input
            type="checkbox"
            checked={maintenanceAcknowledged}
            disabled={maintenanceClearing}
            onChange={(event) => setMaintenanceAcknowledged(event.target.checked)}
          />
          <span>{t("我了解清理后数据无法恢复", "I understand cleared data cannot be recovered")}</span>
        </label>
      </ConfirmDialog>

      {/* Modal 2: Runtime Logs Modal */}
      {logsModalOpen ? (
        <div className="modal-overlay" role="presentation" onClick={() => setLogsModalOpen(false)}>
          <div
            className="modal-card developer-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="runtime-logs-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-header">
              <div className="min-w-0">
                <h3 id="runtime-logs-title">{t("运行日志", "Runtime Logs")}</h3>
                <p className="developer-modal-subtitle">
                  {t("每 3 秒自动刷新", "Auto-refreshes every 3s")}
                  {currentAgent?.path ? ` · ${currentAgent.path}` : ""}
                </p>
              </div>
              <div className="toolbar-actions">
                <IconButton
                  type="button"
                  disabled={logsBusy}
                  onClick={() => void loadLogs()}
                  title={t("刷新日志", "Refresh logs")}
                  aria-label={t("刷新日志", "Refresh logs")}
                >
                  <RefreshCw size={15} className={classNames(logsBusy && "animate-spin")} />
                </IconButton>
                <IconButton
                  type="button"
                  onClick={() => setLogsModalOpen(false)}
                  title={t("关闭", "Close")}
                  aria-label={t("关闭", "Close")}
                >
                  <X size={16} />
                </IconButton>
              </div>
            </div>
            <div className="modal-body developer-modal-body">
              <pre className="developer-log-box">
                {logs.trim() || (logsBusy ? t("正在读取日志…", "Loading logs…") : t("暂无日志输出。", "No log output yet."))}
              </pre>
              {info?.tools?.length ? (
                <p className="developer-tools-caption">
                  <strong>{t(`已挂载工具 (${info.tools.length})：`, `Loaded tools (${info.tools.length}): `)}</strong>
                  <span>{info.tools.join(" · ")}</span>
                </p>
              ) : null}
            </div>
            <div className="modal-footer justify-end">
              <Button type="button" variant="secondary" onClick={() => setLogsModalOpen(false)}>
                {t("关闭", "Close")}
              </Button>
            </div>
          </div>
        </div>
      ) : null}

      {/* Modal 3: Raw config.yaml Editor Modal */}
      {configModalOpen ? (
        <div className="modal-overlay" role="presentation" onClick={() => void requestCloseConfigModal()}>
          <div
            className="modal-card developer-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="raw-config-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-header">
              <div className="min-w-0">
                <h3 id="raw-config-title">{t("底层配置 (config.yaml)", "Raw Configuration (config.yaml)")}</h3>
                <p className="developer-modal-subtitle">{configData?.path || "config.yaml"}</p>
              </div>
              <IconButton
                type="button"
                disabled={configSaving}
                onClick={() => void requestCloseConfigModal()}
                title={t("关闭", "Close")}
                aria-label={t("关闭", "Close")}
              >
                <X size={16} />
              </IconButton>
            </div>
            <div className="modal-body developer-modal-body">
              {configLoading && !configData ? (
                <p className="wizard-hint">{t("正在读取配置文件…", "Loading configuration…")}</p>
              ) : (
                <textarea
                  className="identity-editor config-modal-editor"
                  spellCheck={false}
                  value={configEditorValue}
                  disabled={configSaving}
                  onChange={(event) => setConfigEditorValue(event.target.value)}
                />
              )}
            </div>
            <div className="modal-footer">
              <Button
                type="button"
                variant="ghost"
                disabled={!dirtyConfig || configSaving}
                onClick={() => setConfigEditorValue(configData?.config || "")}
              >
                <RotateCcw size={14} />
                {t("还原", "Revert")}
              </Button>
              <div className="modal-footer-actions">
                <Button type="button" variant="secondary" disabled={configSaving} onClick={() => void requestCloseConfigModal()}>
                  {t("取消", "Cancel")}
                </Button>
                <Button type="button" variant="primary" disabled={!dirtyConfig || configSaving} onClick={() => void saveConfig()}>
                  <Save size={14} />
                  {configSaving ? t("保存中…", "Saving…") : t("保存", "Save")}
                </Button>
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {/* Modal 4: Delete Agent Confirmation */}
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
            if (configData && !dirtyConfig) void loadConfig();
          }}
        />
      ) : null}
    </PageShell>
  );
}
