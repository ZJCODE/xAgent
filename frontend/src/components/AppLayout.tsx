import {
  BookHeart,
  CalendarClock,
  FolderOpen,
  MessageSquareText,
  Mic,
  Moon,
  Settings,
  Sun,
  WifiOff,
} from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { useConnectivity } from "../context/ConnectivityContext";
import { useLocale } from "../context/LocaleContext";
import { useTheme } from "../context/ThemeContext";
import { classNames } from "../lib/format";
import type { RoutePath } from "../types";
import { AgentSwitcher } from "./AgentSwitcher";
import { Button, IconButton } from "./ui";

interface AppLayoutProps {
  route: RoutePath;
  onNavigate: (route: RoutePath) => void;
  agentKey: string;
  children: ReactNode;
}

const SETTINGS_ROUTES = new Set<RoutePath>(["/agent", "/channels", "/devices", "/skills"]);

export function AppLayout({ route, onNavigate, agentKey, children }: AppLayoutProps) {
  const { dark, toggleTheme } = useTheme();
  const { locale, toggleLocale, t } = useLocale();
  const { webStatus, retry } = useConnectivity();
  const [lastSpaceRoute, setLastSpaceRoute] = useState<"/memory" | "/workspace">("/memory");
  const showConnectivityBanner = webStatus === "offline";

  useEffect(() => {
    if (route === "/memory" || route === "/workspace") {
      setLastSpaceRoute(route);
    }
  }, [route]);

  const primaryItems: Array<{ route: RoutePath; label: string; active: boolean; icon: ReactNode }> = [
    {
      route: "/",
      label: t("对话", "Chat"),
      active: route === "/" || route === "/message",
      icon: <MessageSquareText size={16} />,
    },
    {
      route: "/voice",
      label: t("语音", "Voice"),
      active: route === "/voice",
      icon: <Mic size={16} />,
    },
    {
      route: "/tasks",
      label: t("提醒", "Tasks"),
      active: route === "/tasks",
      icon: <CalendarClock size={16} />,
    },
    {
      route: "/memory",
      label: t("记忆", "Memory"),
      active: route === "/memory",
      icon: <BookHeart size={16} />,
    },
    {
      route: "/workspace",
      label: t("文件", "Files"),
      active: route === "/workspace",
      icon: <FolderOpen size={16} />,
    },
  ];

  const isSettingsActive = SETTINGS_ROUTES.has(route);
  const isSpaceActive = route === "/memory" || route === "/workspace";

  return (
    <div className="app-shell">
      {/* Desktop Warm Sidebar */}
      <aside className="app-sidebar">
        <AgentSwitcher />
        <nav className="app-nav" aria-label={t("主导航", "Primary")}>
          {primaryItems.map((item) => (
            <button
              key={item.route}
              type="button"
              className={classNames("nav-link", item.active && "active")}
              aria-label={item.label}
              aria-current={item.active ? "page" : undefined}
              onClick={() => onNavigate(item.route)}
            >
              {item.icon}
              <span>{item.label}</span>
            </button>
          ))}
        </nav>

        <div className="sidebar-footer">
          <button
            type="button"
            className={classNames("nav-link sidebar-settings-button", isSettingsActive && "active")}
            aria-current={isSettingsActive ? "page" : undefined}
            onClick={() => onNavigate("/agent")}
          >
            <Settings size={16} />
            <span>{t("设置", "Settings")}</span>
          </button>
          <div className="sidebar-utility-cluster">
            <button
              type="button"
              className="locale-pill-button"
              onClick={toggleLocale}
              title={t("切换为 English", "Switch to 中文")}
              aria-label={t("切换语言", "Switch language")}
            >
              {locale === "zh" ? "EN" : "中"}
            </button>
            <IconButton
              type="button"
              onClick={toggleTheme}
              title={dark ? t("切换浅色模式", "Light mode") : t("切换暗色模式", "Dark mode")}
              aria-label={t("切换外观主题", "Toggle theme")}
            >
              {dark ? <Sun size={16} /> : <Moon size={16} />}
            </IconButton>
          </div>
        </div>
      </aside>

      {/* Mobile Compact Top Header (prevents AgentSwitcher clipping!) */}
      <header className="mobile-topbar">
        <AgentSwitcher compact />
        <div className="mobile-topbar-actions">
          <button
            type="button"
            className="locale-pill-button"
            onClick={toggleLocale}
            aria-label={t("切换语言", "Switch language")}
          >
            {locale === "zh" ? "EN" : "中"}
          </button>
          <IconButton
            type="button"
            onClick={toggleTheme}
            aria-label={t("切换外观主题", "Toggle theme")}
          >
            {dark ? <Sun size={16} /> : <Moon size={16} />}
          </IconButton>
        </div>
      </header>

      <div className="app-main">
        {showConnectivityBanner ? (
          <div className="connectivity-banner" role="status">
            <WifiOff size={15} />
            <span>{t("无法连接到本地 xAgent 服务。", "Cannot reach the local xAgent service.")}</span>
            <Button type="button" variant="secondary" className="connectivity-banner-button" onClick={() => void retry()}>
              {t("重试", "Retry")}
            </Button>
          </div>
        ) : null}
        <main className="app-content" key={agentKey}>
          {children}
        </main>
      </div>

      {/* Mobile 5-Tab Labeled Bottom Navigation */}
      <nav className="mobile-tabbar" aria-label={t("底部导航", "Bottom navigation")}>
        <button
          type="button"
          className={classNames("mobile-tab-link", (route === "/" || route === "/message") && "active")}
          onClick={() => onNavigate("/")}
        >
          <MessageSquareText size={18} />
          <span>{t("对话", "Chat")}</span>
        </button>
        <button
          type="button"
          className={classNames("mobile-tab-link", route === "/voice" && "active")}
          onClick={() => onNavigate("/voice")}
        >
          <Mic size={18} />
          <span>{t("语音", "Voice")}</span>
        </button>
        <button
          type="button"
          className={classNames("mobile-tab-link", route === "/tasks" && "active")}
          onClick={() => onNavigate("/tasks")}
        >
          <CalendarClock size={18} />
          <span>{t("提醒", "Tasks")}</span>
        </button>
        <button
          type="button"
          className={classNames("mobile-tab-link", isSpaceActive && "active")}
          onClick={() => onNavigate(lastSpaceRoute)}
        >
          <BookHeart size={18} />
          <span>{t("空间", "Space")}</span>
        </button>
        <button
          type="button"
          className={classNames("mobile-tab-link", isSettingsActive && "active")}
          onClick={() => onNavigate("/agent")}
        >
          <Settings size={18} />
          <span>{t("设置", "Settings")}</span>
        </button>
      </nav>
    </div>
  );
}
