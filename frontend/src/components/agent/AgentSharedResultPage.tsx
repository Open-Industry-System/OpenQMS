import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { getSharedResult } from "../../api/agentTasks";
import type { RuntimeResult } from "../../types/agentTask";
import { AgentResultBody } from "./AgentActivity";
import { useAgentTaskContext } from "./AgentTaskContext";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

export default function AgentSharedResultPage() {
  const { shareId } = useParams();
  const context = useAgentTaskContext();
  // A bookmarked share must follow the same runtime switch and scope as the workbench.
  if (!context?.available || !shareId) return <p>尚未确认共享结果访问权限</p>;
  return <SharedResult key={JSON.stringify([shareId, context.scope])} shareId={shareId}
    identity={context.identity} credential={context.credential} />;
}

function SharedResult({ shareId, identity, credential }: {
  shareId: string;
  identity: string;
  credential: string;
}) {
  const key = JSON.stringify([shareId, identity, credential]);
  const [snapshot, setSnapshot] = useState<{ key: string; result: RuntimeResult | null }>();

  useEffect(() => {
    if (!shareId || !identity) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const live = () => !controller.signal.aborted && identity === readAgentIdentity() && credential === readAgentCredential();
    async function refresh() {
      try {
        const result = await getSharedResult(shareId, controller.signal);
        if (live()) setSnapshot({ key, result });
      } catch {
        if (live()) setSnapshot({ key, result: null });
      }
      if (live()) timer = setTimeout(refresh, 2000);
    }
    void refresh();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [shareId, identity, credential, key]);

  const current = identity === readAgentIdentity() && credential === readAgentCredential() && snapshot?.key === key;
  return <section aria-label="共享分析结果" style={{ overflowWrap: "anywhere" }}>
    <h2>共享分析结果</h2>
    {!current ? <p>正在读取共享结果</p> : snapshot.result ? <>
      <Link to={`/capa/${snapshot.result.sources[0].source_capa_id}`}>打开授权来源报告</Link>
      <AgentResultBody result={snapshot.result} />
    </> : <p>共享结果不可用</p>}
  </section>;
}
