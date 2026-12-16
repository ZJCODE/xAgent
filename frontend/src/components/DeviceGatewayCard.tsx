import { Activity, CheckCircle2, Globe, Pencil, TriangleAlert } from "lucide-react";
import { useCallback, useEffect, useId, useState } from "react";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import {
  checkDeviceGatewayUrl,
  getDeviceGatewaySettings,
  updateDeviceGatewayUrl,
} from "../lib/api";
import type { DeviceGatewayCheckResult, DeviceGatewaySettings } from "../types";
import { Button, StatusBadge } from "./ui";

export interface DeviceGatewayCardProps {
  selectedAgent: string;
  onUpdated: () => Promise<unknown>;
}

function formatCheckMessage(
  result: DeviceGatewayCheckResult,
  listen: string,
  t: (zh: string, en: string) => string,
): string {
  switch (result.code) {
    case "ok":
      return t("Device Gateway 连通正常（/api/ready 已就绪）。", "Device Gateway is reachable (/api/ready OK).");
    case "wrong_target_web":
      return t(
        `该域名当前指向了 Web UI，而非 Device Gateway。请将反代转发到 ${listen}。`,
        `This URL points to the Web Client instead of Device Gateway. Forward it to ${listen}.`,
      );
    case "http_to_https_redirect":
      return t("检测到 http:// 重定向至 https://，请改填 https:// 地址。", "Redirected from http:// to https://. Use the https:// URL instead.");
    case "auth_redirect":
      return t(
        "收到重定向响应（疑似开启了浏览器登录保护 / Access / SSO）。设备域名需放行 Bearer Token 直连，不能套浏览器登录页。",
        "Received a redirect instead of /api/ready. Disable interactive browser login (e.g. Access/SSO) on the device domain.",
      );
    case "auth_blocked":
      return t(
        `请求被反代或 WAF 拦截（HTTP ${result.status_code ?? ""}）。请确认设备域名允许设备直接连接。`,
        `Blocked by proxy authentication or WAF (HTTP ${result.status_code ?? ""}). Allow direct device traffic on this domain.`,
      );
    case "bad_gateway":
      return t(
        `反代返回 HTTP ${result.status_code ?? ""}，上游未响应。请确认反代目标指向 ${listen} 且服务运行中。`,
        `Reverse proxy returned HTTP ${result.status_code ?? ""}. Check that it forwards to ${listen}.`,
      );
    case "timeout":
      return t("检测超时，请检查域名 DNS 解析、证书或反代链路。", "Connection timed out. Check DNS, TLS, and reverse proxy reachability.");
    case "unreachable":
      return t(`无法连接到 ${result.probe_url}，请检查域名和反代配置。`, `Unable to reach ${result.probe_url}. Check DNS and reverse proxy configuration.`);
    default:
      return result.detail || t("未检测到有效的 Device Gateway 响应。", "Unexpected response from /api/ready.");
  }
}

