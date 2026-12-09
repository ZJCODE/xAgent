import { Component, lazy, Suspense, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AgentSessionProvider, useAgentSession } from "./context/AgentSessionContext";
import { AgentRuntimeProvider } from "./context/AgentRuntimeContext";
import { ChatProvider } from "./context/ChatContext";
import { ConnectivityProvider } from "./context/ConnectivityContext";
import { LocaleProvider, useLocale } from "./context/LocaleContext";
import { NavigationContext, type NavigateOptions } from "./context/NavigationContext";
import { ThemeProvider } from "./context/ThemeContext";
import { ToastProvider } from "./context/ToastContext";
import { UnsavedChangesProvider, useUnsavedChanges } from "./context/UnsavedChangesContext";
import type { RoutePath } from "./types";
import { AgentPage } from "./pages/AgentPage";
import { ChannelPage } from "./pages/ChannelPage";
import { ChatPage } from "./pages/ChatPage";
import { MemoryPage } from "./pages/MemoryPage";
import { MessagePage } from "./pages/MessagePage";
import { TasksPage } from "./pages/TasksPage";
import { WelcomePage } from "./pages/WelcomePage";
import { WorkspacePage } from "./pages/WorkspacePage";
import { AppLayout } from "./components/AppLayout";
import { HelpDialog } from "./components/HelpDialog";
import { DeviceConnectionHelp } from "./components/DeviceConnectionHelp";

const DevicesPage = lazy(() => import("./pages/DevicesPage").then(module => ({ default: module.DevicesPage })));
const VoicePage = lazy(() => import("./pages/VoicePage").then(module => ({ default: module.VoicePage })));
const SkillsPage = lazy(() => import("./pages/SkillsPage").then(module => ({ default: module.SkillsPage })));

