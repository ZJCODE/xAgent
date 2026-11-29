import { useEffect, useState, type ReactNode } from "react";
import { X } from "lucide-react";
import { useLocale } from "../context/LocaleContext";
import { classNames } from "../lib/format";
import { ConfirmDialog } from "./ConfirmDialog";
import { Button, IconButton } from "./ui";

export interface SetupWizardStep {
  id: string;
  label: string;
}

export interface SetupWizardShellProps {
  open: boolean;
  title: string;
  className?: string;
  subtitle: string;
  steps: SetupWizardStep[];
  stepIndex: number;
  loading?: boolean;
  submitting?: boolean;
  isDirty?: boolean;
  error?: string;
  submitLabel?: string;
  submitDisabled?: boolean;
  onClose: () => void;
  onBack: () => void;
  onNext: () => void;
  onSubmit: () => void;
  children: ReactNode;
}

export function SetupWizardShell({
  open,
  title,
  className,
  subtitle,
  steps,
  stepIndex,
  loading = false,
  submitting = false,
  isDirty = false,
  error = "",
  submitLabel,
  submitDisabled = false,
  onClose,
  onBack,
  onNext,
  onSubmit,
  children,
}: SetupWizardShellProps) {
  const { t } = useLocale();
  const [discardConfirmationOpen, setDiscardConfirmationOpen] = useState(false);
  const currentStep = steps[stepIndex] ?? steps[0];
  const isLastStep = stepIndex >= steps.length - 1;
  const isMultiStep = steps.length > 1;
  const resolvedSubmitLabel = submitLabel || t("保存", "Save");

  const requestClose = () => {
    if (submitting) return;
    if (isDirty) {
      setDiscardConfirmationOpen(true);
      return;
    }
    onClose();
  };

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || discardConfirmationOpen) return;
      event.preventDefault();
      requestClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [discardConfirmationOpen, isDirty, onClose, open, submitting]);

  if (!open) return null;

  return (
    <div className="modal-overlay" role="presentation">
      <div
        className={classNames("modal-card", "wizard-modal", className)}
        role="dialog"
        aria-modal="true"
        aria-labelledby="setup-wizard-title"
      >
        <div className="wizard-header-block">
          <div className="wizard-header-heading">
            <div>
              <h3 id="setup-wizard-title">{title}</h3>
              {isMultiStep ? (
                <p className="wizard-subtitle">
                  {t(
                    `第 ${stepIndex + 1} / ${steps.length} 步：${currentStep?.label || ""}`,
                    `Step ${stepIndex + 1} of ${steps.length}: ${currentStep?.label || ""}`,
                  )}
                </p>
              ) : subtitle ? (
                <p className="wizard-subtitle">{subtitle}</p>
              ) : null}
            </div>
            <IconButton
              type="button"
              onClick={requestClose}
              disabled={submitting}
              title={t("关闭", "Close setup")}
              aria-label={t("关闭", "Close setup")}
            >
              <X size={16} />
            </IconButton>
          </div>
          {isMultiStep ? (
            <div className="wizard-steps" aria-hidden="true">
              {steps.map((step, index) => (
                <span
                  key={step.id}
                  className={classNames(
                    "wizard-step-chip",
                    index === stepIndex && "active",
                    index < stepIndex && "done",
                  )}
                >
                  {step.label}
                </span>
              ))}
            </div>
          ) : null}
        </div>

        <div className="modal-body wizard-body">
          {loading ? <p>{t("正在读取配置选项…", "Loading setup options...")}</p> : null}
          {error ? <div className="error-strip">{error}</div> : null}
          {!loading ? children : null}
        </div>

        <div className="modal-footer">
          <Button type="button" variant="ghost" onClick={requestClose} disabled={submitting}>
            {t("取消", "Cancel")}
          </Button>
          <div className="modal-footer-actions">
            {stepIndex > 0 ? (
              <Button type="button" variant="secondary" onClick={onBack} disabled={submitting}>
                {t("上一步", "Back")}
              </Button>
            ) : null}
            {!isLastStep ? (
              <Button type="button" variant="primary" onClick={onNext} disabled={loading || submitting}>
                {t("下一步", "Next")}
              </Button>
            ) : (
              <Button
                type="button"
                variant="primary"
                onClick={() => void onSubmit()}
                disabled={loading || submitting || submitDisabled}
              >
                {submitting ? t("正在保存…", "Saving...") : resolvedSubmitLabel}
              </Button>
            )}
          </div>
        </div>
      </div>
      <ConfirmDialog
        open={discardConfirmationOpen}
        title={t("放弃未保存的修改？", "Discard unsaved setup?")}
        description={t("当前修改尚未保存，关闭后将会丢失。", "Your changes have not been saved and will be lost.")}
        confirmLabel={t("放弃修改", "Discard changes")}
        cancelLabel={t("继续编辑", "Keep editing")}
        onConfirm={() => {
          setDiscardConfirmationOpen(false);
          onClose();
        }}
        onCancel={() => setDiscardConfirmationOpen(false)}
      />
    </div>
  );
}
