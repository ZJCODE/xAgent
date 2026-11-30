import { Bot, ChevronDown, Plus } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useAgentSession } from "../context/AgentSessionContext";
import { agentDisplayName, useLocale } from "../context/LocaleContext";
import { classNames } from "../lib/format";
import { Button, StatusBadge } from "./ui";
import { CreateAgentWizard } from "./CreateAgentWizard";

function agentInitial(label: string): string {
  const trimmed = label.trim();
  if (!trimmed) return "A";
  return Array.from(trimmed)[0]?.toUpperCase() || "A";
}

export function AgentSwitcher({ compact = false }: { compact?: boolean }) {
  const { agents, selectedAgent, loading, error, refresh, switchAgent } = useAgentSession();
  const { t } = useLocale();
  const [open, setOpen] = useState(false);
  const [wizardOpen, setWizardOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  const current = useMemo(
    () => agents.find((agent) => agent.name === selectedAgent) ?? agents[0],
    [agents, selectedAgent],
  );

  const duplicateLabels = useMemo(() => {
    const counts = new Map<string, number>();
    for (const agent of agents) {
      const label = agentDisplayName(agent);
      counts.set(label, (counts.get(label) || 0) + 1);
    }
    const duplicates = new Set<string>();
    for (const [label, count] of counts) {
      if (count > 1) duplicates.add(label);
    }
    return duplicates;
  }, [agents]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    window.addEventListener("mousedown", onPointerDown);
    return () => window.removeEventListener("mousedown", onPointerDown);
  }, [open]);

  const openWizard = () => {
    setOpen(false);
    setWizardOpen(true);
  };

  if (loading) {
    return (
      <div className={classNames("agent-switcher", compact && "agent-switcher-compact")}>
        <div className="agent-switcher-trigger muted">{t("加载中…", "Loading…")}</div>
      </div>
    );
  }

  if (error) {
    if (compact) {
      return (
        <div className="agent-switcher agent-switcher-compact">
          <Button type="button" variant="secondary" onClick={() => void refresh()}>
            {t("重试连接", "Retry")}
          </Button>
        </div>
      );
    }
    return (
      <div className="agent-switcher">
        <div className="agent-switcher-empty">
          <div className="agent-switcher-empty-icon" aria-hidden="true">
            <Bot size={18} />
          </div>
          <p className="agent-switcher-empty-title">{t("暂时无法连接服务", "Cannot reach service")}</p>
          <p className="agent-switcher-empty-copy">{error}</p>
          <Button type="button" variant="primary" className="agent-switcher-empty-button" onClick={() => void refresh()}>
            {t("重试", "Retry")}
          </Button>
        </div>
      </div>
    );
  }

  if (agents.length === 0) {
    if (compact) {
      return (
        <div className="agent-switcher agent-switcher-compact">
          <Button type="button" variant="primary" onClick={openWizard}>
            <Plus size={14} />
            {t("创建智能体", "New Agent")}
          </Button>
          <CreateAgentWizard open={wizardOpen} onClose={() => setWizardOpen(false)} />
        </div>
      );
    }
    return (
      <div className="agent-switcher">
        <div className="agent-switcher-empty">
          <div className="agent-switcher-empty-icon" aria-hidden="true">
            <Bot size={18} />
          </div>
          <p className="agent-switcher-empty-title">{t("创建你的第一个智能体", "Create your first agent")}</p>
          <p className="agent-switcher-empty-copy">
            {t("输入名字即可创建，随时开启对话、语音与专属记忆空间。", "Enter a name to create your agent right away.")}
          </p>
          <Button type="button" variant="primary" className="agent-switcher-empty-button" onClick={openWizard}>
            <Plus size={14} />
            {t("新建智能体", "New Agent")}
          </Button>
        </div>
        <CreateAgentWizard open={wizardOpen} onClose={() => setWizardOpen(false)} />
      </div>
    );
  }

  const displayName = agentDisplayName(current) || t("选择智能体", "Select agent");
  const isAwake = Boolean(current?.runtime_running ?? current?.channel_running);

  return (
    <div className={classNames("agent-switcher", compact && "agent-switcher-compact")} ref={rootRef}>
      <button
        type="button"
        className={classNames("agent-switcher-trigger", open && "open")}
        aria-expanded={open}
        aria-haspopup="listbox"
        onClick={() => setOpen((value) => !value)}
      >
        <span className="agent-switcher-identity">
          <span className="agent-avatar-badge" aria-hidden="true">
            {agentInitial(displayName)}
            <span className={classNames("agent-live-dot", isAwake && "is-awake")} />
          </span>
          <span className="agent-switcher-current">
            <strong>{displayName}</strong>
            {!compact ? <span>{isAwake ? t("在线陪伴中", "Awake") : t("休息中", "Resting")}</span> : null}
          </span>
        </span>
        <ChevronDown size={15} className="shrink-0 text-zinc-400" />
      </button>

      {open ? (
        <div className="agent-switcher-menu" role="listbox">
          {agents.map((agent) => {
            const label = agentDisplayName(agent);
            const awake = Boolean(agent.runtime_running ?? agent.channel_running);
            return (
              <button
                key={agent.name}
                type="button"
                role="option"
                aria-selected={agent.selected}
                className={classNames("agent-switcher-option", agent.selected && "selected")}
                onClick={() => {
                  setOpen(false);
                  if (!agent.selected) void switchAgent(agent.name);
                }}
              >
                <div className="agent-switcher-option-copy">
                  <strong>{label}</strong>
                  {duplicateLabels.has(label) ? <span>{agent.name}</span> : null}
                </div>
                <div className="agent-switcher-option-meta">
                  <StatusBadge tone={awake ? "good" : "muted"} className="agent-switcher-badge">
                    {awake ? t("在线", "Awake") : t("休息", "Resting")}
                  </StatusBadge>
                </div>
              </button>
            );
          })}
          <button type="button" className="agent-switcher-new" onClick={openWizard}>
            <Plus size={14} />
            <span>{t("新建智能体", "New agent")}</span>
          </button>
        </div>
      ) : null}

      <CreateAgentWizard open={wizardOpen} onClose={() => setWizardOpen(false)} />
    </div>
  );
}