class PageLoadBoundary extends Component<{ children: ReactNode; fallback: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

const DEBUG_CONTROLS_KEY = "xagent_debug_controls";
const routeSet = new Set<RoutePath>([
  "/",
  "/memory",
  "/message",
  "/workspace",
  "/skills",
  "/tasks",
  "/channels",
  "/devices",
  "/voice",
  "/agent",
]);

function normalizeRoute(pathname: string): RoutePath {
  if (pathname === "/chat") return "/";
  return routeSet.has(pathname as RoutePath) ? (pathname as RoutePath) : "/";
}

function readDebugControls(): boolean {
  try {
    return localStorage.getItem(DEBUG_CONTROLS_KEY) === "1";
  } catch {
    return false;
  }
}

function RoutedApp() {
  const { t } = useLocale();
  const [route, setRoute] = useState<RoutePath>(() => normalizeRoute(window.location.pathname));
  const [debugControlsEnabled, setDebugControlsState] = useState<boolean>(readDebugControls);
  const [helpOpen, setHelpOpen] = useState<"api" | "device" | null>(null);
  const locationRef = useRef(`${window.location.pathname}${window.location.search}${window.location.hash}`);
  const { agents, selectedAgent, loading, refresh: refreshAgents } = useAgentSession();
  const { confirmDiscard } = useUnsavedChanges();
  const showWelcome = route === "/" && !loading && agents.length === 0;
  const currentAgent = agents.find((agent) => agent.name === selectedAgent) || agents[0];

  const setDebugControlsEnabled = useCallback((enabled: boolean) => {
    setDebugControlsState(enabled);
    try {
      localStorage.setItem(DEBUG_CONTROLS_KEY, enabled ? "1" : "0");
    } catch {
      // Ignore storage errors.
    }
  }, []);

  useEffect(() => {
    const onPopState = () => {
      const nextRoute = normalizeRoute(window.location.pathname);
      if (nextRoute === route) {
        locationRef.current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
        return;
      }
      void confirmDiscard().then((ok) => {
        if (!ok) {
          window.history.pushState(null, "", locationRef.current);
          return;
        }
        locationRef.current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
        setRoute(nextRoute);
      });
    };
    const onLocationChange = () => {
      locationRef.current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    };
    window.addEventListener("popstate", onPopState);
    window.addEventListener("xagent:locationchange", onLocationChange);
    return () => {
      window.removeEventListener("popstate", onPopState);
      window.removeEventListener("xagent:locationchange", onLocationChange);
    };
  }, [confirmDiscard, route]);

  useEffect(() => {
    const interval = window.setInterval(() => void refreshAgents(), 5000);
    return () => window.clearInterval(interval);
  }, [refreshAgents]);

  const navigate = useCallback(
    (nextRoute: RoutePath, options?: NavigateOptions) => {
      const suffix = `${options?.search || ""}${options?.hash || ""}`;
      const targetUrl = `${nextRoute}${suffix}`;
      if (nextRoute === route && targetUrl === locationRef.current) return;
      void confirmDiscard().then((ok) => {
        if (!ok) return;
        window.history.pushState(null, "", targetUrl);
        locationRef.current = targetUrl;
        setRoute(nextRoute);
        window.dispatchEvent(new Event("xagent:locationchange"));
      });
    },
    [confirmDiscard, route],
  );

  const navContext = useMemo(
    () => ({
      route,
      navigate,
      debugControlsEnabled,
      setDebugControlsEnabled,
      openApiHelp: () => setHelpOpen("api"),
      openDeviceHelp: () => setHelpOpen("device"),
    }),
    [debugControlsEnabled, navigate, route, setDebugControlsEnabled],
  );

  const page = useMemo(() => {
    switch (route) {
      case "/memory":
        return <MemoryPage />;
      case "/message":
        return <MessagePage />;
      case "/workspace":
        return <WorkspacePage />;
      case "/skills":
        return <SkillsPage />;
      case "/tasks":
        return <TasksPage />;
      case "/channels":
        return <ChannelPage />;
      case "/devices":
        return <DevicesPage />;
      case "/voice":
        return <VoicePage />;
      case "/agent":
        return <AgentPage />;
      case "/":
      default:
        return showWelcome ? <WelcomePage /> : <ChatPage />;
    }
  }, [route, showWelcome]);

  return (
    <NavigationContext.Provider value={navContext}>
      <AgentRuntimeProvider key={selectedAgent || "none"}>
        <ChatProvider activeAgent={selectedAgent}>
          <AppLayout route={route} onNavigate={navigate} agentKey={selectedAgent || "none"}>
            <PageLoadBoundary key={route} fallback={
              <button type="button" onClick={() => window.location.reload()}>
                {t("页面载入失败，重新加载", "Page could not load. Reload")}
              </button>
            }>
              <Suspense fallback={<p role="status">{t("加载中…", "Loading…")}</p>}>
                {page}
              </Suspense>
            </PageLoadBoundary>
          </AppLayout>
          <HelpDialog
            open={helpOpen === "api"}
            currentAgent={currentAgent?.name || ""}
            directApiUrl={currentAgent?.api_url || ""}
            onOpenDeviceHelp={() => setHelpOpen("device")}
            onClose={() => setHelpOpen(null)}
          />
          <DeviceConnectionHelp
            open={helpOpen === "device"}
            currentAgent={currentAgent?.name || ""}
            apiUrl={currentAgent?.api_url || ""}
            onClose={() => setHelpOpen(null)}
          />
        </ChatProvider>
      </AgentRuntimeProvider>
    </NavigationContext.Provider>
  );
}

export default function App() {
  return (
    <LocaleProvider>
      <ThemeProvider>
        <ToastProvider>
          <ConnectivityProvider>
            <UnsavedChangesProvider>
              <AgentSessionProvider>
                <RoutedApp />
              </AgentSessionProvider>
            </UnsavedChangesProvider>
          </ConnectivityProvider>
        </ToastProvider>
      </ThemeProvider>
    </LocaleProvider>
  );
}
