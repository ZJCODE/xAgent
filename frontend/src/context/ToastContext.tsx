import { AlertCircle, CheckCircle2, Info, X } from "lucide-react";
import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode } from "react";
import { classNames } from "../lib/format";

export type ToastTone = "success" | "error" | "info";

interface ToastItem {
  id: number;
  tone: ToastTone;
  message: string;
}

interface ToastContextValue {
  pushToast: (message: string, tone?: ToastTone) => void;
  success: (message: string) => void;
  error: (message: string) => void;
  info: (message: string) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const nextIdRef = useRef(1);

  const dismiss = useCallback((id: number) => {
    setItems((current) => current.filter((item) => item.id !== id));
  }, []);

  const pushToast = useCallback(
    (message: string, tone: ToastTone = "info") => {
      const trimmed = message.trim();
      if (!trimmed) return;
      const id = nextIdRef.current++;
      setItems((current) => [...current.slice(-3), { id, tone, message: trimmed }]);
      window.setTimeout(() => dismiss(id), tone === "error" ? 5000 : 3400);
    },
    [dismiss],
  );

  const value = useMemo<ToastContextValue>(
    () => ({
      pushToast,
      success: (message: string) => pushToast(message, "success"),
      error: (message: string) => pushToast(message, "error"),
      info: (message: string) => pushToast(message, "info"),
    }),
    [pushToast],
  );

  return (
    <ToastContext.Provider value={value}>
      {children}
      {items.length > 0 ? (
        <div className="toast-viewport" role="region" aria-label="Notifications" aria-live="polite">
          {items.map((item) => (
            <div key={item.id} className={classNames("toast-card", `toast-${item.tone}`)} role={item.tone === "error" ? "alert" : "status"}>
              <span className="toast-icon" aria-hidden="true">
                {item.tone === "success" ? (
                  <CheckCircle2 size={16} />
                ) : item.tone === "error" ? (
                  <AlertCircle size={16} />
                ) : (
                  <Info size={16} />
                )}
              </span>
              <span className="toast-message">{item.message}</span>
              <button type="button" className="toast-dismiss" onClick={() => dismiss(item.id)} aria-label="Dismiss notification">
                <X size={14} />
              </button>
            </div>
          ))}
        </div>
      ) : null}
    </ToastContext.Provider>
  );
}

export function useToast() {
  const value = useContext(ToastContext);
  if (!value) throw new Error("useToast must be used inside ToastProvider");
  return value;
}
