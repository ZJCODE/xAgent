import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useAgentSession } from "./AgentSessionContext";
import { getChannels, restartRuntime, startRuntime, stopRuntime } from "../lib/api";
import type { AgentRuntimeStatus, ChannelsResponse } from "../types";

export type RuntimeAction = "start" | "stop" | "restart";
interface RuntimeContextValue {
  data: ChannelsResponse | null;
  runtime: AgentRuntimeStatus | null;
  loading: boolean;
  error: string;
  pending: RuntimeAction | null;
  refresh: () => Promise<ChannelsResponse | null>;
  runAction: (action: RuntimeAction) => Promise<AgentRuntimeStatus | undefined>;
}
const RuntimeContext = createContext<RuntimeContextValue | null>(null);

export function AgentRuntimeProvider({ children }: { children: ReactNode }) {
  const { selectedAgent, refresh: refreshAgents } = useAgentSession();
  const [data, setData] = useState<ChannelsResponse | null>(null);
  const [loading, setLoading] = useState(Boolean(selectedAgent));
  const [error, setError] = useState("");
  const [pending, setPending] = useState<RuntimeAction | null>(null);
  const mounted = useRef(false);
  const version = useRef(0);
  const actionPending = useRef(false);
  const request = useRef<{ controller: AbortController; promise: Promise<ChannelsResponse | null> } | null>(null);

  const refresh = useCallback((): Promise<ChannelsResponse | null> => {
    if (!selectedAgent || !mounted.current) return Promise.resolve(null);
    if (request.current) return request.current.promise;
    const revision = version.current;
    const controller = new AbortController();
    const promise = getChannels(controller.signal).then((snapshot) => {
      if (mounted.current && revision === version.current) {
        setData(snapshot);
        setError("");
      }
      return snapshot;
    }).catch((err) => {
      if (mounted.current && revision === version.current && !controller.signal.aborted) {
        setError(err instanceof Error ? err.message : String(err));
      }
      return null;
    }).finally(() => {
      if (request.current?.controller === controller) request.current = null;
      if (mounted.current && revision === version.current) setLoading(false);
    });
    request.current = { controller, promise };
    return promise;
  }, [selectedAgent]);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const timer = window.setInterval(() => {
      if (!actionPending.current) void refresh();
    }, 5000);
    return () => {
      mounted.current = false;
      version.current += 1;
      request.current?.controller.abort();
      request.current = null;
      window.clearInterval(timer);
    };
  }, [refresh]);

  const runAction = useCallback(async (action: RuntimeAction) => {
    if (!selectedAgent || !mounted.current || actionPending.current) return;
    actionPending.current = true;
    const revision = ++version.current;
    request.current?.controller.abort();
    request.current = null;
    setPending(action);
    setError("");
    try {
      const result = await ({ start: startRuntime, stop: stopRuntime, restart: restartRuntime }[action])();
      if (!mounted.current || revision !== version.current) return;
      setData((previous) => previous ? { ...previous, runtime: result } : previous);
      await refresh();
      if (!mounted.current || revision !== version.current) return;
      await refreshAgents();
      if (mounted.current && revision === version.current) return result;
    } catch (err) {
      if (mounted.current && revision === version.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mounted.current && revision === version.current) {
        actionPending.current = false;
        setPending(null);
        setLoading(false);
      }
    }
  }, [refresh, refreshAgents, selectedAgent]);

  const value = useMemo(() => ({ data, runtime: data?.runtime ?? null, loading, error, pending, refresh, runAction }),
    [data, loading, error, pending, refresh, runAction]);
  return <RuntimeContext.Provider value={value}>{children}</RuntimeContext.Provider>;
}

export function useAgentRuntime() {
  const value = useContext(RuntimeContext);
  if (!value) throw new Error("useAgentRuntime must be used inside AgentRuntimeProvider");
  return value;
}
