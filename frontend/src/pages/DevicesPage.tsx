import { RefreshCw } from "lucide-react";
import { useCallback, useRef, useState } from "react";
import { DevicePanel } from "../components/DevicePanel";
import { IconButton, PageShell, PageToolbar } from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";

export function DevicesPage() {
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const [refreshing, setRefreshing] = useState(false);
  const refreshRef = useRef<(() => Promise<void>) | null>(null);

  const handleRefresh = useCallback(async () => {
    if (!refreshRef.current) return;
    setRefreshing(true);
    try {
      await refreshRef.current();
    } finally {
      setRefreshing(false);
    }
  }, []);

  return (
    <PageShell className="channels-page devices-page">
      <PageToolbar
        title={t("设备", "Devices")}
        subtitle={t("接入电脑、服务器或自定义硬件。配对一次，后续自动重连。", "Connect computers, servers, and custom hardware. Pair once and reconnect automatically.")}
        backLabel={t("返回设置", "Settings")}
        onBack={() => navigate("/agent")}
        actions={
          <div className="toolbar-actions">
            <IconButton
              type="button"
              onClick={() => void handleRefresh()}
              disabled={refreshing}
              title={t("刷新设备列表", "Refresh devices")}
            >
              <RefreshCw size={16} />
            </IconButton>
          </div>
        }
      />
      <div className="channels-content devices-content">
        <DevicePanel
          standalone
          registerRefresh={(fn) => {
            refreshRef.current = fn;
          }}
        />
      </div>
    </PageShell>
  );
}
