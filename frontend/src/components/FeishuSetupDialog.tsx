import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { useLocale } from "../context/LocaleContext";
import { setupChannel } from "../lib/api";
import { QrAuthPanel } from "./QrAuthPanel";
import { Button, IconButton } from "./ui";

export function FeishuSetupDialog({ onClose, onComplete }: { onClose: () => void; onComplete: () => void }) {
  const { t } = useLocale();
  const [manual, setManual] = useState(false);
  const [appId, setAppId] = useState("");
  const [secret, setSecret] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [authorized, setAuthorized] = useState<Record<string, unknown> | null>(null);
  const active = useRef(true);
  const saving = useRef(false);
  useEffect(() => {
    active.current = true;
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !saving.current) onClose();
    };
    window.addEventListener("keydown", escape);
    return () => { active.current = false; window.removeEventListener("keydown", escape); };
  }, [onClose]);

  const save = async (selection: Record<string, unknown>) => {
    if (!active.current || saving.current) return;
    saving.current = true;
    setBusy(true);
    setError("");
    try {
      await setupChannel("feishu", { force: true, selection });
      if (active.current) { onComplete(); onClose(); }
    } catch (err) {
      if (active.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      saving.current = false;
      if (active.current) setBusy(false);
    }
  };

  return <div className="modal-overlay" role="presentation">
    <div className="modal-card" role="dialog" aria-modal="true" aria-labelledby="feishu-title">
      <div className="modal-header">
        <h3 id="feishu-title">{t("绑定飞书", "Connect Feishu")}</h3>
        <IconButton disabled={busy} onClick={onClose} aria-label={t("关闭", "Close")}><X size={16} /></IconButton>
      </div>
      <div className="modal-body">
        {error && <div role="alert" className="error-strip">{error}</div>}
        {manual ? <form id="feishu-manual" onSubmit={event => { event.preventDefault(); void save({ app_id: appId.trim(), app_secret: secret }); }}>
          <label className="form-field">App ID<input required value={appId} onChange={event => setAppId(event.target.value)} /></label>
          <label className="form-field">App Secret<input required type="password" autoComplete="off" value={secret} onChange={event => setSecret(event.target.value)} /></label>
        </form> : <QrAuthPanel key={attempt} channel="feishu" onError={setError} onConfirmed={value => { setAuthorized(value); void save(value); }} />}
      </div>
      <div className="modal-footer">
        <Button disabled={busy} onClick={() => { setError(""); setAuthorized(null); setManual(!manual); }}>
          {manual ? t("扫码绑定", "Scan QR") : t("使用已有应用", "Use existing app")}
        </Button>
        {manual ? <Button type="submit" form="feishu-manual" disabled={busy}>{t("保存", "Save")}</Button>
          : authorized && error ? <Button disabled={busy} onClick={() => void save(authorized)}>{t("重试保存", "Retry saving")}</Button>
          : <Button disabled={busy} onClick={() => { setError(""); setAttempt(value => value + 1); }}>{t("重新生成二维码", "New QR code")}</Button>}
      </div>
    </div>
  </div>;
}
