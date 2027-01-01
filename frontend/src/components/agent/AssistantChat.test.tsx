import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import client from "../../api/client";
import { askQuestion } from "../../api/search";
import type { QAResponse } from "../../api/search";
import { useAuthStore } from "../../store/authStore";
import type { User } from "../../types";
import AssistantChat from "./AssistantChat";
import { AgentTaskProvider, useAgentTaskContext } from "./AgentTaskContext";
import { PageAssistantProvider } from "./PageAssistant";
import { getTaskAvailability, listTaskInstallations, listModelDeployments } from "../../api/agentTasks";
import R6ReportAssistant, { R6SuggestionHistory } from "../capa/R6ReportAssistant";

vi.mock("../../api/agentTasks", () => ({
  getTaskAvailability: vi.fn(), listTaskInstallations: vi.fn(), listModelDeployments: vi.fn(),
}));
vi.mock("../../api/client", () => ({ default: { post: vi.fn() } }));
vi.mock("../../api/search", () => ({ askQuestion: vi.fn() }));

const post = vi.mocked(client.post);
const ask = vi.mocked(askQuestion);
const user: User = {
  user_id: "user-a",
  username: "reviewer",
  display_name: null,
  email: null,
  role_key: "viewer",
  permissions: { knowledge_graph: 1 },
  product_lines: [],
  bypass_row_level_security: false,
  is_active: true,
};

const response: QAResponse = {
  answer: "参考历史记录 [1]。",
  sources: [{
    entity_type: "capa",
    entity_id: "document-id",
    document_no: "CAPA-001",
    chunk_text: "<script>来源正文</script>",
    relevance_score: 0.9,
  }],
  llm_available: true,
  query_time_ms: 1,
};

beforeEach(() => {
  vi.mocked(getTaskAvailability).mockReset().mockResolvedValue({ enabled: true });
  vi.mocked(listTaskInstallations).mockReset().mockResolvedValue({ items: [] });
  vi.mocked(listModelDeployments).mockReset().mockResolvedValue({ items: [] });
  post.mockReset();
  ask.mockReset();
  localStorage.setItem("access_token", "token-a");
  useAuthStore.setState({ user, token: "token-a", currentFactoryId: null });
});

it("supports knowledge-only access and displays plain-text citations", async () => {
  const input = userEvent.setup();
  ask.mockResolvedValue(response);
  const { container } = render(
    <AssistantChat contextLabel="当前报告 CAPA-001">
      <button>查看报告分析</button>
    </AssistantChat>,
  );
  expect(screen.getByText("当前报告 CAPA-001")).toBeVisible();
  expect(screen.getByRole("button", { name: "查看报告分析" })).toBeVisible();
  expect(screen.queryByText("你好，我是你的质量助手。")).toBeNull();

  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "有哪些相似案例？");
  await input.click(screen.getByRole("button", { name: "发送" }));
  expect(ask).toHaveBeenCalledExactlyOnceWith({ question: "有哪些相似案例？" }, expect.any(AbortSignal));
  expect(post).not.toHaveBeenCalled();
  expect(screen.getByText("有哪些相似案例？")).toBeVisible();
  expect(await screen.findByText("参考历史记录 [1]。")).toBeVisible();
  await input.click(screen.getByText("参考资料（1）"));
  expect(screen.getByText("CAPA-001")).toBeVisible();
  expect(screen.getByText("<script>来源正文</script>")).toBeVisible();
  expect(container.querySelector("script")).toBeNull();
});

it("lets an employee with only agent_task CREATE ask the assistant without sending report material", async () => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, role_key: "field_qe", permissions: { agent_task: 2 } } });
  const answer = { ...response, answer: "可以先明确抽样计划。", sources: [] };
  post.mockResolvedValue({ data: answer });
  render(
    <AssistantChat contextLabel="当前报告 8D-001">
      <p>报告正文、客户资料和草稿</p>
    </AssistantChat>,
  );

  expect(screen.getByText("报告正文、客户资料和草稿")).toBeVisible();
  expect(screen.queryByRole("button", { name: "知识问答" })).not.toBeInTheDocument();
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), " 如何安排抽样？ {Enter}");
  expect(await screen.findByText(answer.answer)).toBeVisible();
  expect(post).toHaveBeenCalledExactlyOnceWith(
    "/agent/assistant",
    { question: "如何安排抽样？" },
    { signal: expect.any(AbortSignal), timeout: 125000 },
  );
  expect(ask).not.toHaveBeenCalled();
});

