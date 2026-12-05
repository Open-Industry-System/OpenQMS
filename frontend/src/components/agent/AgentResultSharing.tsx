import { useEffect, useState } from "react";
import { Button } from "antd";
import { createResultShare, listResultShares, revokeResultShare } from "../../api/agentTasks";
import type { ResultShare } from "../../types/agentTask";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

export default function AgentResultSharing({ taskId, resultId, identity, credential }: {
  taskId: string;
  resultId: string;
  identity: string;
  credential: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const [items, setItems] = useState<ResultShare[]>([]);
  const [recipient, setRecipient] = useState("");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState(false);
  const [session, setSession] = useState<AbortController | null>(null);
  const authorized = () => identity === readAgentIdentity() && credential === readAgentCredential();

  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    setSession(controller);
    void listResultShares(taskId, resultId, controller.signal).then(result => {
      if (!controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential()) setItems(result);
    }).catch(() => {
      if (!controller.signal.aborted) setNotice("无法读取共享授权");
    });
    return () => controller.abort();
  }, [expanded, taskId, resultId, identity, credential]);

  async function update(work: (signal: AbortSignal) => Promise<unknown>) {
    if (pending || !session || session.signal.aborted || !authorized()) return;
    setPending(true);
    setNotice("");
    try {
      await work(session.signal);
      const result = await listResultShares(taskId, resultId, session.signal);
      if (!session.signal.aborted && authorized()) {
        setItems(result);
        setRecipient("");
      }
    } catch {
      if (!session.signal.aborted && authorized()) setNotice("共享操作未确认");
    } finally {
      setPending(false);
    }
  }

  if (!authorized()) return null;
  return <section aria-label="结果共享">
    <Button aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>共享分析结果</Button>
    {expanded && <>
      <label>接收者账号<input value={recipient} maxLength={50} onChange={event => setRecipient(event.target.value)} /></label>
      <Button disabled={pending || !recipient.trim()} onClick={() => void update(signal =>
        createResultShare(taskId, resultId, recipient.trim(), signal))}>创建共享链接</Button>
      <ul>{items.map(item => {
        const link = new URL(`/agent/shared-results/${item.share_id}`, window.location.origin).toString();
        return <li key={item.share_id}>
          <label>共享链接<input readOnly value={link} onFocus={event => event.target.select()} /></label>
          <div>接收者 {item.recipient_id}</div>
          <Button disabled={pending} onClick={() => void update(signal =>
            revokeResultShare(taskId, resultId, item.share_id, signal))}>撤销共享</Button>
        </li>;
      })}</ul>
      {notice && <p role="alert">{notice}</p>}
    </>}
  </section>;
}
