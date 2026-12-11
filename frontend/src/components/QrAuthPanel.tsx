import { useEffect, useRef, useState } from "react";
import { useLocale } from "../context/LocaleContext";
import { cancelChannelQr, pollChannelQr, startChannelQr } from "../lib/api";
import type { ChannelId, QrSessionResponse } from "../types";

interface QrAuthPanelProps {
  channel: Extract<ChannelId, "weixin" | "feishu">;
  onConfirmed: (result: Record<string, unknown>) => void;
  onError?: (message: string) => void;
}

function qrImageUrl(url: string): string {
  return `https://api.qrserver.com/v1/create-qr-code/?size=220x220&margin=8&data=${encodeURIComponent(url)}`;
}

export function QrAuthPanel({ channel, onConfirmed, onError }: QrAuthPanelProps) {
  const { t } = useLocale();
  const [session, setSession] = useState<QrSessionResponse | null>(null);
  const [statusText, setStatusText] = useState(() => t("正在生成登录二维码…", "Starting QR session..."));
  const confirmedRef = useRef(false);
  const sessionIdRef = useRef<string | null>(null);
  const cancelRequestedRef = useRef(false);
  const onConfirmedRef = useRef(onConfirmed);
  const onErrorRef = useRef(onError);

  useEffect(() => {
    onConfirmedRef.current = onConfirmed;
  }, [onConfirmed]);

  useEffect(() => {
    onErrorRef.current = onError;
  }, [onError]);

  useEffect(() => {
    confirmedRef.current = false;
    cancelRequestedRef.current = false;
    sessionIdRef.current = null;
    setSession(null);
    setStatusText(t("正在生成登录二维码…", "Starting QR session..."));
    let cancelled = false;

    const begin = async () => {
      try {
        const started = await startChannelQr(channel);
        if (cancelled) {
          if (started.session_id) {
            void cancelChannelQr(channel, started.session_id);
          }
          return;
        }
        sessionIdRef.current = started.session_id;
        setSession(started);
        setStatusText(channel === "feishu" ? t("用飞书扫码绑定", "Scan with Feishu") : t("请使用手机微信扫描二维码登录", "Scan the QR code with WeChat"));
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        onErrorRef.current?.(message);
        setStatusText(message);
      }
    };

    void begin();

    return () => {
      cancelled = true;
      const sessionId = sessionIdRef.current;
      if (!sessionId || cancelRequestedRef.current) return;
      cancelRequestedRef.current = true;
      sessionIdRef.current = null;
      void cancelChannelQr(channel, sessionId);
    };
  }, [channel, t]);

  useEffect(() => {
    if (!session?.session_id) return undefined;

    let disposed = false;
    let polling = false;
    const poll = async () => {
      if (disposed || polling || confirmedRef.current) return;
      polling = true;
      try {
        const next = await pollChannelQr(channel, session.session_id);
        if (disposed) return;
        setSession(next);

        if (next.status === "waiting") {
          setStatusText(channel === "feishu" ? t("请用飞书扫码，并在手机上确认绑定", "Scan with Feishu and confirm on your phone.") : t("请使用手机微信扫描二维码完成授权", "Scan the QR code with WeChat to authorize."));
        } else if (next.status === "scanned") {
          setStatusText(t("已扫码，请在手机微信上点击确认登录", "QR scanned. Confirm login on your phone."));
        } else if (next.status === "confirmed" && next.result && !confirmedRef.current) {
          confirmedRef.current = true;
          setStatusText(t("授权成功！正在保存配置…", "Authorization confirmed!"));
          onConfirmedRef.current(next.result);
        } else if (next.status === "expired") {
          setStatusText(t("二维码已过期，正在刷新…", "QR expired. Refreshing..."));
        } else if (next.status === "error") {
          const message = next.error || t("二维码授权失败", "QR authorization failed.");
          setStatusText(message);
          onErrorRef.current?.(message);
        } else if (next.status === "cancelled") {
          setStatusText(t("已取消扫码授权", "Authorization cancelled."));
        }
      } catch (err) {
        if (disposed) return;
        const message = err instanceof Error ? err.message : String(err);
        setStatusText(message);
        onErrorRef.current?.(message);
      } finally {
        polling = false;
      }
    };

    void poll();
    const interval = window.setInterval(() => {
      void poll();
    }, 2000);

    return () => {
      disposed = true;
      window.clearInterval(interval);
    };
  }, [channel, session?.session_id, t]);

  return (
    <div className="qr-auth-panel">
      <p className="qr-auth-status">{statusText}</p>
      {session?.qr_url ? (
        <div className="qr-auth-visual">
          <div className="qr-code-frame">
            <img src={session.qr_image || (channel === "weixin" ? qrImageUrl(session.qr_url) : undefined)} alt={`${channel} QR code`} width={220} height={220} />
          </div>
          <a href={session.qr_url} target="_blank" rel="noreferrer" className="qr-auth-link">
            {t("在浏览器打开授权链接", "Open authorization link")}
          </a>
        </div>
      ) : null}
    </div>
  );
}