it("defaults to AI conversation and lets employees with both permissions select knowledge Q&A", async () => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, knowledge_graph: 1 } } });
  const answer = { ...response, answer: "可以制定复查计划。", sources: [] };
  post.mockResolvedValue({ data: answer });
  ask.mockResolvedValue(response);
  render(<AssistantChat />);

  expect(screen.getByRole("button", { name: "AI 对话" })).toHaveAttribute("aria-pressed", "true");
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "如何复查措施？{Enter}");
  expect(await screen.findByText(answer.answer)).toBeVisible();
  expect(ask).not.toHaveBeenCalled();

  await input.click(screen.getByRole("button", { name: "知识问答" }));
  expect(screen.getByRole("button", { name: "知识问答" })).toHaveAttribute("aria-pressed", "true");
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "有相似的历史案例吗？{Enter}");
  expect(await screen.findByText(response.answer)).toBeVisible();
  expect(post).toHaveBeenCalledOnce();
  expect(ask).toHaveBeenCalledExactlyOnceWith({ question: "有相似的历史案例吗？" }, expect.any(AbortSignal));
});

it("shows the empty-page greeting and disables chat without either required permission", () => {
  useAuthStore.setState({ user: { ...user, role_key: "admin", permissions: { agent_task: 1 } } });
  render(<AssistantChat />);

  expect(screen.getByText("你好，我是你的质量助手。")).toBeVisible();
  expect(screen.getByText("当前账号没有 AI 对话或知识问答权限。")).toBeVisible();
  expect(screen.getByRole("textbox", { name: "输入问题" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
  expect(post).not.toHaveBeenCalled();
  expect(ask).not.toHaveBeenCalled();
});

it("keeps revision drafts local, shows their interpretation, and clears drafts when modes switch", async () => {
  const input = userEvent.setup();
  const send = vi.fn();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, knowledge_graph: 1 } } });
  const interpret = vi.fn((text: string) => text.includes("精简")
    ? { error: "", label: "精简表述、补充验证方法" }
    : { error: "未识别修改方向。", label: "" });
  ask.mockResolvedValue(response);
  render(<AssistantChat revision={{ send, interpret, examples: ["精简并补充验证"] }} />);

  const draft = screen.getByRole("textbox", { name: "修改意见" });
  await input.type(draft, "厂内数据");
  expect(screen.getByText("未识别修改方向。")).toBeVisible();
  expect(screen.getByRole("button", { name: "重新生成" })).toBeDisabled();
  await input.click(screen.getByRole("button", { name: "AI 对话" }));
  expect(screen.getByRole("textbox", { name: "输入问题" })).toHaveValue("");
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "未发送的普通问题");
  await input.click(screen.getByRole("button", { name: "知识问答" }));
  expect(screen.getByRole("textbox", { name: "输入问题" })).toHaveValue("");
  expect(post).not.toHaveBeenCalled();
  expect(ask).not.toHaveBeenCalled();

  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "未发送的问题");
  await input.click(screen.getByRole("button", { name: "修改建议" }));
  expect(screen.getByRole("textbox", { name: "修改意见" })).toHaveValue("");
  await input.click(screen.getByRole("button", { name: "精简并补充验证" }));
  const opinion = " 精简并补充验证，厂内数据 ";
  fireEvent.change(screen.getByRole("textbox", { name: "修改意见" }), { target: { value: opinion } });
  expect(screen.getByText("仅发送修改方向 · 精简表述、补充验证方法")).toBeVisible();
  await input.click(screen.getByRole("button", { name: "重新生成" }));
  expect(send).toHaveBeenCalledExactlyOnceWith(opinion);
  expect(post).not.toHaveBeenCalled();
  expect(ask).not.toHaveBeenCalled();

  await input.click(screen.getByRole("button", { name: "知识问答" }));
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "如何验证措施？{Enter}");
  expect(ask).toHaveBeenCalledExactlyOnceWith({ question: "如何验证措施？" }, expect.any(AbortSignal));
});

