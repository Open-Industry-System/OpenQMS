import { beforeEach, describe, expect, it, vi } from "vitest";
import client from "./client";
import { getTaskWorkflow, getTaskActivity, createTask, appendTaskMessage, controlTask, parseActivityPage } from "./agentTasks";
vi.mock("./client", () => ({ default: { get: vi.fn(), post: vi.fn() } }));
const id = "00000000-0000-4000-8000-000000000001";
const task = {
  task_id: id,
  target_capa_id: id,
  factory_id: id,
  preferred_installation_id: id,
  status: "ready",
  approval_mode: "manual",
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z"
};
const page = {
  task_id: id,
  task_status: "ready",
  run_id: null,
  run_status: null,
  lease_epoch: null,
  window_end_sequence: 0,
  next_before_sequence: null,
  items: []
};
beforeEach(() => vi.clearAllMocks());
describe("user-only task wrapper", () => {
  it("forwards exact creation body and signal without authority fields", async () => {
    vi.mocked(client.post).mockResolvedValue({ data: task });
    const body = {
      report_id: id,
      installation_id: id,
      request_key: "key",
      initial_text: "text"
    };
    const signal = new AbortController().signal;
    expect(await createTask(body, signal)).toEqual(task);
    expect(client.post).toHaveBeenCalledWith("/agent/tasks", body, { signal });
  });
  it("forwards exact append and control idempotency bodies", async () => {
    vi.mocked(client.post).mockResolvedValueOnce({ data: { message_id: id, sequence: 1, state: "accepted" } }).mockResolvedValueOnce({
      data: {
        control_id: id,
        task_id: id,
        task_status: "paused",
        run_id: id,
        run_status: "paused",
        lease_epoch: 2
      }
    });
    const append = { content: "same", idempotency_key: "key" };
    await appendTaskMessage(id, append);
    expect(client.post).toHaveBeenNthCalledWith(1, `/agent/tasks/${id}/messages`, append, { signal: undefined });
    const control = {
      action: "pause" as const,
      run_id: id,
      expected_epoch: 1,
      idempotency_key: "key"
    };
    await controlTask(id, control);
    expect(client.post).toHaveBeenNthCalledWith(2, `/agent/tasks/${id}/control`, control, { signal: undefined });
  });
  it("strictly parses response JSON/shape and forwards stable bounded query", async () => {
    vi.mocked(client.get).mockResolvedValueOnce({ data: page }).mockResolvedValueOnce({ data: "{bad json" });
    const signal = new AbortController().signal;
    await getTaskActivity(id, { page_size: 50 }, signal);
    expect(client.get).toHaveBeenCalledWith(`/agent/tasks/${id}/activity`, { params: { page_size: 50 }, signal });
    await expect(getTaskActivity(id, { page_size: 50 }, signal)).rejects.toThrow();
  });
  it("accepts a scoped evidence receipt and rejects it without its bound object", () => {
    const source = {
      receipt_id: id, source_capa_id: id, source_object_id: id,
      projection_id: "fmea.read_failure_chain", projection_digest: "a".repeat(64), data_class: "internal",
    };
    const sourced = (sources: unknown[]) => ({
      ...page, visibility: "private", window_end_sequence: 1,
      items: [{ sequence: 1, kind: "event", created_at: task.created_at, data: {
        event_id: id, task_id: id, run_id: id, event_type: "query_completed", data_class: "restricted",
        payload: { stage: null, message: null, completed: 1, total: 1 }, sources,
      } }],
    });
    expect(parseActivityPage(sourced([source])).items).toHaveLength(1);
    const { source_object_id, ...unbound } = source;
    expect(() => parseActivityPage(sourced([unbound]))).toThrow();
  });
  it.each([{ ...page, items: Array(51).fill({}) }, { ...page, window_end_sequence: "0" }, { ...page, html: "<b>secret</b>" }, {
    ...page, items: [{
      sequence: 1,
      kind: "unknown",
      created_at: task.created_at,
      data: {}
    }]
  }, {
    ...page, items: [{
      sequence: 1,
      kind: "message",
      created_at: task.created_at,
      data: {
        message_id: id,
        sequence: 1,
        author_id: id,
        content: "x",
        data_class: "restricted",
        state: "accepted"
      }
    }]
  }])("rejects malformed/unknown page fields %j", bad => expect(() => parseActivityPage(bad)).toThrow());
});
it('accepts actual TaskOut immutable deployment, strict approved choices and launch timeout',async()=>{
  const api=await import('./agentTasks');
  vi.mocked(client.post).mockResolvedValueOnce({data:{...task,model_deployment:{deployment_id:id,name:'A',version:'1',profile:'model_d5_proposal_v1'}}});
  expect((await createTask({report_id:id,installation_id:id,request_key:'k',initial_text:'x',model_deployment_id:id})).model_deployment?.name).toBe('A');
  vi.mocked(client.get).mockResolvedValue({data:{items:[{deployment_id:id,name:'A',version:'1',kind:'local',profile:'model_d5_proposal_v1'}]}});
  expect((await api.listModelDeployments()).items).toHaveLength(1);
  vi.mocked(client.post).mockResolvedValueOnce({data:{task_id:id,status:'executed'}});
  await api.launchTask(id);
  expect(client.post).toHaveBeenLastCalledWith(`/agent/tasks/${id}/launch`,{},{signal:undefined,timeout:130000});
});

it('accepts strict control-only D4 recovery checkpoints in actual R5 activity pages',()=>{
  const cp={checkpoint_type:'d4_recovery_v1',checkpoint_id:id,task_id:id,run_id:id,lease_epoch:1,tenant_generation:1,accepted_message_seq:1,update_sequence:1,protocol:'d4-recovery.v1',resume_position:'restart_from_start',created_at:task.created_at};
  expect(()=>parseActivityPage({...page,window_end_sequence:1,items:[{kind:'checkpoint',sequence:1,created_at:task.created_at,data:cp}]})).not.toThrow();
});

it('checks workflow delivery strictly while accepting legacy responses', async () => {
  const workflow = { status: 'completed', question: null, checkpoint_id: null };
  for (const data of [workflow, { ...workflow, delivery: { kind: 'proposal' } },
    { ...workflow, delivery: { kind: 'answer', message: '核对记录' } }]) {
    vi.mocked(client.get).mockResolvedValueOnce({ data });
    await expect(getTaskWorkflow(id)).resolves.toEqual(data);
  }
  for (const delivery of [{ kind: 'unknown' }, { kind: 'answer', message: {} },
    { kind: 'proposal', raw: 'hidden' }, { kind: 'answer', message: 'a'.repeat(4001) }]) {
    vi.mocked(client.get).mockResolvedValueOnce({ data: { ...workflow, delivery } });
    await expect(getTaskWorkflow(id)).rejects.toThrow();
  }
});
