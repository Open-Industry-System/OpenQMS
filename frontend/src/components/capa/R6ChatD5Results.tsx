import { useEffect, useState } from 'react';
import { Button, Card, Checkbox, Input, Space } from 'antd';
import { adoptD5Proposal, listTaskD5Proposals } from '../../api/d5Proposals';
import CapaSourceDetails from './CapaSourceDetails';
import { boundedR6, useR6Resource } from './useR6Resource';

export default function R6ChatD5Results({ reportId, taskId, onWritten, waiting, onLockChange }: {
  reportId: string;
  taskId: string;
  onWritten: () => void;
  waiting: boolean;
  onLockChange: (locked: boolean) => void;
}) {
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<string[]>([]);
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [sourceId, setSourceId] = useState<string>();
  const resource = useR6Resource(reportId, JSON.stringify([taskId, page]), signal =>
    listTaskD5Proposals(reportId, taskId, page, signal));
  const items = resource.data?.items ?? [];
  const choices = items.filter(item => selected.includes(item.proposal_id) && item.can_adopt && item.basis_current);
  const locked = resource.busy || !!resource.retry;
  useEffect(() => onLockChange(locked), [locked, onLockChange]);

  useEffect(() => {
    setSelected([]);
    setEdits({});
    setSourceId(undefined);
  }, [resource.cleared, page]);

  function adopt() {
    const operations = choices.map(item => ({
      id: item.proposal_id,
      body: { operation_key: crypto.randomUUID(), final_text: edits[item.proposal_id] ?? item.original_text },
    }));
    let accepted = 0;
    void resource.execute(async signal => {
      const before = accepted;
      try {
        while (accepted < operations.length) {
          const { id, body } = operations[accepted];
          await adoptD5Proposal(reportId, id, body, signal);
          accepted += 1;
        }
      } finally {
        if (!signal.aborted && accepted > before) onWritten();
      }
    });
  }

  if (waiting) return null;
  return <Card size="small" title="核对措施建议">
    {resource.data?.total === 0 && <p>当前任务没有可填入的待审建议。</p>}
    {items.map((item, index) => {
      const id = item.proposal_id;
      const enabled = item.can_adopt && item.basis_current;
      const label = `措施建议 ${((page - 1) * 20) + index + 1}`;
      return <section key={id} aria-label={label} style={{ marginBottom: 16 }}>
        <Checkbox checked={selected.includes(id)} disabled={locked || !enabled} onChange={event => {
          setSelected(previous => event.target.checked ? [...previous, id] : previous.filter(value => value !== id));
        }}>{label}</Checkbox>
        <Input.TextArea aria-label={`${label}正文`} autoSize={{ minRows: 2 }} disabled={locked || !enabled}
          value={edits[id] ?? item.original_text} onChange={event => setEdits(previous => ({ ...previous, [id]: event.target.value }))} />
        <Button type="link" onClick={() => setSourceId(id)}>查看依据</Button>
        {!enabled && <p>当前依据或权限不允许填入此建议。</p>}
      </section>;
    })}
    {items.some(item => item.proposal_id === sourceId) && sourceId &&
      <CapaSourceDetails capaId={reportId} kind="d5-proposal" itemId={sourceId} />}
    {items.length > 0 && <>
      <p>{choices.length ? `将选中的 ${choices.length} 条措施填入 D5 吗？` : '请选择要填入 D5 的措施。'}</p>
      <Space>
        <Button type="primary" disabled={locked || choices.length === 0 || choices.some(item => !boundedR6(edits[item.proposal_id] ?? item.original_text))}
          onClick={adopt}>是，填入 D5</Button>
        <Button disabled={locked} onClick={() => { setSelected([]); setEdits({}); }}>暂不填入</Button>
      </Space>
    </>}
    {(page > 1 || (resource.data?.total ?? 0) > 20) && <Space>
      <Button disabled={locked || page <= 1} onClick={() => setPage(page - 1)}>上一页建议</Button>
      <Button disabled={locked || page * 20 >= (resource.data?.total ?? 0)} onClick={() => setPage(page + 1)}>下一页建议</Button>
    </Space>}
    {resource.retry && <Button disabled={resource.busy} onClick={() => void resource.execute(resource.retry!.run)}>重试原请求</Button>}
    <p role="status">{resource.notice}</p>
  </Card>;
}