it("prioritizes newly available report revisions and drops their draft when that mode closes", async () => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, knowledge_graph: 1 } } });
  const revision = { send: vi.fn(), interpret: () => ({ error: "", label: "精简表述" }), examples: [] };
  const { rerender } = render(<AssistantChat />);
  await input.click(screen.getByRole("button", { name: "知识问答" }));
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "原知识问答草稿");

  rerender(<AssistantChat revision={revision} />);
  expect(screen.getByRole("button", { name: "修改建议" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("textbox", { name: "修改意见" })).toHaveValue("");
  await input.type(screen.getByRole("textbox", { name: "修改意见" }), "报告私有修改意见");

  rerender(<AssistantChat />);
  expect(screen.getByRole("button", { name: "AI 对话" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("textbox", { name: "输入问题" })).toHaveValue("");
  expect(revision.send).not.toHaveBeenCalled();
  expect(post).not.toHaveBeenCalled();
  expect(ask).not.toHaveBeenCalled();
});

it.each([
  [403, "无法访问当前页面或本次对话所需的资料，请核对权限。"],
  [503, "AI 模型暂未就绪，请稍后再试。"],
])("shows the AI conversation error for HTTP %i without falling back to knowledge Q&A", async (status, message) => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, knowledge_graph: 1 } } });
  post.mockRejectedValue({ isAxiosError: true, response: { status } });
  render(<AssistantChat />);

  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "如何维护检验记录？{Enter}");
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(post).toHaveBeenCalledOnce();
  expect(ask).not.toHaveBeenCalled();
});

it("drops the AI conversation and its draft on revocation while keeping authorized knowledge Q&A", async () => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, knowledge_graph: 1 } } });
  let finish!: (value: { data: QAResponse }) => void;
  post.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  ask.mockResolvedValue({ ...response, answer: "知识问答的新回答。" });
  render(<AssistantChat />);
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "撤权前的普通问题{Enter}");
  const signal = post.mock.calls[0][2]?.signal;
  expect(screen.getByText("AI 助手正在回答…")).toBeVisible();
  expect(screen.getByRole("timer")).toBeVisible();
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "未发出的普通草稿");

  act(() => useAuthStore.setState({ user }));
  expect(signal?.aborted).toBe(true);
  expect(screen.getByRole("textbox", { name: "输入问题" })).toHaveValue("");
  expect(screen.queryByText("撤权前的普通问题")).not.toBeInTheDocument();
  expect(screen.queryByRole("timer")).toBeNull();
  await act(async () => finish({ data: response }));
  expect(screen.queryByText(response.answer)).not.toBeInTheDocument();
  expect(ask).not.toHaveBeenCalled();

  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "还有哪些已发布案例？{Enter}");
  expect(await screen.findByText("知识问答的新回答。")).toBeVisible();
  expect(ask).toHaveBeenCalledExactlyOnceWith({ question: "还有哪些已发布案例？" }, expect.any(AbortSignal));
});

it("waits through IME confirmation, supports Shift+Enter, and lets the user retry a failed request", async () => {
  const input = userEvent.setup();
  ask.mockRejectedValueOnce(new Error("network unavailable")).mockResolvedValueOnce(response);
  render(<AssistantChat />);
  const draft = screen.getByRole("textbox", { name: "输入问题" });

  await input.type(draft, "第一行");
  fireEvent.compositionStart(draft);
  fireEvent.keyDown(draft, { key: "Enter", isComposing: true, keyCode: 229 });
  fireEvent.compositionEnd(draft);
  expect(ask).not.toHaveBeenCalled();

  await input.keyboard("{Shift>}{Enter}{/Shift}第二行");
  expect(draft).toHaveValue("第一行\n第二行");
  expect(ask).not.toHaveBeenCalled();

  await input.keyboard("{Enter}");
  expect(ask).toHaveBeenCalledWith({ question: "第一行\n第二行" }, expect.any(AbortSignal));
  expect(await screen.findByRole("alert")).toHaveTextContent("未能获取回答，请重试。");

  await input.type(draft, "再问一次{Enter}");
  expect(await screen.findByText("参考历史记录 [1]。")).toBeVisible();
});

