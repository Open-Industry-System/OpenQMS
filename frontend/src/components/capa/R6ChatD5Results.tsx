import { useEffect, useState } from 'react';
import { Button, Card, Checkbox, Input, theme, Typography } from 'antd';
import { adoptD5Proposal, listTaskD5Proposals } from '../../api/d5Proposals';
import './R6ResultPanel.css';
import CapaSourceDetails from './CapaSourceDetails';
import { boundedR6, useR6Resource } from './useR6Resource';

export default function R6ChatD5Results({ reportId, taskId, onWritten, onLockChange }: {
  reportId: string;
  taskId: string;
  onWritten: () => void;
  onLockChange: (locked: boolean) => void;
}) {
  const { token } = theme.useToken();
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<string[]>([]);
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [sourceId, setSourceId] = useState<string>();
  const resource = useR6Resource(reportId, JSON.stringify([taskId, page]), signal =>
    listTaskD5Proposals(reportId, taskId, page, signal));
  const items = resource.data?.items ?? [];
  const choices = items.filter(item => selected.includes(item.proposal_id) && item.can_adopt && item.basis_current);
  const locked = resource.busy || !!resource.retry;
  const adoptDisabled = locked || !choices.length || choices.some(item => !boundedR6(edits[item.proposal_id] ?? item.original_text));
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

  return <Card className="r6-result-panel" size="small" title="核对措施建议">
    {resource.data?.total === 0 && <p>当前任务没有可填入的待审建议。</p>}
    {items.map((item, index) => {
      const id = item.proposal_id;
      const enabled = item.can_adopt && item.basis_current;
      const label = `措施建议 ${((page - 1) * 20) + index + 1}`;
      const sourceOpen = sourceId === id;
      const text = edits[id] ?? item.original_text;
      return <section key={id} aria-label={label} className="r6-result-item">
        <div className="r6-result-heading">
          <Checkbox checked={selected.includes(id)} disabled={locked || !enabled} onChange={event => {
            setSelected(previous => event.target.checked ? [...previous, id] : previous.filter(value => value !== id));
          }}><strong>{label}</strong></Checkbox>
          <Button size="small" type="link" aria-label="查看依据" aria-expanded={sourceOpen}
            onClick={() => setSourceId(sourceOpen ? undefined : id)}>{sourceOpen ? '收起依据' : '查看依据'}</Button>
        </div>
        <Input.TextArea className="r6-result-editor" aria-label={`${label}正文`} autoSize={{ minRows: 3, maxRows: 12 }}
          disabled={locked || !enabled} value={text}
          onChange={event => setEdits(previous => ({ ...previous, [id]: event.target.value }))} />
        {text !== item.original_text && <details>
          <summary>查看建议原文</summary>
          <p className="r6-result-text">{item.original_text}</p>
        </details>}
        {!enabled && <Typography.Text type="secondary">当前依据或权限不允许填入此建议。</Typography.Text>}
        {sourceOpen && <CapaSourceDetails capaId={reportId} kind="d5-proposal" itemId={id} parentText={item.original_text} />}
      </section>;
    })}
    {items.length > 0 && <div className="r6-result-confirm">
      <strong>{choices.length ? `将选中的 ${choices.length} 条措施填入 D5 吗？` : '请选择要填入 D5 的措施。'}</strong>
      <div className="r6-result-actions">
        <Button type="primary" disabled={adoptDisabled} style={{ color: adoptDisabled ? undefined : token.colorBgContainer }}
          onClick={adopt}>是，填入 D5</Button>
        <Button disabled={locked} onClick={() => { setSelected([]); setEdits({}); }}>暂不填入</Button>
      </div>
    </div>}
    {(page > 1 || (resource.data?.total ?? 0) > 20) && <div className="r6-result-actions">
      <Button disabled={locked || page <= 1} onClick={() => setPage(page - 1)}>上一页建议</Button>
      <Button disabled={locked || page * 20 >= (resource.data?.total ?? 0)} onClick={() => setPage(page + 1)}>下一页建议</Button>
    </div>}
    {resource.retry && <Button disabled={resource.busy} onClick={() => void resource.execute(resource.retry!.run)}>重试原请求</Button>}
    <p role="status" className="r6-result-status">{resource.notice}</p>
  </Card>;
}
