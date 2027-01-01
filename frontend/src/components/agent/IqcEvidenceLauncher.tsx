import { useEffect, useRef, useState } from "react";
import { Button, Checkbox } from "antd";
import { listIqcEvidence, listTaskInstallations, startIqcEvidence, type InspectionOption } from "../../api/agentTasks";
import { usePermission } from "../../hooks/usePermission";
import { useAgentTaskContext } from "./AgentTaskContext";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";

interface Props {
  reportId: string;
  inspectionId?: string;
  installationId?: string;
  disabled?: boolean;
}

// Assistant handoff supplies only coordinates. Always reload the authenticated
// options and require a new employee selection in the current credential scope.
export default function IqcEvidenceLauncher(props: Props) {
  const ctx = useAgentTaskContext();
  const { canView } = usePermission();
  if (!ctx?.available || !ctx.canStart || !canView("iqc") || !canView("capa")) return null;
  return <Review key={JSON.stringify([ctx.scope, ctx.credential, props.reportId, props.inspectionId, props.installationId])}
    {...props} ctx={ctx} />;
}

function Review({ reportId, inspectionId, installationId, disabled, ctx }: Props & {
  ctx: NonNullable<ReturnType<typeof useAgentTaskContext>>;
}) {
  const [options, setOptions] = useState<InspectionOption[]>([]);
  const [plugin, setPlugin] = useState("");
  const [selected, setSelected] = useState(inspectionId ?? "");
  const [checked, setChecked] = useState<string[]>([]);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const session = useRef<AbortController | null>(null);
  const attempt = useRef<{ key: string; input: string } | null>(null);
  const running = useRef(false);
  const current = () => ctx.credential === readAgentCredential() && ctx.identity === readAgentIdentity();
  const item = options.find(row => row.inspection_id === selected);
  const pfmea = item?.sources.find(source => source.kind === "PFMEA");
  const hasPfmea = pfmea && checked.includes(pfmea.version);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    session.current = controller;
    let last = "";
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        if (running.current) return;
        const id = installationId ?? (await listTaskInstallations(reportId, signal)).items
          .find(choice => choice.plugin_key === "openqms.local-d4-metadata")?.installation_id;
        const rows = id ? await listIqcEvidence({
          report_id: reportId, installation_id: id, ...(inspectionId ? { inspection_id: inspectionId } : {}),
        }, signal) : [];
        if (signal.aborted || running.current || !current()) return;
        const snapshot = JSON.stringify([id, rows]);
        if (last !== snapshot) {
          setPlugin(id ?? "");
          setOptions(rows);
          setChecked([]);
          setNotice(last ? "可用依据已变化，请重新核对。" :
            inspectionId && !rows.length ? "当前没有可供核对的来料依据。" : "");
          last = snapshot;
        }
      } catch {
        if (signal.aborted || running.current) return;
        last = "";
        setOptions([]);
        setChecked([]);
        setNotice("无法核对当前依据，请稍后再试。");
      } finally {
        if (!signal.aborted) timer = setTimeout(refresh, 15000);
      }
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [reportId, inspectionId, installationId]);

  async function start() {
    const signal = session.current?.signal;
    if (!signal || signal.aborted || running.current || !current() || !item || disabled ||
        !checked.includes(item.sources[0].version)) return;
    running.current = true;
    setBusy(true);
    setNotice("");
    const fields = { report_id: reportId, inspection_id: item.inspection_id,
      installation_id: plugin, reviewed: [...checked].sort() };
    const input = JSON.stringify(fields);
    const key = attempt.current?.input === input ? attempt.current.key : crypto.randomUUID();
    attempt.current = { input, key };
    try {
      const task = await startIqcEvidence({ ...fields, request_key: key }, signal);
      if (!signal.aborted && current()) {
        setChecked([]);
        attempt.current = null;
        ctx.selectTask(task);
      }
    } catch (error) {
      if (signal.aborted || !current()) return;
      const status = (error as {response?: {status?: number}})?.response?.status;
      if (status && status >= 400 && status < 500) {
        setOptions([]);
        setChecked([]);
        setNotice("未能发起取证，请重新打开并核对可用依据。");
      } else {
        setNotice("暂未确认任务是否创建。可用相同选择重试。");
      }
    } finally {
      running.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  if (!options.length) return notice ? <p role="status">{notice}</p> : null;
  return <fieldset disabled={busy || disabled} style={{ minWidth: 0, marginBlock: 12 }}>
    <legend>来料异常取证</legend>
    <label>已关联的拒收检验单
      <select aria-label="已关联的拒收检验单" style={{ width: "100%" }} value={item ? selected : ""}
        onChange={e => { setSelected(e.target.value); setChecked([]); setNotice(""); }}>
        <option value="">选择检验单</option>
        {options.map(row => <option key={row.inspection_id} value={row.inspection_id}>{row.sources[0].label}</option>)}
      </select>
    </label>
    {item && <>
      <p>逐项核对要读取的依据。检验单必选。{item.sources.some(s => s.kind === "控制计划") && "选择控制计划时须同时核对关联的 PFMEA。"}</p>
      {item.sources.map(source => <div key={source.version} style={{ overflowWrap: "anywhere", marginBlock: 6 }}>
        <Checkbox checked={checked.includes(source.version)}
          disabled={busy || disabled || (source.kind === "控制计划" && !hasPfmea)}
          onChange={e => {
            const add = e.target.checked;
            setChecked(values => add ? [...values, source.version] : values.filter(value =>
              value !== source.version && (source.kind !== "PFMEA" ||
                !item.sources.some(s => s.kind === "控制计划" && s.version === value))));
          }}>{source.kind} · {source.label}</Checkbox>
      </div>)}
      <p>独立任务由固定执行器领取。只读所选依据，不审批或保存业务草稿。</p>
      {checked.length > 20 && <p>单次最多核对 20 项。</p>}
      <Button loading={busy} disabled={disabled || !checked.includes(item.sources[0].version) || checked.length > 20}
        onClick={() => void start()}>发起独立取证任务</Button>
    </>}
    {notice && <p role="status">{notice}</p>}
  </fieldset>;
}