it.each(["identity", "permission", "route or close"] as const)(
  "cancels requests and discards stale answers after %s changes",
  async (change) => {
    const input = userEvent.setup();
    let finish!: (value: QAResponse) => void;
    ask.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    const { rerender } = render(<AssistantChat key="previous-page" />);
    await input.type(screen.getByRole("textbox", { name: "输入问题" }), "旧会话问题{Enter}");
    expect(screen.getByText("正在查找资料…")).toBeVisible();
    const signal = ask.mock.calls[0][1];

    if (change === "identity") {
      act(() => {
        localStorage.setItem("access_token", "token-b");
        useAuthStore.setState({ user: { ...user, user_id: "user-b" }, token: "token-b" });
      });
    } else if (change === "permission") {
      act(() => useAuthStore.setState({ user: { ...user, permissions: {} } }));
    } else {
      rerender(<AssistantChat key="current-page" />);
    }
    expect(signal?.aborted).toBe(true);

    await act(async () => finish(response));
    expect(screen.queryByText("旧会话问题")).toBeNull();
    expect(screen.queryByText("参考历史记录 [1]。")).toBeNull();
  },
);

const first = "00000000-0000-4000-8000-000000000001";
const second = "00000000-0000-4000-8000-000000000002";

function allowChat() {
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, capa: 3 } } });
}

function submit(question: string) {
  const input = screen.getByRole("textbox", { name: "输入问题" });
  fireEvent.change(input, { target: { value: question } });
  fireEvent.keyDown(input, { key: "Enter" });
}

function TaskState({ id }: { id?: string }) {
  const tasks = useAgentTaskContext(id);
  return <div>
    {tasks?.available && "可用"}
    {tasks?.open && <div>任务已打开</div>}
    {tasks?.creationReportId && <div>准备任务 {tasks.creationReportId}</div>}
  </div>;
}

it("sends only the menu key on a general page, and opens tasks only on the employee's click", async () => {
  allowChat();
  post.mockResolvedValue({ data: { ...response, actions: ["open_tasks", "prepare_task", "show_history", "suggest_d5"] } });
  render(<AgentTaskProvider>
    <PageAssistantProvider pageKey="/fmea/private-detail?customer=ABC" menu={{ key: "/fmea", label: "失效分析" }}>
      <TaskState />
      <p>未保存的客户正文</p>
    </PageAssistantProvider>
  </AgentTaskProvider>);
  await screen.findByText("可用");
  fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
  expect(await screen.findByText("当前页面 · 失效分析")).toBeVisible();
  expect(post).not.toHaveBeenCalled();
  submit("下一步呢？");
  const log = within(screen.getByRole("log"));
  const open = await log.findByRole("button", { name: "打开 Agent 任务" });
  expect(log.getAllByRole("button")).toEqual([open]);
  expect(post.mock.calls[0][1]).toEqual({ question: "下一步呢？", page: "/fmea" });
  expect(screen.queryByText("任务已打开")).not.toBeInTheDocument();
  fireEvent.click(open);
  expect(screen.getByText("任务已打开")).toBeVisible();
  expect(screen.queryByText(/准备任务/)).not.toBeInTheDocument();
});

