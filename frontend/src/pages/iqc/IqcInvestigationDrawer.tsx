import { useRef, useState } from "react";
import { Alert, App, Button, Descriptions, Drawer, Input, Space, Typography } from "antd";
import { useTranslation } from "react-i18next";
import { Link, useNavigate } from "react-router-dom";
import {
  confirmInvestigation, handoffInvestigation, prepareInvestigation, type InvestigationPreview,
} from "../../api/iqcInvestigations";
import { useCapaCredentialIdentity, useCapaViewRequests } from "../../components/capa/useCapaViewRequests";

type Props = { id: string; allowHandoff: boolean };

export default function IqcInvestigationDrawer({ id, allowHandoff }: Props) {
  const credentials = useCapaCredentialIdentity();
  const identity = JSON.stringify([id, credentials.identity, allowHandoff]);
  return <InvestigationReview key={identity} id={id} identity={identity} current={credentials.current}
    allowHandoff={allowHandoff} />;
}

function InvestigationReview({ id, identity, current, allowHandoff }: Props & { identity: string; current: () => boolean }) {
  const { t } = useTranslation("iqc");
  const navigate = useNavigate();
  const { message } = App.useApp();
  const requests = useCapaViewRequests(identity, current);
  const busy = useRef(false);
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(false);
  const [preview, setPreview] = useState<InvestigationPreview>();
  const [reason, setReason] = useState("");

  async function run(action: "prepare" | "copy" | "handoff" = "prepare") {
    if (busy.current) return;
    busy.current = true;
    setOpen(true);
    setPending(true);
    setError(false);
    if (action === "prepare") {
      setPreview(undefined);
      setReason("");
    }
    const request = requests.begin();
    try {
      if (action === "handoff") {
        if (!allowHandoff || !preview?.can_handoff || !preview.facts.lot || !reason.trim()) return;
        const reportId = await handoffInvestigation(id, {
          version: preview.version, lot_no: preview.facts.lot, reason: reason.trim(),
        }, request.signal);
        if (request.current()) navigate(`/capa/${reportId}`);
      } else if (action === "copy" && preview) {
        const draft = await confirmInvestigation(id, preview.version, request.signal);
        if (!request.current()) return;
        try {
          await navigator.clipboard.writeText(draft);
          if (request.current()) message.success(t("investigation.copied"));
        } catch {
          if (request.current()) message.info(t("investigation.manualCopy"));
        }
      } else {
        const result = await prepareInvestigation(id, request.signal);
        if (request.current()) setPreview(result);
      }
    } catch {
      if (request.current()) {
        setPreview(undefined);
        setReason("");
        setError(true);
      }
    } finally {
      if (request.current()) {
        busy.current = false;
        setPending(false);
      }
      request.finish();
    }
  }

  function close() {
    requests.invalidate();
    busy.current = false;
    setPreview(undefined);
    setReason("");
    setPending(false);
    setError(false);
    setOpen(false);
  }

  return <>
    <Button onClick={() => void run()} disabled={pending}>{t("investigation.prepare")}</Button>
    <Drawer title={t("investigation.title")} open={open} onClose={close} loading={pending && !preview}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {error && <Alert showIcon type="warning" message={t("investigation.unavailable")} />}
        {error && <Button onClick={() => void run()}>{t("investigation.retry")}</Button>}
        {preview && <>
          <Typography.Title level={5}>{t("investigation.facts")}</Typography.Title>
          <Descriptions column={1} size="small" items={[
            { key: "part", label: t("investigation.part"), children: preview.facts.part ?? "—" },
            { key: "lot", label: t("investigation.lot"), children: preview.facts.lot ?? "—" },
            { key: "date", label: t("investigation.date"), children: preview.facts.inspection_date ?? "—" },
            { key: "observation", label: t("investigation.observation"), children: preview.facts.observation ?? "—" },
          ]} />
          {preview.facts.concession_recorded && <Alert type="info" message={t("investigation.concession")} />}
          <ul>{preview.records.map(record => <li key={record.number}>
            {t(record.is_reinspection ? "investigation.reinspection" : "investigation.original")} {record.number}
            {record.lot && ` · ${record.lot}`}
            {" · "}{t(`status.result.${record.outcome}`, { defaultValue: record.outcome })}
          </li>)}</ul>
          {preview.gaps.length > 0 && <Alert showIcon type="warning" message={t("investigation.gaps")}
            description={<ul>{preview.gaps.map(gap => <li key={gap}>{t(`investigation.gap.${gap}`)}</li>)}</ul>} />}
          <Typography.Text strong>{t(`investigation.step.${preview.next_step}`)}</Typography.Text>
          {preview.investigations.map(record => <Link key={record.href} to={record.href}>{record.number}</Link>)}
          {preview.d2_draft && <>
            <Typography.Title level={5}>{t("investigation.draft")}</Typography.Title>
            <Typography.Paragraph>{t("investigation.review")}</Typography.Paragraph>
            <Input.TextArea readOnly autoSize={{ minRows: 3 }} value={preview.d2_draft}
              aria-label={t("investigation.draft")} />
            <Button disabled={pending} onClick={() => void run("copy")}>
              {t("investigation.confirm")}
            </Button>
            {allowHandoff && preview.can_handoff && preview.facts.lot && <>
              <Alert type="info" showIcon message={t("investigation.handoffInfo", { lot: preview.facts.lot })} />
              <label htmlFor="iqc-handoff-reason">{t("investigation.reason")}</label>
              <Input.TextArea id="iqc-handoff-reason" value={reason} maxLength={1000} disabled={pending}
                onChange={event => setReason(event.target.value)} />
              <Button type="primary" disabled={pending || !reason.trim()} onClick={() => void run("handoff")}>
                {t("investigation.handoff")}
              </Button>
            </>}
          </>}
        </>}
      </Space>
    </Drawer>
  </>;
}
