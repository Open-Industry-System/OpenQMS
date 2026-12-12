import { useState, type ReactNode } from "react";
import { Button, Form, Input, Modal, Typography, theme } from "antd";
import { listD5Measures, type D5Measure } from "../../api/d5Proposals";
import D5MeasureCorrection from "./D5MeasureCorrection";
import { useR6Resource } from "./useR6Resource";

interface Props {
  capaId: string;
  label: ReactNode;
  fieldName: string;
  editor?: {
    value: string;
    disabled: boolean;
    onChange: (value: string) => void;
    onCommit: (value: string) => void;
  };
  revision?: number;
  onChanged?: () => void;
}

async function readMeasures(capaId: string, signal: AbortSignal): Promise<D5Measure[]> {
  const first = await listD5Measures(capaId, 1, signal);
  const items = [...first.items];
  for (let page = 2; (page - 1) * first.page_size < first.total; page += 1) {
    signal.throwIfAborted();
    const next = await listD5Measures(capaId, page, signal);
    if (next.total !== first.total || next.items.length !== Math.min(first.page_size, first.total - items.length)) {
      throw new Error("D5 measures changed while reading");
    }
    items.push(...next.items);
  }
  if (items.length !== first.total || new Set(items.map(item => item.measure_id)).size !== first.total) {
    throw new Error("Incomplete D5 measures");
  }
  return items;
}

export default function D5CorrectionField({
  capaId, label, fieldName, editor, revision = 0, onChanged,
}: Props) {
  const resource = useR6Resource(capaId, String(revision), signal => readMeasures(capaId, signal));
  const { token } = theme.useToken();
  const [selection, setSelection] = useState<{ measureId: string; owner: typeof resource.requests } | null>(null);
  const items = resource.data ?? [];
  const hasMeasures = items.length > 0;
  const selected = selection?.owner === resource.requests && items.some(item => item.measure_id === selection.measureId)
    ? selection.measureId : null;

  if (!editor && !hasMeasures) return null;

  return <Form layout="vertical">
    <Form.Item label={label} htmlFor={editor ? "r6-d5-correction" : undefined}
      extra={!resource.data ? resource.notice : undefined}>
      <div id="r6-d5-formal-measures" style={hasMeasures || !editor ? {
        border: `1px solid ${token.colorBorder}`, borderRadius: token.borderRadius, overflow: "hidden",
      } : undefined}>
        {items.map(measure =>
          <div key={measure.measure_id} style={{ padding: "8px 12px", borderBottom: `1px solid ${token.colorSplit}` }}>
            <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{measure.final_text}</div>
            <Typography.Text type="secondary">采纳人 {measure.adopted_by} · {measure.adopted_at}</Typography.Text>
            <Button type="link" size="small" aria-label={`更正与历史 ${measure.measure_id}`}
              onClick={() => setSelection({ measureId: measure.measure_id, owner: resource.requests })}>更正与历史</Button>
          </div>
        )}
        {editor && <>
          {hasMeasures && <Typography.Text id="r6-d5-manual-label" type="secondary" style={{ display: "block", padding: "8px 12px 0" }}>手工措施</Typography.Text>}
          <Input.TextArea
            id="r6-d5-correction"
            rows={4}
            variant={hasMeasures ? "borderless" : "outlined"}
            disabled={editor.disabled}
            aria-label={fieldName}
            aria-describedby={hasMeasures ? "r6-d5-manual-label" : undefined}
            value={editor.value}
            onChange={event => editor.onChange(event.target.value)}
            onBlur={event => editor.onCommit(event.target.value)}
          />
        </>}
      </div>
    </Form.Item>
    {selected && <Modal title="更正与历史" open footer={null} onCancel={() => setSelection(null)}>
      <D5MeasureCorrection capaId={capaId} measureId={selected} onChanged={() => {
        setSelection(null);
        resource.refresh();
        onChanged?.();
      }} />
    </Modal>}
  </Form>;
}