it.each(["d4", "d5"] as const)("binds Pi's %s action to the single existing report flow", async (step) => {
  allowChat();
  post.mockResolvedValue({ data: { ...response, actions: ["analyze_d4", "suggest_d5", "suggest_d5", "unknown", "show_history"] } });
  render(<PageAssistantProvider pageKey="local-page">
    <R6ReportAssistant reportId={first} reportLabel="8D-私有编号" step={step}
      canStart productLine="private-line" onWritten={vi.fn()} />
    <p>当前报告中的客户资料和未保存的正文</p>
  </PageAssistantProvider>);
  fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
  await screen.findByText(new RegExp("8D-私有编号 · " + step.toUpperCase()));
  expect(post).not.toHaveBeenCalled();
  expect(listTaskInstallations).not.toHaveBeenCalled();
  submit("下一步呢？");
  const log = within(screen.getByRole("log"));
  const name = step === "d4" ? "分析当前报告的根因" : "根据根因提出措施";
  const begin = await log.findByRole("button", { name });
  expect(log.getByRole("button", { name: "查看报告历史建议" })).toBeVisible();
  expect(log.getAllByRole("button")).toHaveLength(2);
  expect(screen.getAllByRole("button", { name })).toHaveLength(1);
  expect(post.mock.calls[0][1]).toEqual({ question: "下一步呢？", report_id: first });
  expect(listTaskInstallations).not.toHaveBeenCalled();
  fireEvent.click(begin);
  expect(await screen.findByText(step === "d5" ? "没有可用的 D5 批准模型，可继续手工维护。" : "当前报告没有可用的批准配置，可继续手工维护。")).toBeVisible();
  expect(listTaskInstallations).toHaveBeenCalledExactlyOnceWith(first, expect.any(AbortSignal));
  expect(screen.queryByRole("button", { name })).toBeNull();
  submit("现在还能做什么？");
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  expect(post.mock.calls[1][1]).toEqual({ question: "现在还能做什么？", report_id: first, analysis_unavailable: true });
  expect(log.queryByRole("button", { name })).toBeNull();
});

it("cancels old questions and prepares only the currently registered report in the task drawer", async () => {
  allowChat();
  let finish!: (reply: unknown) => void;
  const reply = { data: { ...response, actions: ["prepare_task", "analyze_d4"] } };
  post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; })).mockResolvedValue(reply);
  function tree(id: string, target: string) {
    return <AgentTaskProvider>
      <PageAssistantProvider pageKey="same-route">
        <TaskState id={target} />
        <R6SuggestionHistory capaId={id} stepLabel="D3 临时措施" reportLabel={id === first ? "8D-001" : "8D-002"} />
      </PageAssistantProvider>
    </AgentTaskProvider>;
  }
  const view = render(tree(first, first));
  await screen.findByText("可用");
  fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
  await screen.findByText("8D 报告 8D-001 · D3 临时措施");
  submit("上份报告的问题");
  const signal = post.mock.calls[0][2]?.signal;
  view.rerender(tree(second, first));
  expect(signal?.aborted).toBe(true);
  await act(async () => finish(reply));
  expect(screen.queryByText(response.answer)).toBeNull();
  expect(screen.getByText("8D 报告 8D-002 · D3 临时措施")).toBeVisible();
  submit("报告已变更");
  await screen.findByText(response.answer);
  expect(within(screen.getByRole("log")).queryAllByRole("button")).toHaveLength(0);
  view.rerender(tree(second, second));
  submit("准备任务");
  const prepare = await screen.findByRole("button", { name: "前往 Agent 任务设置" });
  expect(post.mock.calls[2][1]).toEqual({ question: "准备任务", report_id: second, analysis_unavailable: true });
  expect(screen.queryByText("任务已打开")).toBeNull();
  expect(screen.queryByRole("button", { name: "以本报告创建任务" })).toBeNull();
  fireEvent.click(prepare);
  expect(screen.getByText("任务已打开")).toBeVisible();
  expect(screen.getByText("准备任务 " + second)).toBeVisible();
});

