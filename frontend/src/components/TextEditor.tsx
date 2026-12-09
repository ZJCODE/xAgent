import { Edit3, Eye, RotateCcw, Save } from "lucide-react";
import { useLocale } from "../context/LocaleContext";
import { Button, IconButton } from "./ui";
import type { KeyboardEvent } from "react";

interface TextEditorProps {
  value: string;
  path: string;
  onChange?: (value: string) => void;
  onSave?: () => void;
}

function saveShortcut(event: KeyboardEvent<HTMLTextAreaElement>, onSave?: () => void) {
  if (!onSave || event.key.toLowerCase() !== "s" || (!event.metaKey && !event.ctrlKey)) return;
  event.preventDefault();
  onSave();
}

export function TextEditor({ value, path, onChange, onSave }: TextEditorProps) {
  return (
    <textarea
      className="skill-text-editor"
      aria-label={`Edit ${path}`}
      value={value}
      spellCheck={false}
      onChange={(event) => onChange?.(event.target.value)}
      onKeyDown={(event) => saveShortcut(event, onSave)}
    />
  );
}

export function FileEditorActions({ viewMode, onModeChange, editLabel, dirty, saving, saveDisabled, onSave, onDiscard }: {
  viewMode: "edit" | "preview";
  onModeChange: (mode: "edit" | "preview") => void;
  editLabel: string;
  dirty: boolean;
  saving: boolean;
  saveDisabled?: boolean;
  onSave: () => void;
  onDiscard: () => void;
}) {
  const { t } = useLocale();
  return (
    <>
      <Button
        type="button"
        variant={viewMode === "preview" ? "primary" : "ghost"}
        onClick={() => onModeChange("preview")}
      >
        <Eye size={14} />
        {t("预览", "Preview")}
      </Button>
      <Button
        type="button"
        variant={viewMode === "edit" ? "primary" : "ghost"}
        onClick={() => onModeChange("edit")}
      >
        <Edit3 size={14} />
        {editLabel}
      </Button>
      {dirty ? (
        <>
          <Button type="button" variant="primary" disabled={saving || saveDisabled} onClick={onSave}>
            <Save size={14} />
            {saving ? t("保存中…", "Saving...") : t("保存", "Save")}
          </Button>
          <IconButton
            type="button"
            disabled={saving}
            onClick={onDiscard}
            title={t("放弃修改", "Discard changes")}
          >
            <RotateCcw size={15} />
          </IconButton>
        </>
      ) : null}
    </>
  );
}
