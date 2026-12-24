import { useEffect, useRef, useState } from "react";
import { useAgentRuntime } from "../context/AgentRuntimeContext";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { getAgentPermissions, setAgentPermission, type AgentPermissions } from "../lib/api";
import { Switch } from "./ui";

export function AgentPermissionCard({ configVersion }: { configVersion?: number }) {
  const { t } = useLocale();
  const { runtime, refresh, pending } = useAgentRuntime();
  const toast = useToast();
  const [data, setData] = useState<AgentPermissions | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const sequence = useRef(0);

  useEffect(() => {
    const id = ++sequence.current;
    void getAgentPermissions().then(result => {
      if (id === sequence.current) {
        setData(result);
        setError("");
      }
    }).catch(err => {
      if (id === sequence.current) setError(String(err));
    });
    return () => { sequence.current++; };
  }, [runtime?.runtime_running, runtime?.needs_restart, configVersion]);

  const permission = "subconscious_tools_enabled";
  const active = data?.active?.[permission];
  const label = t("潜意识使用工具", "Tools during idle time");
  const save = async (enabled: boolean) => {
    const id = ++sequence.current;
    setSaving(true);
    setError("");
    try {
      const result = await setAgentPermission(permission, enabled);
      if (id !== sequence.current) return;
      setData(result);
      toast.success(result.active
        ? t("权限已保存，重启智能体后生效。", "Permissions saved. Restart the Agent to apply.")
        : t("权限已保存，下次启动时生效。", "Permissions saved for the next start."));
      await refresh();
    } catch (err) {
      if (id === sequence.current) setError(String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="settings-card">
      <h3 className="settings-section-title">{t("自主性与权限", "Autonomy & permissions")}</h3>
      <p className="settings-section-subtitle">
        {t("单独为当前智能体设置，保存后重启生效。", "Changes apply to this Agent on restart.")}
      </p>
      {error && <div className="error-strip" role="alert">{error}</div>}
      <div className="agent-setting-list">
        <div className="agent-setting-row agent-setting-row-static">
          <span className="agent-setting-label">{label}</span>
          <span className="agent-setting-copy" id={permission}>
            <span className="agent-setting-value">{t("无人交互时也能使用日常工具，包括运行命令、创建定时任务和操作已配对设备。本机命令以运行账户的权限执行，可读写工作区外的文件。", "Idle turns can run commands, schedule tasks and use paired devices. Local commands use host account permissions and can modify files outside the workspace.")}</span>
            {active !== undefined && active !== data?.saved[permission] && (
              <span className="agent-setting-hint">
                {active ? t("当前仍开启，重启后关闭", "Still on until restart") : t("当前仍关闭，重启后开启", "Still off until restart")}
              </span>
            )}
          </span>
          <Switch checked={data?.saved[permission] ?? false} ariaLabel={label} ariaDescribedBy={permission}
            disabled={!data || saving || !!pending} onChange={value => void save(value)} />
        </div>
      </div>
      {data && !data.wake_enabled && (
        <p className="agent-setting-value mt-2">{t("配置中已关闭潜意识唤醒。", "Idle wakes are disabled in the configuration.")}</p>
      )}
      {!!data?.activity.length && (
        <details className="agent-setting-value mt-3">
          <summary className="cursor-pointer">{t("最近的潜意识工具调用", "Recent idle tool calls")}</summary>
          {data.activity.map(item => (
            <p className="mt-2" key={item.turn_id}>
              {new Date(item.ts).toLocaleString()} · {item.tools.map(tool =>
                tool.name + (tool.state === "returned" ? "" : t("（结果未知）", " (unknown result)"))).join(", ")}
              {item.outcome === "interrupted" && t(" · 已中断", " · Interrupted")}
              {item.outcome === "failed" && t(" · 本轮失败", " · Turn failed")}
            </p>
          ))}
        </details>
      )}
    </section>
  );
}
