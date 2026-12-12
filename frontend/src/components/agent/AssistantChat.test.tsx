import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { askQuestion } from "../../api/search";
import type { QAResponse } from "../../api/search";
import { useAuthStore } from "../../store/authStore";
import type { User } from "../../types";
import AssistantChat from "./AssistantChat";

vi.mock("../../api/search", () => ({ askQuestion: vi.fn() }));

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
  ask.mockReset();
  localStorage.setItem("access_token", "token-a");
  useAuthStore.setState({ user, token: "token-a", currentFactoryId: null });
});

it("shows the page context and submits only the question, with plain-text citations", async () => {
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
  expect(ask).toHaveBeenCalledOnce();
  expect(ask).toHaveBeenCalledWith({ question: "有哪些相似案例？" }, expect.any(AbortSignal));
  expect(screen.getByText("有哪些相似案例？")).toBeVisible();
  expect(await screen.findByText("参考历史记录 [1]。")).toBeVisible();
  await input.click(screen.getByText("参考资料（1）"));
  expect(screen.getByText("CAPA-001")).toBeVisible();
  expect(screen.getByText("<script>来源正文</script>")).toBeVisible();
  expect(container.querySelector("script")).toBeNull();
});

it("shows the empty-page greeting and blocks knowledge questions without VIEW permission", () => {
  useAuthStore.setState({ user: { ...user, role_key: "admin", permissions: {} } });
  render(<AssistantChat />);

  expect(screen.getByText("你好，我是你的质量助手。")).toBeVisible();
  expect(screen.getByText("当前账号没有知识问答权限。")).toBeVisible();
  expect(screen.getByRole("textbox", { name: "输入问题" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
  expect(ask).not.toHaveBeenCalled();
});

it("keeps revision drafts local, shows their interpretation, and clears drafts when modes switch", async () => {
  const input = userEvent.setup();
  const send = vi.fn();
  const interpret = vi.fn((text: string) => text.includes("精简")
    ? { error: "", label: "精简表述、补充验证方法" }
    : { error: "未识别修改方向。", label: "" });
  ask.mockResolvedValue(response);
  render(<AssistantChat revision={{ send, interpret, examples: ["精简并补充验证"] }} />);

  const draft = screen.getByRole("textbox", { name: "修改意见" });
  await input.type(draft, "厂内数据");
  expect(screen.getByText("未识别修改方向。")).toBeVisible();
  expect(screen.getByRole("button", { name: "重新生成" })).toBeDisabled();
  await input.click(screen.getByRole("button", { name: "知识问答" }));
  expect(screen.getByRole("textbox", { name: "输入问题" })).toHaveValue("");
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
  expect(ask).not.toHaveBeenCalled();

  await input.click(screen.getByRole("button", { name: "知识问答" }));
  await input.type(screen.getByRole("textbox", { name: "输入问题" }), "如何验证措施？{Enter}");
  expect(ask).toHaveBeenCalledExactlyOnceWith({ question: "如何验证措施？" }, expect.any(AbortSignal));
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
