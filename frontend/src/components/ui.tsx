import { useEffect, type ButtonHTMLAttributes, type HTMLAttributes, type InputHTMLAttributes, type ReactNode } from "react";
import { ArrowLeft, Download, Search, X } from "lucide-react";
import { classNames } from "../lib/format";

type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
}

export function Button({ className, variant = "secondary", ...props }: ButtonProps) {
  return <button className={classNames("ui-button", `ui-button-${variant}`, className)} {...props} />;
}

export function IconButton({ className, ...props }: ButtonProps) {
  return <Button className={classNames("ui-icon-button", className)} variant={props.variant || "ghost"} {...props} />;
}

export function StatusBadge({
  children,
  tone = "neutral",
  className,
  ...rest
}: {
  children: ReactNode;
  tone?: "neutral" | "good" | "info" | "danger" | "muted";
  className?: string;
} & Omit<HTMLAttributes<HTMLSpanElement>, "className" | "children">) {
  return (
    <span className={classNames("status-badge", `status-badge-${tone}`, className)} {...rest}>
      {children}
    </span>
  );
}

export function PageShell({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={classNames("page-shell", className)}>{children}</div>;
}

export function PageToolbar({
  title,
  subtitle,
  actions,
  backLabel,
  onBack,
  leading,
}: {
  title: string;
  subtitle?: ReactNode;
  actions?: ReactNode;
  backLabel?: string;
  onBack?: () => void;
  leading?: ReactNode;
}) {
  return (
    <section className="page-toolbar">
      <div className="page-title-block">
        {onBack ? (
          <button type="button" className="page-back-link" onClick={onBack}>
            <ArrowLeft size={14} aria-hidden="true" />
            <span>{backLabel || "Back"}</span>
          </button>
        ) : null}
        <div className="page-title-row">
          <h2>{title}</h2>
          {leading}
        </div>
        {subtitle ? <p>{subtitle}</p> : null}
      </div>
      {actions ? <div className="page-toolbar-actions">{actions}</div> : null}
    </section>
  );
}

export function Panel({
  children,
  className,
  compact = false,
}: {
  children: ReactNode;
  className?: string;
  compact?: boolean;
}) {
  return <section className={classNames("ui-panel", compact && "ui-panel-compact", className)}>{children}</section>;
}

export function PanelHeader({
  title,
  meta,
  actions,
}: {
  title: ReactNode;
  meta?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className="panel-header">
      <div className="panel-header-copy">
        <h3>{title}</h3>
        {meta ? <span>{meta}</span> : null}
      </div>
      {actions ? <div className="panel-header-actions">{actions}</div> : null}
    </div>
  );
}

export function SearchField({
  value,
  onChange,
  onSubmit,
  onClear,
  placeholder,
}: Pick<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange" | "placeholder"> & {
  onSubmit: () => void;
  onClear?: () => void;
}) {
  const hasValue = Boolean(String(value ?? "").length);
  return (
    <div className="search-field">
      <Search size={15} className="search-field-icon" aria-hidden="true" />
      <input
        type="search"
        value={value}
        placeholder={placeholder}
        aria-label={placeholder || "Search"}
        onChange={onChange}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            onSubmit();
          }
          if (event.key === "Escape" && hasValue && onClear) {
            event.preventDefault();
            onClear();
          }
        }}
      />
      {hasValue && onClear ? (
        <button
          type="button"
          className="search-field-clear"
          onClick={onClear}
          title="Clear search"
          aria-label="Clear search"
        >
          <X size={13} />
        </button>
      ) : null}
    </div>
  );
}

export function SegmentedControl<T extends string>({
  value,
  options,
  onChange,
  ariaLabel,
  className,
}: {
  value: T;
  options: Array<{ value: T; label: ReactNode; badge?: ReactNode }>;
  onChange: (value: T) => void;
  ariaLabel: string;
  className?: string;
}) {
  return (
    <div className={classNames("segmented-control", className)} role="tablist" aria-label={ariaLabel}>
      {options.map((option) => {
        const selected = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            role="tab"
            aria-selected={selected}
            className={classNames("segmented-option", selected && "active")}
            onClick={() => onChange(option.value)}
          >
            <span>{option.label}</span>
            {option.badge !== undefined ? <b className="segmented-badge">{option.badge}</b> : null}
          </button>
        );
      })}
    </div>
  );
}

export function Switch({
  checked,
  onChange,
  disabled = false,
  ariaLabel,
  ariaDescribedBy,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  ariaLabel: string;
  ariaDescribedBy?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      aria-describedby={ariaDescribedBy}
      disabled={disabled}
      className={classNames("ui-switch", checked && "is-checked")}
      onClick={() => onChange(!checked)}
    >
      <span className="ui-switch-thumb" aria-hidden="true" />
    </button>
  );
}

export function ImageLightbox({
  src,
  alt = "",
  onClose,
}: {
  src: string | null;
  alt?: string;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!src) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [src, onClose]);

  if (!src) return null;

  return (
    <div className="lightbox-overlay" role="dialog" aria-modal="true" aria-label={alt || "Image preview"} onClick={onClose}>
      <div className="lightbox-toolbar" onClick={(event) => event.stopPropagation()}>
        {alt ? <span className="lightbox-caption">{alt}</span> : <span />}
        <div className="lightbox-actions">
          <a href={src} download={alt || "image"} target="_blank" rel="noreferrer" className="lightbox-button" title="Download image">
            <Download size={16} />
          </a>
          <button type="button" className="lightbox-button" onClick={onClose} title="Close preview" aria-label="Close preview">
            <X size={18} />
          </button>
        </div>
      </div>
      <div className="lightbox-stage" onClick={(event) => event.stopPropagation()}>
        <img src={src} alt={alt} className="lightbox-image" />
      </div>
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  children,
  className,
}: {
  icon?: ReactNode;
  title: string;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <div className={classNames("empty-state", className)}>
      {icon ? <div className="empty-state-icon">{icon}</div> : null}
      <p>{title}</p>
      {children ? <div className="empty-state-body">{children}</div> : null}
    </div>
  );
}

export function BrowserLayout({
  sidebar,
  children,
  hasSelection = false,
  onBack,
  backLabel = "All items",
}: {
  sidebar: ReactNode;
  children: ReactNode;
  hasSelection?: boolean;
  onBack?: () => void;
  backLabel?: string;
}) {
  return (
    <div className={classNames("browser-layout", hasSelection && "has-selection")}>
      <aside className="browser-sidebar">{sidebar}</aside>
      <main className="browser-content">
        {hasSelection && onBack ? (
          <div className="browser-mobile-back">
            <button type="button" className="browser-mobile-back-button" onClick={onBack}>
              <ArrowLeft size={15} aria-hidden="true" />
              <span>{backLabel}</span>
            </button>
          </div>
        ) : null}
        <div className="browser-content-inner">{children}</div>
      </main>
    </div>
  );
}
