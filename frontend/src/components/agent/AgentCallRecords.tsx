import { Link } from "react-router-dom";
import type { ActivityItem, AgentTask, RuntimeSource } from "../../types/agentTask";
import { evidenceCapabilities } from "../../types/agentTask";

interface CallRecord {
  source: RuntimeSource;
  runId: string;
}

export default function AgentCallRecords({ task, items }: { task: AgentTask; items: ActivityItem[] }) {
  const records = new Map<string, CallRecord>();
  for (const item of items) {
    if (item.kind !== "event" || item.data.event_type !== "query_completed") continue;
    for (const source of item.data.sources) {
      records.set(source.receipt_id, { source, runId: item.data.run_id });
    }
  }

  return <section aria-label="调用记录" style={{ overflowWrap: "anywhere" }}>
    {records.size === 0 ? <p>近期暂无带读取凭据的调用记录。</p> : <ol>
      {Array.from(records.values(), ({ source, runId }) => <li key={source.receipt_id}>
        <h4>{source.projection_id === "capa.d4.summary.masked.v1"
          ? "CAPA / 8D · D4 元数据读取" : evidenceCapabilities[source.projection_id].label}</h4>
        <Link to={`/capa/${source.source_capa_id}`}>请求报告 {source.source_capa_id}</Link>
        {"source_object_id" in source && <div>来源对象 {source.source_object_id}</div>}
        <div>所属工厂 {task.factory_id}</div>
        <div>运行 {runId}</div>
        <div>结果 已交付</div>
        <div>读取凭据 {source.receipt_id}</div>
        <div>证据投影 {source.projection_id}</div>
        <div>摘要 {source.projection_digest}</div>
      </li>)}
    </ol>}
  </section>;
}
