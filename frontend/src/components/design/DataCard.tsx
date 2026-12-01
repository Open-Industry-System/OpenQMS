import type { ReactNode } from "react";

interface DataCardProps {
  title: ReactNode;
  extra?: ReactNode;
  children: ReactNode;
  className?: string;
  style?: React.CSSProperties;
  onClick?: () => void;
  noPadding?: boolean;
  elevated?: boolean;
}

/**
 * Unified data card container.
 * Title with an accent bar on the left, optional elevated style.
 */
export default function DataCard({
  title,
  extra,
  children,
  className,
  style,
  onClick,
  noPadding,
  elevated,
}: DataCardProps) {
  return (
    <div className={`qf-card ${elevated ? "qf-card-elevated" : ""} ${className || ""}`} style={style} onClick={onClick}>
      <div className="qf-card__header">
        <h3 className="qf-card__title">{title}</h3>
        {extra ? <div>{extra}</div> : null}
      </div>
      <div className={`qf-card__body ${noPadding ? "qf-card__body--flush" : ""}`}>
        {children}
      </div>
    </div>
  );
}
