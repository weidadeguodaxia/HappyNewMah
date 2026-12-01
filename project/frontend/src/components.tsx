import type { ReactNode } from "react";
import { Code2, Layers3, type LucideIcon } from "lucide-react";
const iconProps = { size: 18, strokeWidth: 1.7 };
export function Mark({ small = false }: { small?: boolean }) {
  return (
    <span className={`brand-mark ${small ? "small" : ""}`}>
      <Code2 size={small ? 19 : 25} strokeWidth={1.8} />
    </span>
  );
}
export function Badge({
  children,
  tone = "neutral",
}: {
  children: ReactNode;
  tone?: string;
}) {
  return (
    <span className={`badge ${tone}`}>
      <i />
      {children}
    </span>
  );
}
export function Button({
  children,
  icon: Icon,
  onClick,
  primary = false,
  disabled = false,
  className = "",
  type = "button",
  title,
}: {
  children: ReactNode;
  icon?: LucideIcon;
  onClick?: () => void;
  primary?: boolean;
  disabled?: boolean;
  className?: string;
  type?: "button" | "submit";
  title?: string;
}) {
  return (
    <button
      type={type}
      title={title}
      className={`button ${primary ? "primary" : ""} ${className}`}
      disabled={disabled}
      onClick={onClick}
    >
      {Icon && <Icon {...iconProps} />}
      <span>{children}</span>
    </button>
  );
}
export function Empty({
  title,
  description,
  icon: Icon = Layers3,
  children,
}: {
  title: string;
  description: string;
  icon?: LucideIcon;
  children?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <span className="empty-icon">
        <Icon size={30} strokeWidth={1.2} />
      </span>
      <h3>{title}</h3>
      <p>{description}</p>
      {children}
    </div>
  );
}

export function Stat({
  label,
  value,
  icon: Icon,
  detail,
  green = false,
}: {
  label: string;
  value: string | number;
  icon: LucideIcon;
  detail: string;
  green?: boolean;
}) {
  return (
    <article className="stat-card">
      <div>
        <span>{label}</span>
        <Icon size={17} strokeWidth={1.5} />
      </div>
      <strong className={green ? "green-value" : ""}>
        {value}
        <span>{typeof value === "number" ? "个" : ""}</span>
      </strong>
      <small>
        {green && <span className="online-dot" />}
        {detail}
      </small>
    </article>
  );
}
