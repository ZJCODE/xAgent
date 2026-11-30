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
