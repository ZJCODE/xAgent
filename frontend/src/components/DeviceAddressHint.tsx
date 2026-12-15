import { useLocale } from "../context/LocaleContext";

export function DeviceAddressHint({ custom = false }: { custom?: boolean }) {
  const { t } = useLocale();
  return (
    <p className="wizard-hint device-address-hint">
      {t("同一台设备用默认地址。", "On the same device as the Agent, use the default address. ")}
      {custom
        ? t("跨设备时，在设备上填 Agent 的域名，如 ", "Otherwise, enter the Agent’s domain on your device, e.g. ")
        : t("跨设备时，填 Agent 的域名，如 ", "Otherwise, enter the Agent’s domain, e.g. ")}
      <code>wss://agent.example.com</code>
      {t("。", ".")}
    </p>
  );
}
