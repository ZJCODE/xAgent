import { Check, Copy, Laptop, Server, TriangleAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";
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
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const remaining = Math.max(0, Math.ceil((Date.parse(pairing.expires_at) - now) / 1000));
  const command = installCommand(address, pairing.pairing_code, id);
  return <div className="device-pairing">
    <strong>{mac
      ? <><Laptop size={16} /> Mac · Apple Silicon / Intel · {t("登录后自动启动", "Starts at login")}</>
      : <><Server size={16} /> Linux · x86_64 / ARM64 · systemd 247+</>}</strong>
    <label className="wizard-field">
      <span>{t("目标设备可访问的 Agent 地址", "Agent URL reachable from the device")}</span>
      <input value={address} onChange={e => setAddress(e.target.value)} placeholder="wss://agent.example.com" />
    </label>
    <DeviceAddressHint />
    <div className="node-access-warning" role="alert">
      <TriangleAlert size={16} aria-hidden />
      {mac
        ? t("配对后，所有智能体用户都能以当前 Mac 账户执行任意命令、回传文件，并访问凭证和内网。仅在可信环境中配对。", "All Agent users can run commands as your Mac account, return files and access credentials and your network. Pair only in trusted environments.")
        : t("配对后，所有智能体用户都能以服务账户执行任意命令、回传文件，并访问凭证和内网。仅在可信环境中配对。", "All Agent users can run commands as the service account, return files and access its credentials and network. Pair only in trusted environments.")}
    </div>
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
  const { t } = useLocale();
  if (metadata?.kind !== "linux-node" && metadata?.kind !== "mac-node") return null;
  const metrics = metadata.metrics as Record<string, unknown> | undefined;
  const labels = [metadata.kind === "mac-node" ? "Mac" : "Linux", metadata.arch].filter(v => typeof v === "string");
  if (typeof metadata.version === "string") labels.push("v" + metadata.version);
  const add = (key: string, label: string, unit = "") => {
    const value = metrics?.[key];
    if (typeof value === "number") labels.push(label + value + unit);
  };
  add("cpus", "", " CPU");
  add("load", t("1 分钟负载 ", "1m load "));
  add("memory_pct", t("内存 ", "RAM "), "%");
  add("disk_pct", t("磁盘 ", "Disk "), "%");
  return <p className="node-metrics">{labels.map((label, i) => <span key={i}>{label}</span>)}</p>;
}

export function NodeCommands({ kind }: { kind: "mac-node" | "linux-node" }) {
  const toast = useToast();
  const { t } = useLocale();
  const [copied, setCopied] = useState("");
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(""), 1800);
    return () => clearTimeout(timer);
  }, [copied]);

  const base = kind === "mac-node" ? "~/.local/bin/xagent-node" : "sudo xagent-node";
  const action = (name: "update" | "doctor", label: string, hint: string) => (
    <Button
      type="button"
      variant="ghost"
      aria-label={hint}
      title={hint}
      data-copied={copied === name}
      onClick={async () => {
        if (await copyText(`${base} ${name}`)) {
          setCopied(name);
        } else {
          setCopied("");
          toast.error(t("复制失败", "Copy failed"));
        }
      }}
    >
      {label}
      {copied === name ? <Check size={13} aria-hidden /> : <Copy size={13} aria-hidden />}
      <span className="sr-only" role="status">{copied === name ? t("已复制", "Copied") : ""}</span>
    </Button>
  );
  return (
    <div className="node-commands" role="group" aria-label={t("复制终端命令", "Copy terminal commands")}>
      {action("update", t("升级命令", "Update"), t("复制升级命令", "Copy update command"))}
      {action("doctor", t("诊断命令", "Diagnose"), t("复制诊断命令", "Copy diagnostic command"))}
    </div>
  );
}
