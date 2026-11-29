import { LoaderCircle, RadioTower, Sparkles } from "lucide-react";
import { useEffect, useState } from "react";
import { CreateAgentWizard } from "../components/CreateAgentWizard";
import { Button, EmptyState } from "../components/ui";
import { useAgentSession } from "../context/AgentSessionContext";
import { useConnectivity } from "../context/ConnectivityContext";
import { useLocale } from "../context/LocaleContext";

export function WelcomePage() {
  const { agents, loading, error, refresh } = useAgentSession();
  const { webStatus, retry } = useConnectivity();
  const { t } = useLocale();
  const [wizardOpen, setWizardOpen] = useState(false);

  useEffect(() => {
    if (agents.length > 0) {
      setWizardOpen(false);
    }
  }, [agents.length]);

  if (webStatus === "offline") {
    return (
      <EmptyState icon={<RadioTower size={24} />} title={t("无法连接 xAgent", "Cannot reach xAgent")}>
        <p className="welcome-copy">
          {t("未能连接到本地 xAgent 服务，请确认它正在运行。", "Could not connect to the local xAgent service.")}
        </p>
        <Button type="button" variant="primary" onClick={() => void retry()}>
          {t("重新连接", "Retry connection")}
        </Button>
      </EmptyState>
    );
  }

  if (loading || webStatus === "checking") {
    return (
      <EmptyState icon={<LoaderCircle size={24} className="spin-icon" />} title={t("正在准备空间…", "Loading xAgent")}>
        {t("正在连接你的本地智能体服务…", "Preparing your workspace...")}
      </EmptyState>
    );
  }

  if (error) {
    return (
      <EmptyState icon={<RadioTower size={24} />} title={t("无法读取智能体列表", "Cannot load agents")}>
        <p className="welcome-copy">{error}</p>
        <Button type="button" variant="primary" onClick={() => void refresh()}>
          {t("重试", "Retry")}
        </Button>
      </EmptyState>
    );
  }

  return (
    <div className="welcome-page">
      <div className="welcome-card">
        <div className="welcome-icon" aria-hidden="true">
          <Sparkles size={28} />
        </div>
        <h1>{t("遇见你的专属智能体", "Meet your first Agent")}</h1>
        <p className="welcome-copy">
          {t(
            "每个智能体都拥有独立的性格、连续的记忆与专属文件空间。只需两步即可完成创建，随时通过网页、语音或微信交流。",
            "Give your Agent a name, a model, and a personality. It keeps its own ongoing memory, workspace, and voice across devices.",
          )}
        </p>
        <Button type="button" variant="primary" onClick={() => setWizardOpen(true)}>
          {t("开始创建智能体", "Create agent")}
        </Button>
      </div>
      <CreateAgentWizard open={wizardOpen} onClose={() => setWizardOpen(false)} />
    </div>
  );
}
