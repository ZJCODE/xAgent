import { BookOpen, Copy, Mic, Play, Plus, Plug, RefreshCw, Trash2 } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useAgentRuntime } from "../context/AgentRuntimeContext";
import { useAgentSession } from "../context/AgentSessionContext";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import {
  cancelDevicePairing,
  connectChannel,
  createDevicePairing,
  createReusableDevicePairing,
  disableReusableDevicePairing,
  getDevices,
  removeDevice,
} from "../lib/api";
import type { DeviceInfo, DevicePairing, DeviceStatus } from "../types";
import { Button, IconButton, Panel, PanelHeader, StatusBadge } from "./ui";
import { ConfirmDialog } from "./ConfirmDialog";
import { DeviceConnectionHelp } from "./DeviceConnectionHelp";
import { copyText } from "../lib/clipboard";
import { DeviceDetailsForm } from "./DeviceDetailsForm";

export interface DevicePanelProps {
  standalone?: boolean;
  onOpenHelp?: () => void;
  onApiUrlChange?: (apiUrl: string) => void;
  registerRefresh?: (fn: () => Promise<void>) => void;
}

export function DevicePanel({
  standalone = false,
  onOpenHelp,
  onApiUrlChange,
  registerRefresh,
}: DevicePanelProps = {}) {
  const { agents, selectedAgent } = useAgentSession();
  const { t } = useLocale();
  const toast = useToast();
  const { runAction, refresh: refreshRuntime } = useAgentRuntime();
  const [helpOpen, setHelpOpen] = useState(false);
  const [status, setStatus] = useState<DeviceStatus | null>(null);
  const [pairing, setPairing] = useState<DevicePairing | null>(null);
  const [reusableCode, setReusableCode] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [removingDevice, setRemovingDevice] = useState<DeviceInfo | null>(null);
  const previousIds = useRef<string[]>([]);
  const reusableTitleId = useId();
  const reusableCodeId = useId();

  const load = useCallback(async () => {
    const data = await getDevices();
    setStatus(data);
    if (!data.reusable_pairing_enabled) setReusableCode(null);
    if (data.api_url && onApiUrlChange) {
      onApiUrlChange(data.api_url);
    }
    return data;
  }, [onApiUrlChange]);

  const act = useCallback(async (operation: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await operation();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    if (!registerRefresh) return;
    registerRefresh(async () => {
      await act(async () => {
        await load();
      });
    });
  }, [act, load, registerRefresh]);

  useEffect(() => {
    setStatus(null);
    setPairing(null);
    setReusableCode(null);
    setError("");
    setHelpOpen(false);
    setEditingId(null);
    setRemovingDevice(null);
    void load().catch((err) => setError(String(err.message || err)));
    const interval = window.setInterval(() => {
      void load().catch(() => {});
    }, 5000);
    return () => window.clearInterval(interval);
  }, [load, selectedAgent]);

  useEffect(() => {
    if (!pairing) return;
    const interval = window.setInterval(() => {
      if (Date.now() >= Date.parse(pairing.expires_at)) {
        setPairing(null);
        toast.info(t("配对码已过期，点击「添加设备」可重新生成。", "Pairing code expired."));
        return;
      }
      void load()
        .then((data) => {
          if (data.devices.some((device) => !previousIds.current.includes(device.device_id))) {
            setPairing(null);
            toast.success(t("设备配对成功！后续将自动重连。", "Device paired successfully."));
          } else if (!data.api_available) {
            setPairing(null);
          }
        })
        .catch((err) => setError(String(err.message || err)));
    }, 2000);
    return () => window.clearInterval(interval);
  }, [load, pairing, t, toast]);

  const openHelp = () => {
    if (onOpenHelp) onOpenHelp();
    else setHelpOpen(true);
  };

  return (
    <Panel className="device-panel">
      {!standalone ? (
        <PanelHeader
          title={t("智能硬件设备", "Devices")}
          meta={t("一次配对，自动重连。", "Pair once. Reconnect automatically.")}
          actions={
            <div className="toolbar-actions">
              <Button type="button" variant="ghost" onClick={openHelp}>
                <BookOpen size={15} /> {t("接入指南", "Guide")}
              </Button>
              <IconButton
                title={t("刷新设备", "Refresh")}
                disabled={busy}
                onClick={() => void act(async () => { await load(); })}
              >
                <RefreshCw size={16} />
              </IconButton>
            </div>
          }
        />
      ) : null}

      <div className="device-panel-body">
        {error ? <div className="error-strip">{error}</div> : null}

        {!status ? (
          <p className="wizard-hint">{t("正在读取设备列表…", "Loading devices…")}</p>
        ) : (
          <>
            {!status.runtime_available ? (
              <div className="device-readiness-banner">
                <p className="wizard-hint">
                  {t("请先唤醒智能体以配对或移除设备。", "Wake your Agent to pair or remove devices.")}
                </p>
                <Button
                  type="button"
                  variant="primary"
                  disabled={busy}
                  onClick={() =>
                    void act(async () => {
                      if (!(await runAction("start"))) throw new Error(t("唤醒失败，请重试。", "Unable to wake the Agent. Please retry."));
                      await load();
                      toast.success(t("智能体已唤醒", "Agent awake"));
                    })
                  }
                >
                  <Play size={13} /> {t("唤醒智能体", "Wake Agent")}
                </Button>
              </div>
            ) : null}

            {status.runtime_available && !status.api_available ? (
              <div className="device-readiness-banner">
                <p className="wizard-hint">
                  {t("请开启本地连接服务后再添加设备。", "Connect the local API service before adding a device.")}
                </p>
                <Button
                  type="button"
                  variant="secondary"
                  disabled={busy}
                  onClick={() =>
                    void act(async () => {
                      await connectChannel("api");
                      await refreshRuntime();
                      await load();
                      toast.success(t("本地服务已连接", "Service connected"));
                    })
                  }
                >
                  <Plug size={13} /> {t("开启连接", "Connect")}
                </Button>
              </div>
            ) : null}

            <div className="device-add-row">
              <Button
                variant="primary"
                disabled={busy || !status.api_available}
                onClick={() =>
                  void act(async () => {
                    previousIds.current = status.devices.map((device) => device.device_id);
                    setPairing(await createDevicePairing());
                  })
                }
              >
                <Plus size={15} /> {t("添加新设备", "Add device")}
              </Button>
              <span className="wizard-hint">
                {t("每次生成的单次配对码有效期 5 分钟，可用于音箱、传感器或执行设备。", "Generates a 5-minute one-time pairing code.")}
              </span>
            </div>

            {pairing ? (
              <div className="device-pairing">
                <p className="m-0 font-medium">
                  {t("请在硬件设备上填入以下连接地址与配对码：", "Enter this Agent address and pairing code on your device:")}
                </p>
                <label className="wizard-field">
                  <span>{t("连接地址", "Agent address")}</span>
                  <input readOnly value={status.api_url} />
                </label>
                <label className="wizard-field">
                  <span>{t("一次性配对码", "Pairing code")}</span>
                  <input readOnly value={pairing.pairing_code} />
                </label>
                <div className="toolbar-actions">
                  <Button
                    variant="primary"
                    onClick={() =>
                      void act(async () => {
                        if (!(await copyText(pairing.pairing_code))) {
                          throw new Error(t("复制失败，请手动选中复制。", "Copy failed. Copy manually."));
                        }
                        toast.success(t("配对码已复制", "Pairing code copied"));
                      })
                    }
                  >
                    <Copy size={14} /> {t("复制配对码", "Copy code")}
                  </Button>
                  <Button
                    variant="ghost"
                    disabled={busy}
                    onClick={() =>
                      void act(async () => {
                        await cancelDevicePairing();
                        setPairing(null);
                      })
                    }
                  >
                    {t("取消配对", "Cancel")}
                  </Button>
                </div>
              </div>
            ) : null}

            <div className="device-list">
              {!status.devices.length ? (
                <p className="wizard-hint">{t("暂未配对任何智能设备。", "No paired devices yet.")}</p>
              ) : null}
              {status.devices.map((device) => (
                <div className="device-list-item" key={`${selectedAgent}:${device.device_id}`}>
                  <div className="device-list-row">
                    <div>
                      <strong>{device.name || device.device_id}</strong>
                      <p>
                        {device.device_id}
                        {device.location ? ` · ${device.location}` : ""}
                      </p>
                      {device.description ? <p className="device-description">{device.description}</p> : null}
                      {device.capabilities?.length ? (
                        <p>{device.capabilities.map((cap) => cap.name).join(", ")}</p>
                      ) : null}
                    </div>
                    <div className="device-badges">
                      {device.voice_online ? (
                        <StatusBadge tone="info">
                          <Mic size={12} /> {t("语音在线", "Voice")}
                        </StatusBadge>
                      ) : null}
                      <StatusBadge tone={device.online ? "good" : "muted"}>
                        {device.online ? t("在线", "Online") : t("离线", "Offline")}
                      </StatusBadge>
                    </div>
                    <Button
                      variant="secondary"
                      disabled={busy || editingId !== null}
                      onClick={() => {
                        setError("");
                        setEditingId(device.device_id);
                      }}
                    >
                      {t("编辑备注", "Edit")}
                    </Button>
                    <Button
                      variant="danger"
                      disabled={busy || editingId !== null || !status.runtime_available}
                      onClick={() => setRemovingDevice(device)}
                    >
                      <Trash2 size={14} />
                      {t("移除", "Remove")}
                    </Button>
                  </div>
                  {editingId === device.device_id ? (
                    <DeviceDetailsForm
                      device={device}
                      onCancel={() => setEditingId(null)}
                      onSaved={async () => {
                        await load();
                        setEditingId(null);
                        toast.success(t("设备信息已保存", "Device details saved"));
                      }}
                    />
                  ) : null}
                </div>
              ))}
            </div>

            <details className="task-advanced-details mt-2">
              <summary id={reusableTitleId}>
                {t("高级：多设备长期通用配对码", "Advanced: Reusable multi-device pairing code")} (
                {status.reusable_pairing_enabled ? t("已开启", "Enabled") : t("未开启", "Disabled")})
              </summary>
              <div className="device-reusable-header mt-2">
                <div className="device-reusable-copy">
                  <p>
                    {typeof status.reusable_pairing_enabled === "boolean"
                      ? t("持有此配对码的设备均可自动接入，直到你重置或关闭。", "Anyone with the code can add devices until reset or disabled.")
                      : t("重启智能体后可启用长期配对码。", "Restart the Agent to use reusable pairing.")}
                  </p>
                </div>
                <div className="toolbar-actions">
                  <Button
                    disabled={busy || !status.api_available || typeof status.reusable_pairing_enabled !== "boolean"}
                    onClick={() =>
                      void act(async () => {
                        const result = await createReusableDevicePairing();
                        setReusableCode(result.pairing_code);
                        setStatus((current) => (current ? { ...current, reusable_pairing_enabled: true } : current));
                      })
                    }
                  >
                    {status.reusable_pairing_enabled ? <RefreshCw size={14} /> : <Plus size={14} />}
                    {status.reusable_pairing_enabled ? t("重置配对码", "Reset code") : t("启用长期配对码", "Enable")}
                  </Button>
                  {status.reusable_pairing_enabled ? (
                    <Button
                      variant="ghost"
                      disabled={busy || !status.runtime_available}
                      onClick={() =>
                        void act(async () => {
                          await disableReusableDevicePairing();
                          setReusableCode(null);
                          setStatus((current) => (current ? { ...current, reusable_pairing_enabled: false } : current));
                          toast.info(t("已关闭长期配对码", "Reusable pairing disabled"));
                        })
                      }
                    >
                      {t("关闭", "Disable")}
                    </Button>
                  ) : null}
                </div>
              </div>
              {reusableCode ? (
                <div className="device-reusable-credentials">
                  <label className="wizard-field">
                    <span>{t("连接地址", "Agent address")}</span>
                    <input readOnly value={status.api_url} />
                  </label>
                  <div className="wizard-field">
                    <label htmlFor={reusableCodeId}>{t("长期配对码", "Reusable code")}</label>
                    <div className="device-code-input">
                      <input id={reusableCodeId} readOnly value={reusableCode} spellCheck={false} />
                      <IconButton
                        title={t("复制配对码", "Copy")}
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            if (!(await copyText(reusableCode))) {
                              throw new Error(t("复制失败，请手动复制。", "Copy failed."));
                            }
                            toast.success(t("长期配对码已复制", "Copied"));
                          })
                        }
                      >
                        <Copy size={15} />
                      </IconButton>
                    </div>
                  </div>
                  <p>{t("请妥善保存此配对码，仅在生成时展示一次。", "Save this code now. It is only shown when generated.")}</p>
                </div>
              ) : null}
            </details>
          </>
        )}
      </div>

      <ConfirmDialog
        open={Boolean(removingDevice)}
        title={t(`移除设备「${removingDevice?.name || removingDevice?.device_id || ""}」？`, `Remove "${removingDevice?.name || removingDevice?.device_id || ""}"?`)}
        description={t("移除后该设备将立即断开连接，需重新生成配对码才能再次接入。", "The device will disconnect immediately and will need a new pairing code to reconnect.")}
        confirmLabel={t("确认移除", "Remove device")}
        cancelLabel={t("取消", "Cancel")}
        onCancel={() => setRemovingDevice(null)}
        onConfirm={() => {
          const target = removingDevice;
          setRemovingDevice(null);
          if (!target) return;
          void act(async () => {
            await removeDevice(target.device_id);
            await load();
            toast.success(t("设备已移除", "Device removed"));
          });
        }}
      />

      {!onOpenHelp ? (
        <DeviceConnectionHelp
          open={helpOpen}
          currentAgent={selectedAgent}
          apiUrl={status?.api_url || agents.find((agent) => agent.name === selectedAgent)?.api_url || ""}
          onClose={() => setHelpOpen(false)}
        />
      ) : null}
    </Panel>
  );
}
