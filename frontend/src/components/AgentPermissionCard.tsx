import { useEffect, useRef, useState } from "react";
import { useAgentRuntime } from "../context/AgentRuntimeContext";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { getAgentPermissions, setAgentPermission, type AgentPermission, type AgentPermissions } from "../lib/api";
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

  const save = async (permission: AgentPermission, enabled: boolean) => {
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

  function row(key: AgentPermission, label: string, hint: string) {
    const active = data?.active?.[key];
    return (
      <div className="agent-setting-row agent-setting-row-static">
        <span className="agent-setting-label">{label}</span>
        <span className="agent-setting-copy" id={key}>
          <span className="agent-setting-value">{hint}</span>
          {active !== undefined && active !== data?.saved[key] && (
            <span className="agent-setting-hint">
              {active ? t("当前仍开启，重启后关闭", "Still on until restart") : t("当前仍关闭，重启后开启", "Still off until restart")}
            </span>
          )}
        </span>
        <Switch checked={data?.saved[key] ?? false} ariaLabel={label} ariaDescribedBy={key}
          disabled={!data || saving || !!pending} onChange={value => void save(key, value)} />
      </div>
    );
  }

  return (
    <section className="settings-card">
      <h3 className="settings-section-title">{t("自主性与权限", "Autonomy & permissions")}</h3>
      <p className="settings-section-subtitle">
        {t("单独为当前智能体设置，保存后重启生效。", "Changes apply to this Agent on restart.")}
      </p>
      {error && <div className="error-strip" role="alert">{error}</div>}
      <div className="agent-setting-list">
        {row("subconscious_tools_enabled", t("潜意识使用工具", "Tools during idle time"),
          t("无人交互时也能使用日常工具，包括运行命令、创建定时任务和操作已配对设备。", "Allow idle turns to run commands, schedule tasks and use paired devices."))}
        {row("allow_outside_workspace", t("允许访问外部文件", "External file access"),
          t("开启后，本机命令可按运行账户的权限读写工作区和技能目录以外的文件。已配对设备的权限单独管理。", "Local commands can use host account permissions to read and write files outside the workspace and skills directory. Paired devices have separate permissions."))}
      </div>
      <div className="agent-setting-value mt-2" aria-live="polite">
        {data?.shell === "sandbox" && t("本机命令可联网，可读写当前智能体的工作区和技能目录。", "Local commands have network access and can read and write this Agent’s workspace and skills.")}
        {data?.shell === "host" && t("当前本机命令使用系统账户权限。", "Local commands currently use host account permissions.")}
        {data?.shell === "unavailable" && t("无法建立工作区沙箱，本机命令已禁用。请检查 macOS sandbox-exec 或 Linux Bubblewrap。", "Local commands disabled. Check macOS sandbox-exec or Linux Bubblewrap.")}
        {data && !data.wake_enabled && <p>{t("配置中已关闭潜意识唤醒。", "Idle wakes are disabled in the configuration.")}</p>}
        {data?.saved.allow_outside_workspace && data.saved.subconscious_tools_enabled && (
          <p className="error-strip mt-2">{t("两项同时开启时，智能体可在无人值守时修改工作区外的文件。", "With both settings on, the Agent can modify files outside the workspace unattended.")}</p>
        )}
      </div>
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