it("revokes analysis on local edits and drops the reply on navigation or account disablement", async () => {
  allowChat();
  post.mockResolvedValue({ data: { ...response, actions: ["analyze_d4", "open_tasks", "prepare_task"] } });
  function tree(pageKey: string, canStart: boolean) {
    return <PageAssistantProvider pageKey={pageKey}>
      <R6ReportAssistant reportId={first} reportLabel="8D-001" step="d4"
        canStart={canStart} productLine="line" onWritten={vi.fn()} />
    </PageAssistantProvider>;
  }
  const view = render(tree("a", true));
  fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
  await screen.findByText(/8D-001 · D4/);
  submit("还有什么？");
  const log = within(screen.getByRole("log"));
  const button = await log.findByRole("button", { name: "分析当前报告的根因" });
  expect(log.getAllByRole("button")).toEqual([button]);
  view.rerender(tree("a", false));
  expect(screen.queryByRole("button", { name: "分析当前报告的根因" })).toBeNull();
  fireEvent.click(button);
  expect(listTaskInstallations).not.toHaveBeenCalled();
  view.rerender(tree("b", false));
  expect(screen.queryByText(response.answer)).toBeNull();
  submit("还有什么？");
  await screen.findByText(response.answer);
  expect(post.mock.calls[1][1]).toEqual({ question: "还有什么？", report_id: first, analysis_unavailable: true });
  expect(within(screen.getByRole("log")).queryAllByRole("button")).toHaveLength(0);
  act(() => useAuthStore.setState({ user: { ...user, is_active: false, permissions: { agent_task: 2, capa: 3 } } }));
  await waitFor(() => expect(screen.getByRole("textbox", { name: "输入问题" })).toBeDisabled());
  expect(screen.queryByText(response.answer)).toBeNull();
  expect(listTaskInstallations).not.toHaveBeenCalled();
});

it("keeps unsaved history edits when the shortcut moves next to an answer", async () => {
  allowChat();
  post.mockResolvedValue({ data: { ...response, actions: ["show_history"] } });
  render(<AssistantChat report={{ id: first, history: <input aria-label="历史建议编辑" /> }} />);
  fireEvent.click(screen.getByRole("button", { name: "查看报告历史建议" }));
  fireEvent.change(screen.getByLabelText("历史建议编辑"), { target: { value: "未保存的建议" } });
  submit("下一步呢？");
  const log = within(screen.getByRole("log"));
  const close = await log.findByRole("button", { name: "收起历史建议" });
  expect(screen.getByLabelText("历史建议编辑")).toHaveValue("未保存的建议");
  expect(post.mock.calls[0][1]).toEqual({ question: "下一步呢？", report_id: first, analysis_unavailable: true });
  fireEvent.click(close);
  expect(screen.queryByLabelText("历史建议编辑")).toBeNull();
});

it("offers another D4 hypothesis on a saved report without opening history or starting a task", async () => {
  allowChat();
  post.mockResolvedValue({ data: { ...response, actions: ["alternative_d4"] } });
  render(<PageAssistantProvider pageKey="saved">
    <R6ReportAssistant reportId={first} reportLabel="8D-1" step="d4"
      hasRoot canStart productLine="line" onWritten={vi.fn()} />
  </PageAssistantProvider>);
  fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
  submit("还有没有别的根因？");
  const log = within(screen.getByRole("log"));
  const action = await log.findByRole("button", { name: "分析其他可能根因" });
  expect(post.mock.calls[0][1]).toEqual({ question: "还有没有别的根因？", report_id: first });
  expect(screen.getByRole("button", { name: "查看报告历史建议" })).toHaveAttribute("aria-expanded", "false");
  expect(listTaskInstallations).not.toHaveBeenCalled();
  fireEvent.click(action);
  await waitFor(() => expect(listTaskInstallations).toHaveBeenCalledTimes(1));
});

const lotReply = {
  ...response, answer: "抽检 32 件，记录不合格 3 件。",
  sources: [{ ...response.sources[0], entity_type: "iqc", document_no: "IQC-118", chunk_text: "截面直径低于下限" }],
  investigation: {
    receipt: "protected", lot_no: "QA-3", choices: [], unknown: ["整批数量待核实"],
    checks: ["更换批次做对照"], followups: ["核对实测值和规格限"],
  },
};

