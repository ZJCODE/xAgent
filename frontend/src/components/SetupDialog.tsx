import { useEffect, useState, type ReactNode } from "react";
import { X } from "lucide-react";
import { useLocale } from "../context/LocaleContext";
import { classNames } from "../lib/format";
import { ConfirmDialog } from "./ConfirmDialog";
import { Button, IconButton } from "./ui";

interface SetupDialogProps {
  open: boolean;
  title: string;
  className?: string;
  subtitle?: string;
  creating?: boolean;
  loading?: boolean;
  submitting?: boolean;
  isDirty?: boolean;
  error?: string;
  submitDisabled?: boolean;
  onClose: () => void;
  onSubmit: () => void;
  children: ReactNode;
}

export function SetupDialog({
  open,
  title,
  className,
  subtitle,
  creating = false,
  loading = false,
  submitting = false,
  isDirty = false,
  error = "",
  submitDisabled = false,
  onClose,
  onSubmit,
  children,
}: SetupDialogProps) {
  const { t } = useLocale();
  const [discardConfirmationOpen, setDiscardConfirmationOpen] = useState(false);
  const Card = creating ? "form" : "div";
  const titleId = creating ? "create-agent-title" : "setup-wizard-title";
  const closeLabel = creating ? t("关闭", "Close") : t("关闭", "Close setup");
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
    <div className="modal-overlay" role="presentation" onMouseDown={creating ? requestClose : undefined}>
      <Card
        onMouseDown={creating ? event => event.stopPropagation() : undefined}
        onSubmit={creating ? event => {
          event.preventDefault();
          if (!loading && !submitting && !submitDisabled) onSubmit();
        } : undefined}
        className={classNames("modal-card", "wizard-modal", className)}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
      >
        <div className="wizard-header-block">
          <div className="wizard-header-heading">
            <div>
              <h3 id={titleId}>{title}</h3>
              {subtitle ? (
                <p className="wizard-subtitle">{subtitle}</p>
              ) : null}
            </div>
            <IconButton
              type="button"
              onClick={requestClose}
              disabled={submitting}
              title={closeLabel}
              aria-label={closeLabel}
            >
              <X size={16} />
            </IconButton>
          </div>
        </div>

        <div className="modal-body wizard-body">
          {loading ? <p className={creating ? "wizard-hint" : undefined}>{t("正在读取配置选项…", "Loading setup options...")}</p> : null}
          {error ? <div className="error-strip">{error}</div> : null}
          {!loading ? children : null}
        </div>

        <div className="modal-footer">
          <Button type="button" variant="ghost" onClick={requestClose} disabled={submitting}>
            {t("取消", "Cancel")}
          </Button>
          <div className="modal-footer-actions">
            <Button
              type={creating ? "submit" : "button"}
              variant="primary"
              onClick={creating ? undefined : onSubmit}
              disabled={loading || submitting || submitDisabled}
            >
              {creating
                ? (submitting ? t("创建中…", "Creating...") : t("创建", "Create"))
                : (submitting ? t("正在保存…", "Saving...") : t("保存", "Save"))}
            </Button>
          </div>
        </div>
      </Card>
      <ConfirmDialog
        open={discardConfirmationOpen}
        title={creating ? t("放弃未保存的内容？", "Discard changes?") : t("放弃未保存的修改？", "Discard unsaved setup?")}
        description={creating ? t("当前填写的信息尚未保存。", "Your entered information has not been saved.") : t("当前修改尚未保存，关闭后将会丢失。", "Your changes have not been saved and will be lost.")}
        confirmLabel={creating ? t("放弃", "Discard") : t("放弃修改", "Discard changes")}
        cancelLabel={creating ? undefined : t("继续编辑", "Keep editing")}
        onConfirm={() => {
          setDiscardConfirmationOpen(false);
          onClose();
        }}
        onCancel={() => setDiscardConfirmationOpen(false)}
      />
    </div>
  );
}
