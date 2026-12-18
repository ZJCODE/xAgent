import { Check, Copy, Eye, FolderOpen, Laptop, Server, Terminal, TriangleAlert, Users } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { copyText } from "../lib/clipboard";
import { installCommand } from "../lib/computerNode";
import type { DevicePairing, DeviceStatus } from "../types";
import { Button, IconButton } from "./ui";
import { DeviceAddressHint } from "./DeviceAddressHint";

export function NodeUninstall({ mac }: { mac: boolean }) {
  const { t } = useLocale();
  const toast = useToast();
  const command = mac ? "~/.local/bin/xagent-node uninstall" : "sudo xagent-node uninstall";
  return <div className="node-uninstall">
    <span>{t("卸载命令", "Uninstall")}</span>
    <code>{command}</code>
    <IconButton type="button" title={t("复制卸载命令", "Copy uninstall command")} onClick={async () => {
      if (await copyText(command)) toast.success(t("卸载命令已复制", "Uninstall command copied"));
      else toast.info(t("请手动复制命令", "Copy the command manually"));
    }}><Copy size={14} /></IconButton>
  </div>;
}

export function ComputerNodeSetup({ status, pairing, id, cancel }: {
  status: DeviceStatus; pairing: DevicePairing; id: string; cancel: () => void;
}) {
  const { t } = useLocale();
  const toast = useToast();
  const mac = id.startsWith("mac-");
  const [address, setAddress] = useState(status.api_url);
  const lastDefaultAddress = useRef(status.api_url);
  useEffect(() => {
    if (status.api_url !== lastDefaultAddress.current) {
      setAddress((current) => (current === lastDefaultAddress.current ? status.api_url : current));
      lastDefaultAddress.current = status.api_url;
    }
  }, [status.api_url]);
  const group = useId();
  const [mode, setMode] = useState("observer");
  const permissions = [
    { value: "observer", icon: Eye, label: t("系统只读", "View metrics"),
      detail: t("仅查看负载、内存和磁盘用量", "Check system load, memory and disk usage.") },
    { value: "operator", icon: FolderOpen, label: t("工作目录", "Workspace"),
      detail: t("仅可在工作目录内列出、读取和新建文件", "List, read and create workspace files only.") },
    { value: "full", icon: Terminal, label: mac ? t("Shell 与桌面", "Shell & desktop") : t("Shell 执行", "Shell access"),
      detail: t("可运行任意命令，超过 2 秒自动转入后台", "Run arbitrary commands. After 2 seconds they continue in the background.") },
  ];
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const remaining = Math.max(0, Math.ceil((Date.parse(pairing.expires_at) - now) / 1000));
  const command = installCommand(address, pairing.pairing_code, id, mode);
  return <div className="device-pairing">
    <strong>{mac
      ? <><Laptop size={16} /> Mac · Apple Silicon / Intel · {t("登录后自动启动", "Starts at login")}</>
      : <><Server size={16} /> Linux · x86_64 / ARM64 · systemd 247+</>}</strong>
    <label className="wizard-field">
      <span>{t("目标设备可访问的 Agent 地址", "Agent URL reachable from the device")}</span>
      <input value={address} onChange={e => setAddress(e.target.value)} placeholder="wss://agent.example.com" />
    </label>
    <DeviceAddressHint />
    <fieldset className="node-access">
      <legend>
        {t("设备权限", "Device permissions")}
        <span><Users size={14} aria-hidden />{t("所有用户共享", "Shared by all users")}</span>
      </legend>
      <div className="node-access-options">
        {permissions.map(({ value, icon: Icon, label, detail }) => (
          <label className="node-access-option" key={value} data-mode={value}>
            <input type="radio" name={group} value={value} checked={mode === value}
              onChange={() => setMode(value)} className="sr-only" />
            <Icon size={17} aria-hidden />
            <strong>{label}</strong>
            <span className="node-access-check" aria-hidden><Check size={12} strokeWidth={3} /></span>
            <small>{detail}</small>
          </label>
        ))}
      </div>
      {mode === "full" && (
        <div className="node-access-warning" role="alert">
          <TriangleAlert size={16} aria-hidden />
          {mac
            ? t("所有用户都能以当前 Mac 账户执行命令，访问该账户可读取的文件、凭证和内网。在 Mac 终端输入 ALLOW 后，所有用户都能持续截取和操作前台窗口，无需再次确认。输入 ALLOW DISPLAY 还会允许截取整个主屏幕。截图会发送至工作区和模型。仅在可信环境中启用。", "All users can run commands as your Mac account and access its files, credentials and network. Typing ALLOW in Terminal grants all users ongoing frontmost window capture and control without further prompts. ALLOW DISPLAY also permits read-only capture of the entire main display. Screenshots go to the workspace and model. Use only in trusted environments.")
            : t("所有用户都能以服务账户执行命令，访问其凭证和内网。仅在可信环境中启用。", "All users can run commands as the service account and access its credentials and network. Use only in trusted environments.")}
        </div>
      )}
    </fieldset>
    {command ? <>
      <p className="wizard-hint">{mac
        ? t("在目标 Mac 的终端运行一次，无需 sudo。命令含一次性配对码，请勿分享。", "Run once in Terminal on your Mac without sudo. Keep the one-time pairing command private.")
        : t("在服务器上执行一次，需要 curl 和 root 或 sudo。命令含一次性配对码，请勿分享。", "Run once on the server with curl and root or sudo. Keep this one-time pairing command private.")}</p>
      <input className="node-command" readOnly value={command} onFocus={e => e.target.select()} />
    </> : <p className="error-strip">{t("请填写 wss:// 地址或本机 ws:// 地址。", "Enter a wss:// or loopback ws:// URL.")}</p>}
    <div className="toolbar-actions">
      <Button variant="primary" disabled={!command || !remaining} onClick={async () => {
        if (await copyText(command)) toast.success(t("安装命令已复制", "Install command copied"));
        else toast.info(t("请手动复制命令", "Copy the command manually"));
      }}><Copy size={14} /> {t("复制安装命令", "Copy install command")}</Button>
      <Button variant="ghost" onClick={cancel}>{t("取消配对", "Cancel")}</Button>
      <span className="wizard-hint">{t("等待上线", "Waiting for node")} · {Math.floor(remaining / 60)}:{String(remaining % 60).padStart(2, "0")}</span>
    </div>
    <NodeUninstall mac={mac} />
  </div>;
}

