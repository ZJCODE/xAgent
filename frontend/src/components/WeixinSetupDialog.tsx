import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { QrAuthPanel } from "./QrAuthPanel";
import { Button, IconButton } from "./ui";
import { useLocale } from "../context/LocaleContext";
import { getChannelSetupSchema, setupChannel } from "../lib/api";
import type { WeixinSetupSchema } from "../types";

export function WeixinSetupDialog({ onClose, onComplete }: { onClose: () => void; onComplete: () => void }) {
  const { t } = useLocale();
  const [schema, setSchema] = useState<WeixinSetupSchema | null>(null);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [selection, setSelection] = useState<Record<string, unknown> | null>(null);
  const generation = useRef(0);
  const active = useRef(false);
  const saving = useRef(false);
  const authorized = useRef(false);
  const callbacks = useRef({ onClose, onComplete });
  callbacks.current = { onClose, onComplete };

  useEffect(() => {
    active.current = true;
    const revision = ++generation.current;
    setSchema(null);
    setSelection(null);
    setError("");
    authorized.current = false;
    void getChannelSetupSchema("weixin").then((result) => {
      if (active.current && revision === generation.current) setSchema(result);
    }).catch((err) => {
      if (active.current && revision === generation.current) setError(err instanceof Error ? err.message : String(err));
    });
    return () => { active.current = false; generation.current += 1; };
  }, [attempt]);

  const close = () => { if (!saving.current) callbacks.current.onClose(); };
  useEffect(() => {
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") close(); };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, []);

  const save = async (payload: Record<string, unknown>) => {
    if (!active.current || saving.current) return;
    const revision = generation.current;
    saving.current = true;
    setSubmitting(true);
    setError("");
    try {
      await setupChannel("weixin", { force: true, selection: payload });
      if (!active.current || revision !== generation.current) return;
      callbacks.current.onComplete();
      callbacks.current.onClose();
    } catch (err) {
      if (active.current && revision === generation.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (active.current && revision === generation.current) {
        saving.current = false;
        setSubmitting(false);
      }
    }
  };
  const revision = generation.current;
  const confirmed = (result: Record<string, unknown>) => {
    if (!schema || !active.current || revision !== generation.current || authorized.current) return;
    authorized.current = true;
    const payload = {
      account_id: String(result.account_id || ""), owner_user_id: String(result.owner_user_id || ""),
      base_url: result.base_url || schema.defaults.base_url, cdn_base_url: result.cdn_base_url || schema.defaults.cdn_base_url,
      owner_only: true, allow_users: [], media_enabled: true,
      ...(result.credentials ? { credentials: result.credentials } : {}),
    };
    setSelection(payload);
    void save(payload);
  };

  return (
    <div className="modal-overlay" role="presentation">
      <div className="modal-card" role="dialog" aria-modal="true" aria-labelledby="weixin-setup-title">
        <div className="modal-header">
          <h3 id="weixin-setup-title">{t("绑定微信", "Connect Weixin")}</h3>
          <IconButton type="button" disabled={submitting} onClick={close} aria-label={t("关闭", "Close")}><X size={16} /></IconButton>
        </div>
        <div className="modal-body">
          {error ? <div className="error-strip" role="alert">{error}</div> : null}
          {submitting ? <p role="status">{t("正在保存微信绑定…", "Saving Weixin connection…")}</p>
            : selection ? <p>{t("授权已完成，可重试保存。", "Authorization complete. Retry saving.")}</p>
              : schema ? <QrAuthPanel key={attempt} channel="weixin" onConfirmed={confirmed} onError={setError} />
                : <p>{error ? t("无法加载扫码配置。", "Unable to load QR setup.") : t("正在准备扫码…", "Preparing QR login…")}</p>}
        </div>
        <div className="modal-footer">
          <Button type="button" disabled={submitting} onClick={close}>{t("取消", "Cancel")}</Button>
          <div className="modal-footer-actions">
            <Button type="button" disabled={submitting} onClick={() => setAttempt(value => value + 1)}>{t("重新生成二维码", "New QR code")}</Button>
            {selection && error ? <Button type="button" variant="primary" disabled={submitting} onClick={() => void save(selection)}>{t("重试保存", "Retry saving")}</Button> : null}
          </div>
        </div>
      </div>
    </div>
  );
}