export function DeviceGatewayCard({ selectedAgent, onUpdated }: DeviceGatewayCardProps) {
  const { t } = useLocale();
  const toast = useToast();
  const inputId = useId();
  const [settings, setSettings] = useState<DeviceGatewaySettings | null>(null);
  const [editing, setEditing] = useState(false);
  const [draftUrl, setDraftUrl] = useState("");
  const [saving, setSaving] = useState(false);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState("");
  const [checkResult, setCheckResult] = useState<DeviceGatewayCheckResult | null>(null);

  const loadSettings = useCallback(async () => {
    try {
      const data = await getDeviceGatewaySettings();
      setSettings(data);
      setDraftUrl(data.device_url);
    } catch {
      // Host-level gateway endpoint may be unavailable in older setups; keep panel non-blocking.
      setSettings(null);
    }
  }, []);

  useEffect(() => {
    void loadSettings();
  }, [loadSettings]);

  if (!settings) return null;

  const configured = Boolean(settings.device_url);
  const busy = saving || checking;
  const listen = settings.device_gateway_listen || "127.0.0.1:1416";
  const currentInput = editing ? draftUrl : settings.device_url;

  const runCheck = async (targetUrl?: string) => {
    const candidate = (targetUrl ?? currentInput).trim();
    if (!candidate) {
      setError(t("请先填写公网设备域名（例如 https://device.example.com）。", "Enter a public device URL first (e.g. https://device.example.com)."));
      return;
    }
    setChecking(true);
    setError("");
    setCheckResult(null);
    try {
      const result = await checkDeviceGatewayUrl(candidate);
      setCheckResult(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setChecking(false);
    }
  };

  const saveUrl = async (nextUrl: string) => {
    setSaving(true);
    setError("");
    try {
      const updated = await updateDeviceGatewayUrl(nextUrl);
      setSettings(updated);
      setDraftUrl(updated.device_url);
      setEditing(false);
      setCheckResult(null);
      await onUpdated();
      toast.success(
        updated.device_url
          ? t("公网设备地址已保存，立即生效", "Public device URL saved")
          : t("已清除公网设备地址，恢复本机默认地址", "Public device URL cleared"),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="device-gateway-card">
      <div className="device-gateway-header">
        <div className="device-gateway-copy">
          <div className="device-gateway-title">
            <Globe size={15} aria-hidden />
            <strong>{t("公网设备接入地址", "Public device gateway URL")}</strong>
            {!settings.device_gateway_enabled ? (
              <StatusBadge tone="muted">{t("网关已关闭", "Gateway disabled")}</StatusBadge>
            ) : configured ? (
              <StatusBadge tone="info">{t("已配置", "Configured")}</StatusBadge>
            ) : null}
          </div>
          {!editing ? (
            configured ? (
              <p className="device-gateway-meta">
                <code>{settings.device_url}</code>
                {selectedAgent ? (
                  <>
                    {" "}· {t("当前智能体", "Current agent")}: <code>{`/a/${selectedAgent}`}</code>
                  </>
                ) : null}
              </p>
            ) : (
              <p className="device-gateway-meta">
                {t(
                  `跨网接入设备时，将反代指向 ${listen} 并在此填写公网域名。`,
                  `For remote devices, point your reverse proxy to ${listen} and enter its public URL here.`,
                )}
              </p>
            )
          ) : null}
        </div>
        {!editing ? (
          <div className="toolbar-actions">
            {configured ? (
              <Button
                type="button"
                variant="secondary"
                disabled={busy}
                onClick={() => void runCheck(settings.device_url)}
              >
                <Activity size={14} />
                {checking ? t("检测中…", "Checking…") : t("检测连通性", "Check")}
              </Button>
            ) : null}
            <Button
              type="button"
              variant={configured ? "ghost" : "secondary"}
              disabled={busy}
              onClick={() => {
                setError("");
                setCheckResult(null);
                setDraftUrl(settings.device_url);
                setEditing(true);
              }}
            >
              <Pencil size={14} />
              {configured ? t("编辑", "Edit") : t("配置公网域名", "Set public URL")}
            </Button>
          </div>
        ) : null}
      </div>

      {editing ? (
        <div className="device-gateway-editor">
          <label className="wizard-field" htmlFor={inputId}>
            <span>{t("公网域名（仅填协议和域名，无需路径）", "Public origin (scheme and host only, no path)")}</span>
            <input
              id={inputId}
              value={draftUrl}
              disabled={busy}
              spellCheck={false}
              placeholder="https://device.example.com"
              onChange={(event) => {
                setDraftUrl(event.target.value);
                setError("");
                setCheckResult(null);
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !busy) {
                  event.preventDefault();
                  void saveUrl(draftUrl);
                }
              }}
            />
          </label>
          <p className="wizard-hint">
            {t(
              `反代上游请指向本机 Device Gateway：${listen}。保存后所有智能体的设备配对地址将立即更新（~/.xagent/config.yaml）。`,
              `Forward your reverse proxy to Device Gateway at ${listen}. Saving updates pairing URLs for all agents immediately (~/.xagent/config.yaml).`,
            )}
          </p>
          <div className="toolbar-actions">
            <Button
              type="button"
              variant="primary"
              disabled={busy}
              onClick={() => void saveUrl(draftUrl)}
            >
              {saving ? t("保存中…", "Saving…") : t("保存", "Save")}
            </Button>
            <Button
              type="button"
              variant="secondary"
              disabled={busy || !draftUrl.trim()}
              onClick={() => void runCheck(draftUrl)}
            >
              <Activity size={14} />
              {checking ? t("检测中…", "Checking…") : t("测试连通性", "Test /api/ready")}
            </Button>
            {configured ? (
              <Button
                type="button"
                variant="ghost"
                disabled={busy}
                onClick={() => void saveUrl("")}
              >
                {t("清空", "Clear")}
              </Button>
            ) : null}
            <Button
              type="button"
              variant="ghost"
              disabled={busy}
              onClick={() => {
                setEditing(false);
                setDraftUrl(settings.device_url);
                setError("");
                setCheckResult(null);
              }}
            >
              {t("取消", "Cancel")}
            </Button>
          </div>
        </div>
      ) : null}

      {error ? <div className="error-strip">{error}</div> : null}

      {checkResult ? (
        <div
          className={`device-gateway-check ${checkResult.ok ? "device-gateway-check-ok" : "device-gateway-check-fail"}`}
          role="status"
        >
          {checkResult.ok ? <CheckCircle2 size={15} aria-hidden /> : <TriangleAlert size={15} aria-hidden />}
          <span>{formatCheckMessage(checkResult, listen, t)}</span>
        </div>
      ) : null}
    </div>
  );
}