export function ComputerNodeInfo({ metadata }: { metadata?: Record<string, unknown> }) {
  const toast = useToast();
  const { t } = useLocale();
  if (metadata?.kind !== "linux-node" && metadata?.kind !== "mac-node") return null;
  const metrics = metadata.metrics as Record<string, unknown> | undefined;
  const labels = [metadata.kind === "mac-node" ? "Mac" : "Linux", metadata.arch, metadata.mode].filter(v => typeof v === "string");
  if (typeof metadata.version === "string") labels.push("v" + metadata.version);
  const add = (key: string, label: string, unit = "") => {
    const value = metrics?.[key];
    if (typeof value === "number") labels.push(label + value + unit);
  };
  add("cpus", "", " CPU");
  add("load", t("1 分钟负载 ", "1m load "));
  add("memory_pct", t("内存 ", "RAM "), "%");
  add("disk_pct", t("磁盘 ", "Disk "), "%");
  const desktop = metadata.kind === "mac-node" && metadata.mode === "full"
    ? metadata.desktop as Record<string, unknown> | undefined : undefined;
  if (desktop) {
    if (desktop.enabled === false) {
      labels.push(t("桌面未授权，在 Mac 运行 ~/.local/bin/xagent-node mode full", "Desktop disabled. Run ~/.local/bin/xagent-node mode full on the Mac"));
    } else if (desktop.supported === false) {
      labels.push(t("桌面控制需要 macOS 14 或更高版本", "Desktop requires macOS 14 or newer"));
    } else {
      if (desktop.accessibility === false) labels.push(t("需开启辅助功能", "Accessibility required"));
      if (desktop.screen_recording === false) labels.push(t("需开启屏幕录制", "Screen Recording required"));
      if (desktop.accessibility === true && desktop.screen_recording === true) labels.push(t("桌面权限已开启", "Desktop permissions granted"));
    }
  }
  const command = metadata.kind === "mac-node" ? "~/.local/bin/xagent-node" : "sudo xagent-node";
  const copy = async (command: string) => {
    if (await copyText(command)) toast.success(t("已复制，请在目标设备终端执行", "Copied. Run in the device terminal."));
    else toast.error(t("复制失败", "Copy failed"));
  };
  return <>
    <p>{labels.join(" · ")}</p>
    {desktop?.screen_recording === true && desktop.accessibility === false &&
      <p>{t("当前只能截图，授权辅助功能后可操作", "View only. Enable Accessibility for input.")}</p>}
    <div className="toolbar-actions">
      <Button variant="ghost" onClick={() => copy(command + " update")}><Copy size={14} />{t("复制升级命令", "Copy update command")}</Button>
      <Button variant="ghost" onClick={() => copy(command + " doctor")}><Copy size={14} />{t("复制诊断命令", "Copy doctor command")}</Button>
    </div>
  </>;
}