it("resolves an ambiguous lot, checks evidence on a page change and clears it on revocation", async () => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, iqc: 1 } }, currentFactoryId: "factory-a" });
  post.mockResolvedValueOnce({ data: {
    ...lotReply, answer: "请选择", sources: [],
    investigation: { ...lotReply.investigation, lot_no: "", receipt: "choose", followups: [],
      choices: [{ inspection_id: "document-id", label: "IQC-118 · QA-3" }] },
  } }).mockResolvedValueOnce({ data: {
    ...lotReply, investigation: { ...lotReply.investigation, production: {
      lot_no: "QA-3", product_line_code: "test", groups: [{
        factory_id: "factory-a", product_line_code: "test", material_code: "SEAL", gaps: [], sync: [], lessons: [],
        facts: [{ kind: "order", source_id: "order-id", version: "v1", fields: { production_lot: "P1123" } }],
      }],
    } },
  } }).mockResolvedValueOnce({ status: 204 });
  const page = (key: string, label: string) => (
    <PageAssistantProvider pageKey={key} menu={{ key, label }}>
      <div>{label}</div>
    </PageAssistantProvider>
  );
  const view = render(page("/dashboard", "工作台"));
  await input.click(screen.getByRole("button", { name: "AI 助手" }));
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "查一下 QA-3 批次{Enter}");
  await input.click(await screen.findByRole("button", { name: "IQC-118 · QA-3" }));
  expect(post.mock.calls[1][1]).toEqual({
    question: "调查所选检验单", page: "/dashboard", lot_choice: "document-id", lot_receipt: "choose",
  });
  expect(post.mock.calls[1][2]?.params).toEqual({ factory_id: "factory-a" });
  expect(await screen.findByText("截面直径低于下限")).toBeVisible();
  await input.click(screen.getByText("查看生产追溯与来源"));
  expect(screen.getByText("P1123")).toBeVisible();
  expect(screen.getByRole("link", { name: /查看原单/ })).toHaveAttribute("href", "/iqc/inspections/document-id");
  expect(screen.getByText("整批数量待核实")).toBeVisible();
  expect(screen.getByText("更换批次做对照")).toBeVisible();
  view.rerender(page("/iqc", "来料检验"));
  expect(await screen.findByText("截面直径低于下限")).toBeVisible();
  expect(post.mock.calls[2].slice(0, 2)).toEqual(["/agent/assistant/lot/check", { receipt: "protected" }]);
  post.mockRejectedValueOnce({ isAxiosError: true, response: { status: 403 } });
  fireEvent.focus(window);
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("调查依据已失效"));
  expect(screen.queryByText("截面直径低于下限")).toBeNull();
  expect(screen.queryByText("P1123")).toBeNull();
  expect(screen.queryByRole("link")).toBeNull();
});

it("sends the signed lot reference alone for follow-up and discards previous-page work", async () => {
  const input = userEvent.setup();
  useAuthStore.setState({ user: { ...user, permissions: { agent_task: 2, iqc: 1 } } });
  let finish!: (answer: unknown) => void;
  post.mockResolvedValueOnce({ data: { ...response, answer: "一般方法", sources: [] } })
    .mockResolvedValueOnce({ data: lotReply })
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  const view = render(<AssistantChat page="/iqc" pageKey="first" />);
  const box = screen.getByRole("textbox", { name: "输入问题" });
  await input.type(box, "如何验证？{Enter}");
  await input.type(box, "查询 QA-3 批次{Enter}");
  await input.click(await screen.findByRole("button", { name: "核对实测值和规格限" }));
  expect(post.mock.calls[2][1]).toEqual({ question: "核对实测值和规格限", lot_receipt: "protected", page: "/iqc" });
  view.rerender(<AssistantChat page="/iqc" pageKey="second" />);
  expect(post.mock.calls[2][2]?.signal?.aborted).toBe(true);
  await act(async () => { finish({ data: lotReply }); });
  expect(screen.queryByText("截面直径低于下限")).toBeNull();
  expect(screen.getByText("一般方法")).toBeVisible();
});
