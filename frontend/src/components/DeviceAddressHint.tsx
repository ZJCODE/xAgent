import { useLocale } from "../context/LocaleContext";

export function DeviceAddressHint({ apiUrl, custom = false }: { apiUrl: string; custom?: boolean }) {
  const { t } = useLocale();
  return (
    <div className="wizard-hint device-address-hint">
      <p>
        <strong>{t("同机", "Same host")}</strong>
        {t("设备主动连接 Agent。127.0.0.1 指设备自身，仅适用于同机或 SSH 隧道。", "The device connects to the Agent. 127.0.0.1 points to the device itself. Use it only on the same host or through an SSH tunnel.")}
      </p>
      <p>
        <strong>{t("跨机或云端", "Remote or cloud")}</strong>
        {custom
          ? t("在设备上使用 Agent 的域名，如 ", "On the device, use the Agent’s domain, e.g. ")
          : t("在上方填写 Agent 的域名，如 ", "Enter the Agent’s domain above, e.g. ")}
        <code>wss://agent.example.com</code>
        {t("。默认端口 443 可省略。", ". Omit the default port 443.")}
      </p>
      <p>
        <strong>{t("域名配置", "Domain setup")}</strong>
        {t("域名指向代理，由代理转发 HTTPS 和 WebSocket 到 Agent API。代理与 Agent 同机时，转发到 ", "Point DNS to a proxy that forwards HTTPS and WebSocket traffic to the Agent API. For a proxy on the Agent host, use ")}
        <code>{apiUrl.replace(/^ws/, "http")}</code>
        {t("。", ".")}
      </p>
    </div>
  );
}
