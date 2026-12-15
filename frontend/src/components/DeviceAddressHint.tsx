import { useLocale } from "../context/LocaleContext";

export function DeviceAddressHint({ custom = false }: { custom?: boolean }) {
  const { t } = useLocale();
  return (
    <p className="wizard-hint device-address-hint">
      {custom
        ? t("同机用默认地址，跨设备填 Agent 的域名或 IP 和端口。", "Use the default locally. On another device, enter the Agent’s domain or IP and port.")
        : t("同机用默认地址，跨设备填 Agent 地址，如 wss://agent.example.com 或 wss://192.168.1.10:8443", "Use the default locally. Otherwise enter the Agent URL, e.g. wss://agent.example.com or wss://192.168.1.10:8443")}
    </p>
  );
}
