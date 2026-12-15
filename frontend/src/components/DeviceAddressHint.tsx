import { useLocale } from "../context/LocaleContext";

export function DeviceAddressHint({ custom = false }: { custom?: boolean }) {
  const { t } = useLocale();
  return (
    <p className="wizard-hint device-address-hint">
      {t("同一台设备用默认地址。", "On the same device, use the default address. ")}
      {custom
        ? t("跨设备时，在设备上填可访问的 Agent 域名、局域网 IP 或公网 IP。", "Otherwise, use the Agent’s reachable domain, LAN IP or public IP on your device.")
        : <>
          {t("跨设备时，填 Agent 的域名、局域网 IP 或公网 IP，如 ", "Otherwise, use the Agent’s domain, LAN IP or public IP, e.g. ")}
          <code>wss://192.168.1.10</code>
          {t("。证书需与地址匹配。", ". The certificate must match the address.")}
        </>}
    </p>
  );
}
