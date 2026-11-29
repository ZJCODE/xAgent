import { useEffect, useRef, useState } from "react";
import { LoaderCircle, Play, Square } from "lucide-react";
import { useLocale } from "../context/LocaleContext";
import { getAgentVoiceSettings, previewAgentVoice, updateAgentVoiceSettings } from "../lib/api";
import { VoicePreviewPlayer, type VoicePreviewState } from "../lib/voicePreview";
import type { AgentEditSetupResponse, AgentVoiceSettings, VoicePreferences } from "../types";
import { SetupWizardShell } from "./SetupWizardShell";
import { WizardField } from "./WizardField";
import { Button, Switch } from "./ui";

const SPEED_MIN = 0.7;
const SPEED_MAX = 1.3;
const SPEED_PRESETS = [0.7, 0.85, 1, 1.15, 1.3];

function clampSpeed(value: number): number {
  if (!Number.isFinite(value)) return 1;
  return Math.min(SPEED_MAX, Math.max(SPEED_MIN, value));
}

export function VoiceSettingsDialog({
  onClose,
  onSaved,
}: {
  onClose: () => void;
  onSaved: (result: AgentEditSetupResponse) => void;
}) {
  const { t } = useLocale();
  const [settings, setSettings] = useState<AgentVoiceSettings | null>(null);
  const [voice, setVoice] = useState("");
  const [speed, setSpeed] = useState(1);
  const [interruptions, setInterruptions] = useState(false);
  const [wakeTerms, setWakeTerms] = useState("");
  const [sleepTerms, setSleepTerms] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [changingKey, setChangingKey] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [previewState, setPreviewState] = useState<VoicePreviewState>("idle");
  const [previewError, setPreviewError] = useState("");
  const preview = useRef<VoicePreviewPlayer | null>(null);

  const parsedWakeTerms = [...new Set(wakeTerms.split(/\r?\n/).map((term) => term.trim()).filter(Boolean))];
  const parsedSleepTerms = [...new Set(sleepTerms.split(/\r?\n/).map((term) => term.trim()).filter(Boolean))];
  const dirty = Boolean(
    settings &&
      (voice !== settings.voice ||
        speed !== settings.speed ||
        interruptions !== settings.interruptions ||
        JSON.stringify(parsedWakeTerms) !== JSON.stringify(settings.wake_terms) ||
        JSON.stringify(parsedSleepTerms) !== JSON.stringify(settings.sleep_terms) ||
        apiKey.trim()),
  );
  const speeds = [...new Set([...SPEED_PRESETS, clampSpeed(speed)])].sort((a, b) => a - b);

  useEffect(() => {
    let active = true;
    const player = new VoicePreviewPlayer(
      previewAgentVoice,
      (state) => {
        if (active) setPreviewState(state);
      },
      (message) => {
        if (active) setPreviewError(message);
      },
    );
    preview.current = player;
    return () => {
      active = false;
      player.stop();
      preview.current = null;
    };
  }, []);

  useEffect(() => {
    preview.current?.stop();
    setPreviewError("");
  }, [voice, speed, apiKey]);

  useEffect(() => {
    let cancelled = false;
    void getAgentVoiceSettings()
      .then((data) => {
        if (cancelled) return;
        setSettings(data);
        setVoice(data.voice);
        setSpeed(clampSpeed(data.speed));
        setInterruptions(data.interruptions);
        setWakeTerms(data.wake_terms.join("\n"));
        setSleepTerms(data.sleep_terms.join("\n"));
        setChangingKey(!data.has_api_key);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const save = async () => {
    if (!settings || saving || !dirty) return;
    if (!settings.has_api_key && !apiKey.trim()) {
      setError(t("请填写 Soniox API Key 以启用语音功能。", "Enter your Soniox API key to use voice."));
      return;
    }
    setSaving(true);
    preview.current?.stop();
    setError("");
    const changes: Partial<VoicePreferences> & { voice_api_key?: string } = {};
    if (apiKey.trim()) changes.voice_api_key = apiKey.trim();
    if (voice !== settings.voice) changes.voice = voice;
    if (speed !== settings.speed) changes.speed = speed;
    if (interruptions !== settings.interruptions) changes.interruptions = interruptions;
    if (JSON.stringify(parsedWakeTerms) !== JSON.stringify(settings.wake_terms)) changes.wake_terms = parsedWakeTerms;
    if (JSON.stringify(parsedSleepTerms) !== JSON.stringify(settings.sleep_terms)) changes.sleep_terms = parsedSleepTerms;
    try {
      const result = await updateAgentVoiceSettings(changes);
      onSaved(result);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setSaving(false);
    }
  };

  return (
    <SetupWizardShell
      open
      className="voice-settings-modal"
      title={t("语音与音色设置", "Voice Settings")}
      subtitle={t("网页与智能音箱共享同一套声音设定。", "Shared voice across browser and connected devices.")}
      steps={[{ id: "voice", label: t("语音", "Voice") }]}
      stepIndex={0}
      loading={loading}
      submitting={saving}
      isDirty={dirty}
      error={error}
      submitLabel={t("保存", "Save")}
      submitDisabled={!settings || !dirty}
      onClose={onClose}
      onBack={() => {}}
      onNext={() => {}}
      onSubmit={() => void save()}
    >
      {settings ? (
        <div className="voice-settings-fields">
          {changingKey ? (
            <WizardField
              label="Soniox API Key"
              hint={
                settings.has_api_key
                  ? t("留空则保留当前密钥。", "Leave blank to keep the current key.")
                  : t("只需配置一次即可开启语音识别与合成。", "You only need to set this once.")
              }
            >
              <input
                type="password"
                value={apiKey}
                autoComplete="off"
                spellCheck={false}
                onChange={(event) => setApiKey(event.target.value)}
                disabled={saving}
              />
            </WizardField>
          ) : (
            <div className="voice-service-status">
              <span>{t("语音服务密钥已就绪", "Soniox key configured")}</span>
              <Button type="button" variant="ghost" onClick={() => setChangingKey(true)}>
                {t("更换密钥", "Change key")}
              </Button>
            </div>
          )}

          <div className="voice-preference-row">
            <WizardField label={t("音色", "Voice")}>
              <select value={voice} onChange={(event) => setVoice(event.target.value)} disabled={saving}>
                {settings.voice_options.map((option) => (
                  <option key={option.id} value={option.id}>
                    {option.label || option.id}
                  </option>
                ))}
              </select>
            </WizardField>
            <WizardField label={t("语速", "Speed")}>
              <select value={speed} onChange={(event) => setSpeed(Number(event.target.value))} disabled={saving}>
                {speeds.map((value) => (
                  <option key={value} value={value}>
                    {value}×
                  </option>
                ))}
              </select>
            </WizardField>
          </div>

          <div className="voice-preview">
            <div className="voice-preview-controls">
              <Button
                type="button"
                variant="secondary"
                disabled={saving || (!settings.has_api_key && !apiKey.trim())}
                onClick={() =>
                  previewState === "idle"
                    ? void preview.current?.play({
                        voice,
                        speed,
                        ...(apiKey.trim() ? { voice_api_key: apiKey.trim() } : {}),
                      })
                    : preview.current?.stop()
                }
              >
                {previewState === "loading" ? (
                  <LoaderCircle size={14} className="voice-preview-spinner" />
                ) : previewState === "playing" ? (
                  <Square size={13} />
                ) : (
                  <Play size={14} />
                )}
                {previewState === "loading"
                  ? t("取消试听", "Cancel")
                  : previewState === "playing"
                    ? t("停止试听", "Stop")
                    : t("试听当前音色", "Preview voice")}
              </Button>
              <span className="voice-preview-hint" role="status">
                {previewState === "loading"
                  ? t("正在生成试听片段…", "Preparing sample…")
                  : previewState === "playing"
                    ? t("正在播放试听…", "Playing sample…")
                    : t("试听所选音色与语速效果。", "Try your current voice and speed.")}
              </span>
            </div>
            {previewError ? (
              <p className="voice-preview-error" role="alert">
                {previewError}
              </p>
            ) : null}
          </div>

          <div className="voice-interruptions-row">
            <div className="voice-interruptions-copy">
              <span>{t("允许开口打断回应", "Allow interruptions")}</span>
              <span className="voice-interruptions-hint" id="voice-interruptions-hint">
                {t("在智能体说话时开口即可打断并插话（建议佩戴耳机时开启）。", "Speak anytime to interrupt a reply.")}
              </span>
            </div>
            <Switch
              checked={interruptions}
              disabled={saving}
              ariaLabel={t("允许开口打断回应", "Allow interruptions")}
              ariaDescribedBy="voice-interruptions-hint"
              onChange={setInterruptions}
            />
          </div>

          <details className="task-advanced-details">
            <summary>{t("高级：智能音箱唤醒词与休眠词", "Advanced: Device wake & sleep words")}</summary>
            <div className="wizard-grid">
              <WizardField
                label={t("唤醒词（每行一个）", "Wake words")}
                hint={t("留空则房间设备听到的所有语音都进入对话。", "One phrase per line. Leave empty to treat all device speech as conversation.")}
              >
                <textarea
                  rows={3}
                  value={wakeTerms}
                  disabled={saving}
                  placeholder={t("例如：你好小禾", "One phrase per line")}
                  onChange={(event) => setWakeTerms(event.target.value)}
                />
              </WizardField>
              <WizardField
                label={t("休眠词（每行一个）", "Sleep words")}
                hint={t("说出匹配短语后结束当前免唤醒对话窗口。", "Closes the active conversation window when spoken.")}
              >
                <textarea
                  rows={3}
                  value={sleepTerms}
                  disabled={saving}
                  placeholder={t("例如：先休息吧", "One phrase per line")}
                  onChange={(event) => setSleepTerms(event.target.value)}
                />
              </WizardField>
            </div>
          </details>
        </div>
      ) : null}
    </SetupWizardShell>
  );
}
