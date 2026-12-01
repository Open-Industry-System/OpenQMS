interface StatusBadgeProps {
  status: string;
  children?: React.ReactNode;
  className?: string;
  style?: React.CSSProperties;
}

/**
 * LED-style status badge.
 * Maps common business states to visual semantics: draft, in progress, success/approved, warning/rework, error/high risk, info/neutral.
 */
export default function StatusBadge({ status, children, className, style }: StatusBadgeProps) {
  const normalized = (status || "").toLowerCase();

  let variant = "draft";
  switch (normalized) {
    case "approved":
    case "closed":
    case "resolved":
    case "done":
    case "completed":
    case "ok":
    case "pass":
      variant = "success";
      break;
    case "in_review":
    case "rework":
    case "pending":
    case "processing":
    case "open":
      variant = "warning";
      break;
    case "high":
    case "fatal":
    case "critical":
    case "error":
    case "failed":
    case "reject":
    case "overdue":
      variant = "error";
      break;
    case "medium":
    case "normal":
    case "info":
      variant = "info";
      break;
  }

  return (
    <span className={`qf-status qf-status--${variant} ${className || ""}`} style={style}>
      {children || status}
    </span>
  );
}
