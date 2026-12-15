import { Copy, Laptop, Server } from "lucide-react";
import { useEffect, useState } from "react";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { copyText } from "../lib/clipboard";
import { installCommand } from "../lib/computerNode";
import type { DevicePairing, DeviceStatus } from "../types";
import { Button } from "./ui";

export function ComputerNodeSetup({ status, pairing, id, cancel }: {
  status: DeviceStatus; pairing: DevicePairing; id: string; cancel: () => void;
}) {
  const { t } = useLocale();
  const toast = useToast();
  const mac = id.startsWith("mac-");
  const [address, setAddress] = useState(status.api_url);
  const [mode, setMode] = useState("observer");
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
    <p className="wizard-hint">{t("远程请使用 WSS。127.0.0.1 仅适用于同机或已建立的 SSH 隧道。", "Use WSS remotely. Loopback requires a local Agent or an active SSH tunnel.")}</p>
    <label className="wizard-field">
      <span>{t("所有用户共享此权限", "Access shared by all users")}</span>
      <select value={mode} onChange={e => setMode(e.target.value)}>
        <option value="observer">{t("只读 · 系统资源", "Observer · system metrics")}</option>
        <option value="operator">{t("工作目录 · 查看与新建文件", "Operator · read and create workspace files")}</option>
        <option value="full">{t("执行 · 文件与 Shell 任务", "Full · files and shell jobs")}</option>
      </select>
    </label>
    {mode === "full" && <p className="error-strip">{mac
      ? t("所有用户都能以当前 Mac 账户执行任意命令，访问该账户能读取的文件、凭证和内网。仅在可信环境中启用。", "All users can run commands as your Mac account and access its files, credentials and network. Use only in trusted environments.")
      : t("所有用户均可用服务账户执行任意命令，访问其凭证及内网。仅在可信环境中启用。", "All users can run arbitrary commands as the service account and access its credentials and network. Use only in trusted environments.")}</p>}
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
  </div>;
}

export function ComputerNodeInfo({ metadata }: { metadata?: Record<string, unknown> }) {
  const { t } = useLocale();
  if (metadata?.kind !== "linux-node" && metadata?.kind !== "mac-node") return null;
  const metrics = metadata.metrics as Record<string, unknown> | undefined;
  const labels = [metadata.kind === "mac-node" ? "Mac" : "Linux", metadata.arch, metadata.mode].filter(v => typeof v === "string");
  const add = (key: string, label: string, unit = "") => {
    const value = metrics?.[key];
    if (typeof value === "number") labels.push(label + value + unit);
  };
  add("cpus", "", " CPU");
  add("load", t("1 分钟负载 ", "1m load "));
  add("memory_pct", t("内存 ", "RAM "), "%");
  add("disk_pct", t("磁盘 ", "Disk "), "%");
  return <p>{labels.join(" · ")}</p>;
}
