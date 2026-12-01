import { DownOutlined, InfoCircleOutlined, UpOutlined } from "@ant-design/icons";

export interface GuidanceField {
  name: string;
  desc: string;
}

interface GuidancePanelProps {
  title: string;
  collapsed: boolean;
  onToggle: () => void;
  toggleLabel: string;
  purposeLabel: string;
  purpose: string;
  pointsLabel: string;
  points: string;
  fieldsLabel: string;
  fields: GuidanceField[];
  exampleLabel: string;
  example: string;
}

/**
 * Collapsible guidance block shown above each wizard step (PFMEA + DFMEA).
 * Compact, clearly separated from the form below; fields are laid out in a
 * responsive grid so long German texts stay readable.
 */
export default function GuidancePanel(props: GuidancePanelProps) {
  const { collapsed, onToggle } = props;
  return (
    <section
      aria-expanded={!collapsed}
      aria-label={props.title}
      style={{
        background: "var(--qf-bg-panel)",
        border: "1px solid var(--qf-border)",
        borderLeft: "3px solid var(--qf-primary)",
        borderRadius: "var(--qf-radius-md)",
        marginBottom: "var(--qf-space-lg)",
      }}
    >
      <header
        style={{
          display: "flex",
          alignItems: "center",
          gap: 10,
          padding: "10px 16px",
          background: "var(--qf-primary-dim)",
          borderBottom: collapsed ? "none" : "1px solid var(--qf-divider)",
        }}
      >
        <InfoCircleOutlined style={{ color: "var(--qf-primary)", fontSize: 16 }} aria-hidden />
        <h3 style={{ margin: 0, flex: 1, fontSize: 14, fontWeight: 600, color: "var(--qf-text-primary)" }}>
          {props.title}
        </h3>
        <a
          onClick={onToggle}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              onToggle();
            }
          }}
          style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13, whiteSpace: "nowrap" }}
        >
          {collapsed ? <DownOutlined aria-hidden /> : <UpOutlined aria-hidden />}
          {props.toggleLabel}
        </a>
      </header>

      {!collapsed && (
        <div style={{ padding: "12px 16px 14px", fontSize: 13, lineHeight: 1.6, color: "var(--qf-text-primary)" }}>
          <p style={{ margin: "0 0 6px" }}>
            <strong>{props.purposeLabel}: </strong>
            {props.purpose}
          </p>
          <p style={{ margin: "0 0 10px" }}>
            <strong>{props.pointsLabel}: </strong>
            {props.points}
          </p>

          {props.fields.length > 0 && (
            <div style={{ marginBottom: 10 }}>
              <div style={{ fontWeight: 600, marginBottom: 6 }}>{props.fieldsLabel}:</div>
              <dl
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))",
                  gap: 8,
                  margin: 0,
                }}
              >
                {props.fields.map((f, i) => (
                  <div
                    key={i}
                    style={{
                      padding: "8px 10px",
                      background: "var(--qf-bg-elevated)",
                      border: "1px solid var(--qf-divider)",
                      borderRadius: "var(--qf-radius-sm)",
                    }}
                  >
                    <dt style={{ fontWeight: 600, color: "var(--qf-primary)" }}>{f.name}</dt>
                    <dd style={{ margin: 0, color: "var(--qf-text-secondary)" }}>{f.desc}</dd>
                  </div>
                ))}
              </dl>
            </div>
          )}

          <p style={{ margin: 0, color: "var(--qf-text-secondary)" }}>
            <strong>{props.exampleLabel}: </strong>
            {props.example}
          </p>
        </div>
      )}
    </section>
  );
}
