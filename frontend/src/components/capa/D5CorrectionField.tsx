import { useState, type ReactNode } from "react";
import { Button, Input, Modal, Typography } from "antd";
import { listD5Measures, type D5Measure } from "../../api/d5Proposals";
import D5CorrectiveActions from "./D5CorrectiveActions";
import D5MeasureCorrection from "./D5MeasureCorrection";
import { useR6Resource } from "./useR6Resource";

interface Props {
  capaId: string;
  label: ReactNode;
  fieldName: string;
  editor?: {
    hasLegacy: boolean;
    value: string;
    disabled: boolean;
    onChange: (value: string) => void;
    onCommit: (value: string) => void;
  };
  assistant?: ReactNode;
  requiresExecution?: boolean;
  onPendingChange?: (value: boolean) => void;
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
  capaId, label, fieldName, editor, revision = 0, onChanged, assistant, requiresExecution, onPendingChange,
}: Props) {
  const resource = useR6Resource(capaId, String(revision), signal => readMeasures(capaId, signal));
  const [selection, setSelection] = useState<{ measureId: string; owner: typeof resource.requests } | null>(null);
  const items = resource.data ?? [];
  const selected = selection?.owner === resource.requests && items.some(item => item.measure_id === selection.measureId)
    ? selection.measureId : null;

  if (!editor && !items.length) return null;

  const history = (measure: D5Measure) =>
    <Button type="link" size="small" aria-label={`更正与历史 ${measure.measure_id}`}
      onClick={() => setSelection({ measureId: measure.measure_id, owner: resource.requests })}>
      更正与历史
    </Button>;

  return <>
    <div id="r6-d5-formal-measures">
      {editor ? <D5CorrectiveActions
        capaId={capaId} label={label} canEdit={!editor.disabled} assistant={assistant}
        measures={items} measuresLoading={!resource.data && !resource.notice}
        measureNotice={!resource.data ? resource.notice : undefined} history={history}
        requiresExecution={requiresExecution} onPendingChange={onPendingChange} onChanged={onChanged}
        legacy={editor.hasLegacy && <Input.TextArea
          id="r6-d5-correction" autoSize={{ minRows: 2, maxRows: 8 }}
          disabled={editor.disabled} aria-label={fieldName} value={editor.value}
          onChange={event => editor.onChange(event.target.value)}
          onBlur={event => editor.onCommit(event.target.value)}
        />}
      /> : <section>
        <Typography.Text strong>{label}</Typography.Text>
        {items.map(measure => <div key={measure.measure_id}>
          <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{measure.final_text}</div>
          <Typography.Text type="secondary">采纳人 {measure.adopted_by} · {measure.adopted_at}</Typography.Text>
          {history(measure)}
        </div>)}
      </section>}
    </div>
    {selected && <Modal title="更正与历史" open footer={null} onCancel={() => setSelection(null)}>
      <D5MeasureCorrection capaId={capaId} measureId={selected} onChanged={() => {
        setSelection(null);
        resource.refresh();
        onChanged?.();
      }} />
    </Modal>}
  </>;
}
