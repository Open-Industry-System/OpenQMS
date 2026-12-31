import { Alert, Descriptions, Divider, Space, Tag } from "antd";
import { useTranslation } from "react-i18next";
import type { ProductionTrace } from "../../types/erp";
import { formatDateTime } from "../../utils/dateTime";

export default function ProductionEvidence({ trace }: { trace: ProductionTrace }) {
  const { t } = useTranslation("erp");
  if (!trace.groups.length) return <Alert type="info" showIcon message={t("production.empty")} />;
  return <>
    {trace.groups.map(group => {
      const key = JSON.stringify([group.factory_id, group.product_line_code, group.material_code]);
      const pending = group.gaps.length > 0 || group.sync.some(s => s.state !== "current");
      const labels = new Map(group.facts.map(f => [f.source_id, f.fields.order_no ?? f.fields.po_number]));
      return <section key={key} style={{ overflowWrap: "anywhere" }}>
        <h3>{[trace.lot_no, group.material_code, group.product_line_code].filter(Boolean).join(" · ")}</h3>
        <Alert type={pending ? "warning" : "info"} showIcon
          message={t(pending ? "production.incomplete" : "production.scope")}
          description={group.gaps.length ? <ul>{group.gaps.map((gap, i) => <li key={i}>{gap}</li>)}</ul> : null}
        />
        <h4>{t("production.sync")}</h4>
        <Space wrap size={[4, 8]}>
          {group.sync.map(s => <Tag key={s.connection_id + s.data_type}>
            {s.system} · {t(`production.types.${s.data_type}`)} · {t(`production.states.${s.state}`)}
          </Tag>)}
        </Space>
        <h4>{t("production.found")}</h4>
        {group.facts.map(f => <Descriptions bordered size="small" key={[f.kind, f.source_id, f.parent_id].join("-")}
          column={{ xs: 1, sm: 2, md: 2, lg: 3, xl: 3, xxl: 4 }} style={{ marginBottom: 12 }}>
          <Descriptions.Item span="filled" label={t(`production.kinds.${f.kind}`)}>
            {f.parent_id && <Tag>{labels.get(f.parent_id)}</Tag>}
            <Space wrap size={[16, 4]}>
              {Object.entries(f.fields).map(([name, value]) => <span key={name}>
                {t(`production.fields.${name}`)} <strong>
                  {name.endsWith("_at") || name.startsWith("effective_") ? formatDateTime(String(value))
                    : name === "result" ? t(`production.results.${value}`) : value}
                </strong>
              </span>)}
            </Space>
          </Descriptions.Item>
        </Descriptions>)}
        {group.lessons.length > 0 && <>
          <h4>{t("production.history")}</h4>
          {group.lessons.map(l => <Alert type="info" key={l.entry_id} style={{ marginBottom: 12 }}
            message={t("production.match", { document: l.document_no, symptom: l.symptom, part: group.material_code })}
            description={<>
              <div>{t("production.action")} · {l.action}</div>
              <div>{t("production.verification")} · {l.verification}</div>
              <div>{t("production.caution")}</div>
            </>}
          />)}
        </>}
        <details>
          <summary style={{ cursor: "pointer" }}>{t("production.sources")}</summary>
          {group.facts.map(f => <p key={f.version}>
            {t(`production.kinds.${f.kind}`)} · {f.source_id} · {f.version}
            {f.updated_at && ` · ${formatDateTime(f.updated_at)}`}
            {f.connection_id && ` · ${f.connection_id}`}
          </p>)}
          {group.sync.map(s => <p key={s.connection_id + s.data_type}>
            {s.system} · {t(`production.types.${s.data_type}`)} · {s.connection_id} · {s.job_id}
            {s.completed_at && ` · ${formatDateTime(s.completed_at)}`}
          </p>)}
          {group.lessons.map(l => <p key={l.entry_id}>
            {l.document_no} · {l.report_id} · {l.revision}<br />
            {t("production.entry")} · {l.entry_id} · {l.content_hash}<br />
            {t("production.kinds.defect")} · {l.evidence_id}
          </p>)}
        </details>
        <Divider />
      </section>;
    })}
  </>;
}
