import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import type { AgentSummary } from "../types";

export type Locale = "zh" | "en";

const LOCALE_STORAGE_KEY = "xagent_locale";

function detectInitialLocale(): Locale {
  try {
    const saved = localStorage.getItem(LOCALE_STORAGE_KEY);
    if (saved === "zh" || saved === "en") return saved;
  } catch {
    // Ignore storage access errors.
  }
  return "zh";
}

interface LocaleContextValue {
  locale: Locale;
  isZh: boolean;
  setLocale: (locale: Locale) => void;
  toggleLocale: () => void;
  t: (zh: string, en: string) => string;
  trBackend: (raw?: string | null) => string;
}

const BACKEND_ZH_MAP: Record<string, string> = {
  Model: "大脑模型",
  Search: "联网搜索",
  Image: "图像生成",
  "Image Generation": "图像生成",
  "Image generation": "图像生成",
  Observability: "调用追踪 (Langfuse)",
  Voice: "语音音色与唤醒",
  Configured: "已配置",
  "Needs setup": "待配置",
  "Not configured": "未配置",
  "Check configuration": "需检查配置",
  Disabled: "未开启",
  Enabled: "已开启",
  Connected: "已连接",
  Connecting: "连接中…",
  Disconnecting: "断开中…",
  Reconnecting: "重连中…",
  "Available to connect": "可连接",
  "Needs attention": "需要关注",
  Stopped: "已停止",
  Running: "运行中",
  Offline: "休息中",
  Preparing: "准备中…",
  Starting: "启动中…",
  Stopping: "停止中…",
  Unavailable: "暂不可用",
  API: "本地与接口服务",
  Feishu: "飞书",
  Weixin: "微信 (WeChat)",
  Subconscious: "主动想起",
  Scheduled: "定时提醒",
  openai: "OpenAI",
  anthropic: "Anthropic",
  gemini: "Google Gemini",
  deepseek: "DeepSeek",
  openrouter: "OpenRouter",
  minimax: "MiniMax",
  qwen: "通义千问 (Qwen)",
  moonshot: "Kimi (Moonshot)",
  zhipu: "智谱 (GLM)",
  custom: "自定义兼容接口",
  none: "关闭 (不使用)",
};

const LocaleContext = createContext<LocaleContextValue | null>(null);

export function LocaleProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(detectInitialLocale);

  const setLocale = useCallback((next: Locale) => {
    setLocaleState(next);
    try {
      localStorage.setItem(LOCALE_STORAGE_KEY, next);
    } catch {
      // Ignore storage access errors.
    }
  }, []);

  const toggleLocale = useCallback(() => {
    setLocale(locale === "zh" ? "en" : "zh");
  }, [locale, setLocale]);

  const t = useCallback(
    (zh: string, en: string) => (locale === "zh" ? zh : en),
    [locale],
  );

  const trBackend = useCallback(
    (raw?: string | null): string => {
      const text = String(raw ?? "").trim();
      if (!text || locale !== "zh") return text;
      if (BACKEND_ZH_MAP[text]) return BACKEND_ZH_MAP[text];
      // Handle composite strings like "openai · gpt-5.6-terra" or "Enabled (tavily)"
      if (text.includes(" · ")) {
        return text
          .split(" · ")
          .map((part) => BACKEND_ZH_MAP[part.trim()] || part.trim())
          .join(" · ");
      }
      return text;
    },
    [locale],
  );

  const value = useMemo<LocaleContextValue>(
    () => ({
      locale,
      isZh: locale === "zh",
      setLocale,
      toggleLocale,
      t,
      trBackend,
    }),
    [locale, setLocale, toggleLocale, t, trBackend],
  );

  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>;
}

export function useLocale() {
  const value = useContext(LocaleContext);
  if (!value) throw new Error("useLocale must be used inside LocaleProvider");
  return value;
}

export function agentDisplayName(agent?: Pick<AgentSummary, "name" | "title"> | null): string {
  if (!agent) return "";
  const title = agent.title?.trim();
  return title || agent.name;
}
