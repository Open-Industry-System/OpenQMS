import { useEffect, useRef, useState } from "react";
import { Card, List, Tag, Button, Checkbox, Form, Input, Space, App, Typography, Spin, Upload, Select } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { listVerifications, createVerification, updateVerification } from "../../api/capa";
import { getFMEA } from "../../api/fmea";
import { useCapaChildRequests } from "./useCapaViewRequests";
import type { Verification, VerificationConclusion } from "../../types";

import "./D4VerificationCard.css";

const { Option } = Select;

interface Props {
  capaId: string;
  canEdit: boolean;
  currentRootCause: string | null;
  rootPending?: boolean;
  fmeaRefId: string | null;
  processStep?: string;
  canDeclareSource?: boolean;
}

interface CauseOption {
  id: string;
  name: string;
}

export default function D4VerificationCard({ capaId, canEdit, currentRootCause, rootPending, fmeaRefId, processStep, canDeclareSource }: Props) {
  const { t } = useTranslation("capa");
  const requests = useCapaChildRequests(capaId, [canEdit, fmeaRefId, currentRootCause, canDeclareSource, processStep]);
  const { message } = App.useApp();
  const navigate = useNavigate();
  const reloadRequest=useRef<{cancel:()=>void}|null>(null);
  const reloadSequence=useRef(0);
  const [items, setItems] = useState<Verification[]>([]);
  const [loading, setLoading] = useState(false);
  const [showForm, setShowForm] = useState(false);
  const [draftId, setDraftId] = useState<string>();
  const draft = items.find(row => row.verification_id === draftId && row.conclusion === "pending");
  const [otherRoot, setOtherRoot] = useState(false);
  const savedRoot = (draft?.root_cause_text ?? currentRootCause)?.trim();
  const useSavedRoot = !!savedRoot && !otherRoot;
  const [form] = Form.useForm();
  const hasReference = !!Form.useWatch("evidence_reference", form)?.trim();
  const [causeOptions, setCauseOptions] = useState<CauseOption[]>([]);
  const [selectedCause, setSelectedCause] = useState<string | undefined>(undefined);
  const [declaresSourceCoverage, setDeclaresSourceCoverage] = useState(false);
  // Per-row Cause edit: verification_id currently being edited, value is node id or undefined (clear).
  const [editingCauseVid, setEditingCauseVid] = useState<string | null>(null);
  const [editCauseValue, setEditCauseValue] = useState<string | undefined>(undefined);

  useEffect(() => {
    if (draftId && !draft) {
      setShowForm(false);
      setDraftId(undefined);
    }
  }, [draftId, draft]);

  useEffect(() => {
    setItems([]); setDraftId(undefined); setShowForm(false); setSelectedCause(undefined);
    setDeclaresSourceCoverage(false);
    setEditingCauseVid(null); setEditCauseValue(undefined);
  }, [requests]);

  const reload = async (mode: "foreground" | "poll" = "foreground") => {
    // Polls and mutation reloads share this latest-read owner. An older admitted
    // response must never restore content after a newer read denies authority.
    reloadRequest.current?.cancel();
    const request = requests.begin();
    reloadRequest.current=request;
    const sequence=++reloadSequence.current;
    const current=()=>request.current()&&reloadRequest.current===request&&reloadSequence.current===sequence;
    if (!current()) {request.finish();return;}
    if (mode === "foreground") setLoading(true);
    try {
      const rows = await listVerifications(capaId, request.signal);
      if (current()) setItems(rows);
    } catch(error) {
      if(current()) {
        setItems([]);setShowForm(false);setEditingCauseVid(null);setEditCauseValue(undefined);setLoading(false);
        const status=(error as {response?:{status?:number}})?.response?.status;
        if(status&&[401,403,404,409].includes(status)){
          setCauseOptions([]);setSelectedCause(undefined);
          // Also invalidate any pending source-node detail read and writes.
          requests.invalidate();
        }
        message.error(t("d4.verificationLoadFailed"));
      }
    } finally {if(current())setLoading(false);request.finish();}
  };
  useEffect(() => {
    void reload();
    const timer = setInterval(() => void reload("poll"), 2000);
    return()=>{clearInterval(timer);++reloadSequence.current;reloadRequest.current?.cancel();};
    /* eslint-disable-line react-hooks/exhaustive-deps */
  }, [capaId, requests]);

  useEffect(() => {
    const request = requests.begin();
    setCauseOptions([]);
    if (!fmeaRefId) { request.finish(); return; }
    getFMEA(fmeaRefId, request.signal)
      .then((doc) => {
        if (!request.current()) return;
        const nodes = doc.graph_data?.nodes ?? [];
        setCauseOptions(nodes.filter((n: { type?: string }) => n.type === "FailureCause")
          .map((n: { id: string; name?: string }) => ({ id: n.id, name: n.name || n.id })));
      })
      .catch(() => { if (request.current()) setCauseOptions([]); }).finally(request.finish);
    return request.cancel;
  }, [fmeaRefId, requests]);

  const hasProcessEvidence = (item: Verification) => !!processStep && item.evidence_attachments.some(entry =>
    entry.process_step === processStep && String(entry.reference || entry.url || "").trim()
    && (entry.cause_type === "occurrence" || entry.cause_type === "escape"));
  const needsProcessEvidence = !!processStep && !(draft && hasProcessEvidence(draft));
  const needsDetails = (item: Verification, conclusion: VerificationConclusion) =>
    !item.method || !item.result?.trim() || (conclusion === "passed" && !!processStep && !hasProcessEvidence(item));

  function openForm(record?: Verification) {
    setDraftId(record?.verification_id);
    setSelectedCause(undefined);
    setDeclaresSourceCoverage(false);
    setOtherRoot(false);
    setShowForm(true);
  }

  const submitVerification = async (conclusion: VerificationConclusion) => {
    if (!canEdit || rootPending || (draftId && !draft)) return;
    const values = form.getFieldsValue();
    const root = useSavedRoot ? savedRoot : values.root_cause_text?.trim();
    const reference = values.evidence_reference?.trim();
    const errors: { name: string; errors: string[] }[] = [];
    if (!root) errors.push({ name: "root_cause_text", errors: [t("d4.rootRequired")] });
    if (conclusion !== "pending") {
      if (!values.method) errors.push({ name: "method", errors: [t("d4.chooseMethod")] });
      if (!values.result?.trim()) errors.push({ name: "result", errors: [t("d4.enterResult")] });
    }
    if (values.cause_type && !reference && !(conclusion === "passed" && needsProcessEvidence)) {
      errors.push({ name: "evidence_reference", errors: [t("d4.typeNeedsReference")] });
    }
    if (conclusion === "passed" && needsProcessEvidence) {
      if (!values.cause_type) errors.push({ name: "cause_type", errors: [t("d4.chooseType")] });
      if (!reference) errors.push({ name: "evidence_reference", errors: [t("d4.needReference")] });
    }
    if (errors.length) {
      form.setFields(errors);
      form.getFieldInstance(errors[0].name)?.focus();
      return;
    }
    const request = requests.begin();
    if (!request.current()) return;
    const evidence: Record<string, unknown>[] = (values.evidence || []).map((f: any) => ({ filename: f.name, size: f.size }));
    if (reference) evidence.push({ reference, process_step: processStep || values.evidence_step?.trim(), cause_type: values.cause_type });
    const source_ref =
      fmeaRefId && selectedCause
        ? { fmea_id: fmeaRefId, cause_node_id: selectedCause }
        : null;
    const declareSource = !draft && canDeclareSource && declaresSourceCoverage && source_ref && useSavedRoot
      && conclusion === "passed";
    try {
      const details = { method: values.method, result: values.result, conclusion };
      const verification = draft
        ? await updateVerification(capaId, draft.verification_id, {
            ...details,
            ...(evidence.length ? { evidence_attachments: [...draft.evidence_attachments, ...evidence] } : {}),
          }, request.signal)
        : await createVerification(capaId, {
            ...details, root_cause_text: root, evidence_attachments: evidence, source_ref,
            ...(declareSource ? { source_declaration: { declares_complete_coverage: true } } : {}),
          }, request.signal);
      if (!request.current()) return;
      message.success(t("d4.verificationSaved"));
      if (declareSource && !verification.source_proof_issued) message.warning(t("d4.sourceProofMissing"));
      setSelectedCause(undefined);
      setDeclaresSourceCoverage(false);
      setShowForm(false);
      setDraftId(undefined);
      await reload();
      if (!request.current()) return;
    } catch (e: any) {
      if (!request.current()) return;
      message.error(e.response?.data?.detail?.[0]?.msg ?? t("d4.verificationFailed"));
    } finally { request.finish(); }
  };

  const patchConclusion = async (rec: Verification, conclusion: VerificationConclusion) => {
    if (!canEdit || rootPending) return;
    if (needsDetails(rec, conclusion)) {
      openForm(rec);
      return;
    }
    const request = requests.begin();
    if (!request.current()) return;
    try {
      await updateVerification(capaId, rec.verification_id, { conclusion }, request.signal);
      if (!request.current()) return;
      message.success(t("d4.verificationSaved")); await reload();
      if (!request.current()) return;
    } catch (e: any) {
      if (!request.current()) return;
      message.error(e.response?.data?.detail?.[0]?.msg ?? t("d4.verificationFailed"));
    } finally { request.finish(); }
  };

  const startEditCause = (rec: Verification) => {
    const sourceRef =
      rec.source_ref && typeof rec.source_ref === "object"
        ? (rec.source_ref as { cause_node_id?: string })
        : undefined;
    setEditingCauseVid(rec.verification_id);
    setEditCauseValue(sourceRef?.cause_node_id);
  };

  const cancelEditCause = () => {
    setEditingCauseVid(null);
    setEditCauseValue(undefined);
  };

  const saveEditCause = async (rec: Verification) => {
    if (!canEdit) return;
    const request = requests.begin();
    if (!request.current()) return;
    // allowClear → undefined means clear Cause (source_ref: null).
    const source_ref =
      fmeaRefId && editCauseValue
        ? { fmea_id: fmeaRefId, cause_node_id: editCauseValue }
        : null;
    try {
      await updateVerification(capaId, rec.verification_id, { source_ref }, request.signal);
      if (!request.current()) return;
      message.success(t("d4.verificationSaved"));
      cancelEditCause();
      await reload();
      if (!request.current()) return;
    } catch (e: any) {
      if (!request.current()) return;
      message.error(e.response?.data?.detail?.[0]?.msg ?? t("d4.verificationFailed"));
    } finally { request.finish(); }
  };

  const fieldLabel = (field: string, requiredToPass = false) => (
    <>{t(`d4.${field}`)}<span className={requiredToPass ? "d4-mark d4-condition" : "d4-mark"}>
      {t(requiredToPass ? "d4.forPass" : "d4.optional")}
    </span></>
  );

  return (
    <Card size="small" title={t("d4.verificationTitle")} data-e2e="d4-verification-card" style={{ marginTop: 16 }}>
      {loading && !showForm && <Spin size="small" />}
      {!loading && items.length === 0 && !showForm && !rootPending && (
        <Typography.Text type="secondary" className="d4-empty">
          {t(canEdit ? "d4.emptyHint" : "d4.noVerification")}
        </Typography.Text>
      )}
      {items.length > 0 && (
        <List size="small" dataSource={items} renderItem={(rec, i) => {
          const sourceRef =
            rec.source_ref && typeof rec.source_ref === "object"
              ? (rec.source_ref as { fmea_id?: string; cause_node_id?: string })
              : undefined;
          const causeNodeId = sourceRef?.cause_node_id;
          const causeFmeaId = sourceRef?.fmea_id ?? fmeaRefId;
          const isEditingCause = editingCauseVid === rec.verification_id;
          return (
            <List.Item data-e2e={`verification-item-${i}`}>
              <Space direction="vertical" size={2} style={{ width: "100%" }}>
                <Space wrap>
                  <Tag data-e2e={`verification-conclusion-${i}`} color={
                    rec.conclusion === "passed" ? "green" : rec.conclusion === "failed" ? "red" : "default"}>
                    {rec.conclusion === "passed" ? `✅ ${t("verification.conclusion.passed")}`
                      : rec.conclusion === "failed" ? `❌ ${t("verification.conclusion.failed")}`
                      : `⏳ ${t("verification.conclusion.draft")}`}
                  </Tag>
                  <span>{rec.root_cause_text}</span>
                  {!!rec.known_source_origins?.length && <section aria-label="继承的已知来源限制"><p>清空或替换当前引用不解除已知来源限制</p>{rec.known_source_origins.map(origin=><p key={JSON.stringify(origin)}>{origin.fmea_id} · {origin.cause_node_id} · {origin.factory_id} · {origin.product_line_code}</p>)}</section>}
                  {causeNodeId && causeFmeaId && !isEditingCause && (
                    <Tag
                      color="blue"
                      data-e2e="d4-cause-link"
                      style={{ cursor: "pointer" }}
                      onClick={() =>
                        navigate(`/fmea/${causeFmeaId}?tab=graph&highlightNode=${causeNodeId}`)
                      }
                    >
                      {t("d4.cause", "FMEA Cause")}
                    </Tag>
                  )}
                </Space>
                {canEdit && canDeclareSource && rec.conclusion === "passed"
                  && rec.root_cause_text === currentRootCause?.trim() && (
                  <span>{t(causeNodeId ? "d4.confirmInD5" : "d4.linkBeforeD5")}</span>
                )}
                {rec.method && <span style={{ fontSize: 12 }}>{t("d4.method")}: {t(`verification.method.${rec.method}`)}</span>}
                {rec.result && <span style={{ fontSize: 12 }}>{t("d4.result")}: {rec.result}</span>}
                {rec.evidence_attachments?.length > 0 && (
                  <span style={{ fontSize: 12 }}>{t("d4.evidence")}: {rec.evidence_attachments.map((e: any) => e.filename || e.reference || e.url).filter(Boolean).join(", ")}</span>
                )}
                {canEdit && !showForm && rec.conclusion === "pending" && (
                  needsDetails(rec, "failed") ? (
                    <Button size="small" disabled={rootPending} data-e2e={`verification-complete-${i}`}
                      onClick={() => openForm(rec)}>{t("d4.completeDraft")}</Button>
                  ) : (
                    <Space>
                      <Button size="small" disabled={rootPending} data-e2e={`verify-pass-${i}`}
                        onClick={() => patchConclusion(rec, "passed")}>{t("verification.conclusion.passed")}</Button>
                      <Button size="small" disabled={rootPending} data-e2e={`verify-fail-${i}`}
                        onClick={() => patchConclusion(rec, "failed")}>{t("verification.conclusion.failed")}</Button>
                    </Space>
                  )
                )}
                {canEdit && isEditingCause && (
                  <Space data-e2e={`d4-cause-edit-${i}`} wrap>
                    <Select
                      size="small"
                      style={{ minWidth: 180 }}
                      allowClear
                      placeholder={
                        fmeaRefId
                          ? t("d4.selectCause", "选择失效原因")
                          : t("d4.linkFmeaFirst", "请先关联 FMEA")
                      }
                      disabled={!fmeaRefId}
                      value={editCauseValue}
                      onChange={(v) => setEditCauseValue(v)}
                      data-e2e={`d4-cause-edit-select-${i}`}
                    >
                      {causeOptions.map((c) => (
                        <Option key={c.id} value={c.id}>{c.name}</Option>
                      ))}
                    </Select>
                    <Button size="small" type="primary" data-e2e={`d4-cause-save-${i}`}
                      onClick={() => saveEditCause(rec)}>{t("d4.saveCause", "保存 Cause")}</Button>
                    <Button size="small" data-e2e={`d4-cause-clear-${i}`}
                      onClick={() => setEditCauseValue(undefined)}
                      disabled={!editCauseValue}>
                      {t("d4.clearCause", "清空")}
                    </Button>
                    <Button size="small" data-e2e={`d4-cause-cancel-${i}`}
                      onClick={cancelEditCause}>{t("d4.cancel")}</Button>
                  </Space>
                )}
                {canEdit && !isEditingCause && (
                  <Button
                    size="small"
                    type="link"
                    data-e2e={`d4-cause-edit-btn-${i}`}
                    onClick={() => startEditCause(rec)}
                    style={{ padding: 0, height: "auto" }}
                  >
                    {causeNodeId
                      ? t("d4.editCause", "修改 Cause")
                      : t("d4.setCause", "关联 Cause")}
                  </Button>
                )}
              </Space>
            </List.Item>
          );
        }} />
      )}
      {canEdit && rootPending && <p>{t("d4.saveRootFirst")}</p>}
      {canEdit && !showForm && (
        <Button disabled={rootPending} data-e2e="d4-verification-new" icon={<PlusOutlined />} size="small"
          onClick={() => openForm()}>
          {t("d4.newVerification")}
        </Button>
      )}
      {canEdit && showForm && (!draftId || draft) && (
        <Form form={form} clearOnDestroy disabled={rootPending} className="d4-verification-form"
          initialValues={{ method: draft?.method, result: draft?.result }}
          layout="vertical">
          {savedRoot && (
            <section className="d4-target">
              <div className="d4-target-heading">
                <Typography.Text strong>{t("d4.verificationTarget")}</Typography.Text>
                {!draft && <Checkbox data-e2e="verification-other-root" checked={otherRoot} onChange={event => {
                  setOtherRoot(event.target.checked);
                  setSelectedCause(undefined);
                  form.resetFields(["cause_node_id"]);
                  setDeclaresSourceCoverage(false);
                }}>{t("d4.verifyOtherRoot")}</Checkbox>}
              </div>
              {useSavedRoot && (
                <div data-e2e="verification-current-root" style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
                  {savedRoot}
                </div>
              )}
            </section>
          )}
          <Typography.Text type="secondary" className="d4-form-note">
            {t(draft ? "d4.draftHint" : "d4.requirements")}
          </Typography.Text>
          {!useSavedRoot && (
            <Form.Item required name="root_cause_text" label={t("d4.rootCause")} data-e2e="verification-root-cause"
              extra={t("d4.verificationOnly")}>
              <Input.TextArea rows={2} aria-required="true" />
            </Form.Item>
          )}
          <div className="d4-fields">
            <Form.Item required name="method" label={t("d4.method")} data-e2e="verification-method">
              <Select aria-required="true" placeholder={t("d4.chooseMethod")}>
                <Option value="measurement">{t("verification.method.measurement")}</Option>
                <Option value="observation">{t("verification.method.observation")}</Option>
                <Option value="reproduction">{t("verification.method.reproduction")}</Option>
              </Select>
            </Form.Item>
            <Form.Item required name="result" label={t("d4.result")} data-e2e="verification-result">
              <Input.TextArea aria-required="true" autoSize={{ minRows: 2, maxRows: 6 }} placeholder={t("d4.resultPlaceholder")} />
            </Form.Item>
          </div>
          <div className="d4-fields">
            <Form.Item name="evidence_reference" data-e2e="verification-reference" label={fieldLabel("evidenceReference", needsProcessEvidence)}>
              <Input />
            </Form.Item>
            {(processStep || hasReference) && <>
              <Form.Item name="evidence_step" initialValue={processStep} preserve={false}
                label={processStep ? <>{t("d4.evidenceProcess")}<span className="d4-mark">{t("d4.fromD2")}</span></> : fieldLabel("evidenceProcess")}>
                <Input readOnly={!!processStep} />
              </Form.Item>
              <Form.Item name="cause_type" data-e2e="verification-cause-type" preserve={false} label={fieldLabel("causeType", needsProcessEvidence)}>
                <Select allowClear options={[
                  { value: "occurrence", label: t("d4.occurrenceCause") },
                  { value: "escape", label: t("d4.escapeCause") },
                ]} />
              </Form.Item>
            </>}
          </div>
          <div className="d4-fields">
            <Form.Item name="evidence" label={fieldLabel("evidence")} data-e2e="verification-evidence"
              extra={t("d4.evidenceNote")}
              valuePropName="fileList" getValueFromEvent={(e) => Array.isArray(e) ? e : e?.fileList ?? []}>
              <Upload beforeUpload={() => false} multiple>
                <Button>{t("d4.addEvidence")}</Button>
              </Upload>
            </Form.Item>
            {!draft && <Form.Item name="cause_node_id" label={fieldLabel("cause")} data-e2e="d4-cause-select"
              extra={t("d4.causeHint")}>
              <Select
                allowClear
                placeholder={
                  fmeaRefId
                    ? t("d4.selectCause", "选择失效原因")
                    : t("d4.linkFmeaFirst", "请先关联 FMEA")
                }
                disabled={!fmeaRefId}
                onChange={(v) => {
                  setSelectedCause(v);
                  setDeclaresSourceCoverage(false);
                }}
              >
                {causeOptions.map((c) => (
                  <Option key={c.id} value={c.id}>{c.name}</Option>
                ))}
              </Select>
            </Form.Item>}
          </div>
          {!draft && canDeclareSource && selectedCause && useSavedRoot && (
            <Form.Item>
              <Checkbox checked={declaresSourceCoverage} onChange={event => setDeclaresSourceCoverage(event.target.checked)}
                data-e2e="d4-source-coverage">
                {t("d4.declareSourceCoverage")}
              </Checkbox>
            </Form.Item>
          )}
          <Space wrap>
            <Button type="primary" data-e2e="verify-pass" onClick={() => submitVerification("passed")}>{t("verification.conclusion.passed")}</Button>
            <Button data-e2e="verify-fail" onClick={() => submitVerification("failed")}>{t("verification.conclusion.failed")}</Button>
            {!draft && <Button data-e2e="verify-save-draft" onClick={() => submitVerification("pending")}>{t("verification.conclusion.saveDraft")}</Button>}
            <Button onClick={() => { setShowForm(false); setDraftId(undefined); }}>{t("d4.cancel")}</Button>
          </Space>
        </Form>
      )}
    </Card>
  );
}
