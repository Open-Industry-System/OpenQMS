import type { ReactNode } from "react";

interface PageShellProps {
  title: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  fullHeight?: boolean;
}

/**
 * Unified page shell: title area + actions area + scrollable content area.
 * All new pages should prefer this component for consistent header spacing and dividers.
 */
export default function PageShell({
  title,
  subtitle,
  actions,
  children,
  className,
  fullHeight,
}: PageShellProps) {
  return (
    <div className={`qf-page ${className || ""}`} style={fullHeight ? { height: "100%" } : undefined}>
      <div className="qf-page__header">
        <div>
          <h1 className="qf-page__title">{title}</h1>
          {subtitle ? <div className="qf-page__subtitle">{subtitle}</div> : null}
        </div>
        {actions ? <div style={{ display: "flex", gap: 8, alignItems: "center" }}>{actions}</div> : null}
      </div>
      <div className="qf-page__body">{children}</div>
    </div>
  );
}
