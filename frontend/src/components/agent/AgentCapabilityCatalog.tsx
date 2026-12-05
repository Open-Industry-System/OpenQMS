import { useEffect, useState } from "react";
import { Button } from "antd";
import { getTaskCapabilities } from "../../api/agentTasks";
import type { AgentTask, TaskCapability } from "../../types/agentTask";
import { evidenceCapabilities } from "../../types/agentTask";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

export default function AgentCapabilityCatalog({ task, identity, credential }: {
  task: AgentTask;
  identity: string;
  credential: string;
}) {
  const [items, setItems] = useState<TaskCapability[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);

  useEffect(() => {
    setItems(null);
    setFailed(false);
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const live = () => !controller.signal.aborted
      && identity === readAgentIdentity() && credential === readAgentCredential();
    async function refresh() {
      try {
        const result = await getTaskCapabilities(task.task_id, task.target_capa_id, controller.signal);
        if (live()) {
          setItems(result);
          setFailed(false);
        }
      } catch {
        if (live()) {
          setItems(null);
          setFailed(true);
        }
      } finally {
        if (live()) timer = setTimeout(() => void refresh(), 2000);
      }
    }
    void refresh();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [task.task_id, task.target_capa_id, identity, credential]);

  return <section aria-label="模块能力">
    {failed && <p role="status">暂时无法读取任务能力。</p>}
    {!failed && items === null && <p role="status">正在读取任务能力。</p>}
    {items?.length === 0 && <p>当前任务暂无可用能力。</p>}
    {items?.map(item => <div key={item.id}>
      <Button aria-expanded={expanded === item.id} onClick={() => setExpanded(value => value === item.id ? null : item.id)}>
        {item.id === "capa.d4.summary.masked.v1" ? "8D D4 摘要" : evidenceCapabilities[item.id].label}
      </Button>
      {expanded === item.id && <dl>
        <dt>能力标识</dt><dd>{item.id}</dd>
        <dt>所属模块</dt><dd>{item.module === "capa" ? "8D/CAPA" : item.module}</dd>
        <dt>当前授权</dt><dd>可用 · 只读脱敏摘要 · 直接读取</dd>
        <dt>所需权限</dt><dd>{item.required_permission}</dd>
        <dt>报告</dt><dd>{item.report_id}</dd>
        <dt>工厂</dt><dd>{item.factory_id}</dd>
        <dt>产品线</dt><dd>{item.product_line_code}</dd>
        {"source_object_ids" in item && <><dt>授权来源对象</dt><dd>{item.source_object_ids.join("、")}</dd></>}
      </dl>}
    </div>)}
  </section>;
}
