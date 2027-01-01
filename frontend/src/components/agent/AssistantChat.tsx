import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ComponentRef, ReactNode } from "react";
import { CloseOutlined, RobotOutlined, SendOutlined } from "@ant-design/icons";
import { Button, Input, theme, Typography } from "antd";
import { isAxiosError } from "axios";
import { askAssistant, type AssistantResponse, type LotContext } from "../../api/agentAssistant";
import { registerCapaRequest } from "../../api/capaRequestOwnership";
import { askQuestion } from "../../api/search";
import type { QAResponse } from "../../api/search";
import { PermissionLevel, usePermission } from "../../hooks/usePermission";
import { useAuthStore } from "../../store/authStore";
import { useCapaCredentialIdentity } from "../capa/useCapaViewRequests";
import ElapsedTime from "./ElapsedTime";
import LotAnswer from "./LotAnswer";
import { useAgentTaskContext } from "./AgentTaskContext";

interface Revision {
  interpret: (text: string) => { error: string; label: string };
  send: (text: string) => void;
  examples: string[];
}

interface AssistantChatProps {
  children?: ReactNode;
  contextLabel?: string;
  page?: string;
  pageKey?: string;
  report?: {
    id: string;
    history: ReactNode;
    analysis?: { name: "analyze_d4" | "alternative_d4" | "suggest_d5"; start: () => void };
  };
  onShowTasks?: () => void;
  revision?: Revision;
  onClose?: () => void;
}

type QuestionMode = "assistant" | "knowledge";
type ChatMode = "revision" | QuestionMode;
type QuestionReply = { answer: AssistantResponse; actions?: string[] } | { error: string };

interface QuestionTurn {
  mode: QuestionMode;
  question: string;
  reply?: QuestionReply;
}

const modeLabels: Record<ChatMode, string> = {
  revision: "修改建议",
  assistant: "AI 对话",
  knowledge: "知识问答",
};

function questionError(error: unknown, mode: QuestionMode) {
  const status = isAxiosError(error) ? error.response?.status : undefined;
  if (status === 403) return mode === "assistant"
    ? "无法访问当前页面或本次对话所需的资料，请核对权限。"
    : "无法访问本次问答所需的资料。";
  if (status === 503) return mode === "assistant"
    ? "AI 模型暂未就绪，请稍后再试。"
    : "知识问答服务暂不可用，请稍后再试。";
  return "未能获取回答，请重试。";
}

function Answer({ answer }: { answer: QAResponse }) {
  const { token } = theme.useToken();

  return (
    <>
      <div>{answer.answer}</div>
      {answer.sources.length > 0 && (
        <details style={{ marginTop: 12, color: token.colorTextSecondary }}>
          <summary style={{ cursor: "pointer" }}>参考资料（{answer.sources.length}）</summary>
          <ol style={{ margin: "8px 0 0", paddingInlineStart: 22 }}>
            {answer.sources.map((source, index) => (
              <li key={index} style={{ marginBottom: 8 }}>
                <Typography.Text strong>{source.document_no || source.entity_type}</Typography.Text>
                <div>{source.chunk_text}</div>
              </li>
            ))}
          </ol>
        </details>
      )}
    </>
  );
}

interface ComposerProps {
  revision?: Revision;
  mode?: ChatMode;
  busy: boolean;
  onQuestion: (mode: QuestionMode, question: string) => void;
}

function Composer({ revision, mode, busy, onQuestion }: ComposerProps) {
  const { token } = theme.useToken();
  const [draft, setDraft] = useState("");
  const composing = useRef(false);
  const input = useRef<ComponentRef<typeof Input.TextArea>>(null);
  const direction = revision && draft.trim() ? revision.interpret(draft) : undefined;
  const unavailable = mode === undefined;
  const invalidDirection = Boolean(revision && (!direction?.label || direction.error));
  const canSend = Boolean(draft.trim()) && !invalidDirection && !unavailable && (Boolean(revision) || !busy);

  function submit() {
    if (!canSend || composing.current) return;
    if (revision) revision.send(draft);
    else if (mode === "assistant" || mode === "knowledge") onQuestion(mode, draft.trim());
    setDraft("");
  }

  return (
    <form aria-label={revision ? "修改分析结果" : modeLabels[mode ?? "assistant"]} onSubmit={(event) => {
      event.preventDefault();
      submit();
    }}>
      {revision && !draft.trim() && revision.examples.length > 0 && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 10 }}>
          {revision.examples.map((example) => (
            <Button key={example} size="small" shape="round" onClick={() => {
              setDraft(example);
              input.current?.focus();
            }}>
              {example}
            </Button>
          ))}
        </div>
      )}
      <div style={{
        display: "flex", alignItems: "flex-end", gap: 8, padding: 8,
        border: "1px solid " + token.colorBorderSecondary,
        borderRadius: token.borderRadiusLG, background: token.colorBgContainer,
      }}>
        <Input.TextArea
          ref={input}
          aria-label={revision ? "修改意见" : "输入问题"}
          placeholder={revision ? "说说希望怎么调整结果" : mode === "knowledge" ? "询问质量知识或历史案例" : "说说你想了解什么"}
          value={draft}
          disabled={unavailable}
          maxLength={revision ? 240 : 500}
          autoSize={{ minRows: 1, maxRows: 5 }}
          variant="borderless"
          onChange={(event) => setDraft(event.target.value)}
          onCompositionStart={() => { composing.current = true; }}
          onCompositionEnd={() => { composing.current = false; }}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.shiftKey || composing.current
                || event.nativeEvent.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            submit();
          }}
        />
        <Button
          type="primary"
          htmlType="submit"
          icon={<SendOutlined aria-hidden="true" />}
          disabled={!canSend}
          loading={!revision && busy}
          style={{ flexShrink: 0 }}
        >
          {revision ? "重新生成" : "发送"}
        </Button>
      </div>
      {unavailable && <Typography.Text type="secondary">当前账号没有 AI 对话或知识问答权限。</Typography.Text>}
      {direction && (
        <Typography.Text type={direction.error ? "danger" : "secondary"} role="status" style={{ display: "block", marginTop: 6 }}>
          {direction.error || "仅发送修改方向 · " + direction.label}
        </Typography.Text>
      )}
    </form>
  );
}

interface QuestionAccess {
  canAskAssistant: boolean;
  canAskKnowledge: boolean;
}

function ChatControls({
  revision, canAskAssistant, canAskKnowledge, busy, onQuestion,
}: Omit<ComposerProps, "mode"> & QuestionAccess) {
  const [preferredMode, setPreferredMode] = useState<ChatMode>();
  const modes: ChatMode[] = [];
  if (revision) modes.push("revision");
  if (canAskAssistant) modes.push("assistant");
  if (canAskKnowledge) modes.push("knowledge");
  const mode = preferredMode ?? modes[0];

  return (
    <>
      {modes.length > 1 && (
        <div role="group" aria-label="聊天模式" style={{ display: "flex", gap: 6, marginBottom: 8 }}>
          {modes.map((option) => (
            <Button key={option} size="small" type={mode === option ? "default" : "text"}
              aria-pressed={mode === option} onClick={() => setPreferredMode(option)}>
              {modeLabels[option]}
            </Button>
          ))}
        </div>
      )}
      <Composer
        key={mode}
        mode={mode}
        revision={mode === "revision" ? revision : undefined}
        busy={busy}
        onQuestion={onQuestion}
      />
    </>
  );
}

function ChatSession({
  children, contextLabel, page, pageKey, report, revision, onClose, onShowTasks, canAskAssistant, canAskKnowledge,
}: AssistantChatProps & QuestionAccess) {
  const { token } = theme.useToken();
  const [turns, setTurns] = useState<QuestionTurn[]>([]);
  const pending = useRef<AbortController | null>(null);
  const scrollArea = useRef<HTMLDivElement>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const historyPanel = useRef<HTMLDivElement>(null);
  const tasks = useAgentTaskContext();
  const { current: credentialsCurrent } = useCapaCredentialIdentity();
  const { canView } = usePermission();
  const active = useAuthStore(state => state.user?.is_active !== false);

  // The server suggests action names only. Bind each one to the live page,
  // never to model-supplied parameters or a target from another report.
  const shortcuts = new Map<string, ReactNode>();
  if (active && report?.analysis) {
    const { name, start } = report.analysis;
    shortcuts.set(name, <Button onClick={() => {
      if (!credentialsCurrent()) return;
      setHistoryOpen(false);
      if (scrollArea.current) scrollArea.current.scrollTop = 0;
      start();
    }}>{name === "alternative_d4" ? "分析其他可能根因" :
      name === "analyze_d4" ? "分析当前报告的根因" : "根据根因提出措施"}</Button>);
  }
  if (active && report) {
    shortcuts.set("show_history", <Button type="link" style={{ paddingInline: 0 }} aria-expanded={historyOpen}
      onClick={() => { if (credentialsCurrent()) setHistoryOpen(open => !open); }}>
      {historyOpen ? "收起历史建议" : "查看报告历史建议"}
    </Button>);
  }

  const available = new Map(shortcuts);
  if (canAskAssistant && canView("capa") && tasks?.available && tasks.canStart) {
    const showTasks = () => {
      if (!credentialsCurrent()) return;
      tasks.setOpen(true);
      onShowTasks?.();
    };
    available.set("open_tasks", <Button onClick={showTasks}>打开 Agent 任务</Button>);
    if (report && tasks.currentReportId === report.id) {
      available.set("prepare_task", <Button onClick={() => {
        if (!credentialsCurrent()) return;
        tasks.beginCreate();
        showTasks();
      }}>前往 Agent 任务设置</Button>);
    }
  }
  const latest = turns[turns.length - 1]?.reply;
  const suggested = latest && "answer" in latest ? latest.actions ?? [] : [];
  const lot = latest && "answer" in latest ? latest.answer.investigation : undefined;
  const expire = useCallback((receipt: string) => {
    setTurns(previous => previous.map(turn =>
      turn.reply && "answer" in turn.reply && turn.reply.answer.investigation?.receipt === receipt
        ? { ...turn, reply: { error: "调查依据已失效或暂时无法复核，请重新查询。" } } : turn));
  }, []);

  useLayoutEffect(() => {
    setTurns(previous => previous.filter(({ reply, mode }) => mode === "assistant" && reply && "answer" in reply
      && !reply.answer.actions?.length && (reply.answer.investigation || !reply.answer.sources.length)));
    return () => {
      pending.current?.abort();
      pending.current = null;
    };
  }, [pageKey, page, contextLabel]);
  useLayoutEffect(() => {
    if (historyOpen) historyPanel.current?.scrollIntoView?.({ block: "start" });
  }, [historyOpen]);
  useEffect(() => {
    if (lot && scrollArea.current) {
      scrollArea.current.querySelector('[role="log"]')?.lastElementChild?.scrollIntoView?.({ block: "start" });
    } else if (turns.length && scrollArea.current) {
      scrollArea.current.scrollTop = scrollArea.current.scrollHeight;
    }
  }, [turns, lot]);

  async function sendQuestion(mode: QuestionMode, question: string, selection?: LotContext) {
    if (pending.current || !(mode === "assistant" ? canAskAssistant : canAskKnowledge)) return;
    const session = useAuthStore.getState();
    const controller = new AbortController();
    const owns = () => {
      const current = useAuthStore.getState();
      return !controller.signal.aborted && credentialsCurrent()
        && current.token === session.token
        && localStorage.getItem("access_token") === session.token
        && current.user?.user_id === session.user?.user_id
        && current.user?.tenant_id === session.user?.tenant_id
        && current.currentFactoryId === session.currentFactoryId
        && ((current.user?.permissions.agent_task ?? 0) >= PermissionLevel.CREATE) === canAskAssistant
        && ((current.user?.permissions.knowledge_graph ?? 0) >= PermissionLevel.VIEW) === canAskKnowledge;
    };
    if (!owns()) return;
    pending.current = controller;
    // Bind interceptor refreshes and late responses to the open view and credential.
    registerCapaRequest(controller.signal, owns);
    // Only one live investigation. Superseded evidence must not survive a failed recheck.
    setTurns((previous) => [...(lot ? previous.slice(0, -1) : previous), { mode, question }]);

    let reply: QuestionReply;
    try {
      if (mode === "assistant") {
        const answer = await askAssistant(question, controller.signal, {
          reportId: report?.id, page, analysisUnavailable: Boolean(report && !report.analysis),
        }, selection ?? (lot?.lot_no ? { lot_receipt: lot.receipt } : undefined));
        const actions = Array.isArray(answer.actions)
          ? [...new Set(answer.actions)].filter(name => available.has(name))
          : [];
        reply = { answer, actions };
      } else {
        reply = { answer: await askQuestion({ question }, controller.signal) };
      }
    } catch (error) {
      reply = { error: questionError(error, mode) };
    } finally {
      if (pending.current === controller) pending.current = null;
    }
    if (owns()) setTurns((previous) => [...previous.slice(0, -1), { mode, question, reply }]);
  }

  return (
    <div style={{ height: "100%", minHeight: 0, display: "flex", flexDirection: "column" }}>
      {(contextLabel || onClose) && (
        <div style={{
          flexShrink: 0, display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8,
          padding: "10px 16px", borderBottom: "1px solid " + token.colorBorderSecondary,
        }}>
          {contextLabel && <Typography.Text type="secondary">{contextLabel}</Typography.Text>}
          {onClose && <Button aria-label="关闭 AI 助手" type="text" icon={<CloseOutlined />} onClick={onClose} />}
        </div>
      )}
      <div ref={scrollArea} style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "16px 16px 12px" }}>
        {/* Keep drafts mounted, but show only one copy of a result at a time. */}
        {children ? <div hidden={historyOpen}>{children}</div> : (
          <div style={{ display: "flex", alignItems: "flex-start", gap: 10, lineHeight: 1.65 }}>
            <RobotOutlined aria-hidden style={{
              marginTop: 2, padding: 8, borderRadius: token.borderRadius, color: token.colorPrimary,
              background: token.colorPrimaryBg,
            }} />
            <div>
              <Typography.Text strong>你好，我是你的质量助手。</Typography.Text>
              {canAskAssistant && <div><Typography.Text type="secondary">你可以询问质量工作中的问题。</Typography.Text></div>}
              {canAskAssistant && canView("iqc") && <div>输入来料批号，可核对检验记录和关联依据。</div>}
              {!canAskAssistant && canAskKnowledge && (
                <div><Typography.Text type="secondary">你可以询问质量知识或查询相关历史记录。</Typography.Text></div>
              )}
            </div>
          </div>
        )}
        <div style={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 12 }}>
          {[...shortcuts].map(([name, button]) => !suggested.includes(name) && <div key={name}>{button}</div>)}
        </div>
        {/* Only the shortcut moves. Preserve unsaved edits when another answer suggests history. */}
        {active && historyOpen && <div ref={historyPanel}>{report?.history}</div>}
        <div role="log" aria-label="问答记录" style={{
          display: "grid", gridTemplateColumns: "minmax(0, 1fr)", gap: 12, marginTop: turns.length ? 16 : 0,
          whiteSpace: "pre-wrap", overflowWrap: "anywhere", lineHeight: 1.6,
        }}>
          {turns.map(({ mode, question, reply }, index) => (
            <div key={index} style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr)", gap: 8 }}>
              <div style={{
                justifySelf: "end", maxWidth: "90%", padding: "8px 12px",
                background: token.colorPrimaryBg, color: token.colorText,
                borderRadius: token.borderRadiusLG,
              }}>{question}</div>
              <div style={{
                justifySelf: "start", maxWidth: "95%", padding: "8px 12px",
                background: token.colorFillQuaternary, borderRadius: token.borderRadiusLG,
              }}>
                {!reply && (
                  <Typography.Text type="secondary">
                    {mode === "assistant" ? "AI 助手正在回答…" : "正在查找资料…"} <ElapsedTime />
                  </Typography.Text>
                )}
                {reply && ("answer" in reply
                  ? reply.answer.investigation
                    ? <LotAnswer answer={reply.answer} panel={reply.answer.investigation} pageKey={pageKey ?? page}
                        reportId={report?.id} onExpire={expire}
                        onAsk={(text, selection) => sendQuestion("assistant", text, selection)} />
                    : <Answer answer={reply.answer} />
                  : <Typography.Text role="alert" type="danger">{reply.error}</Typography.Text>)}
                {index === turns.length - 1 && suggested.map(name => available.has(name) && (
                  <div key={name} style={{ marginTop: 8 }}>{available.get(name)}</div>
                ))}
              </div>
            </div>
          ))}
        </div>
      </div>
      <div style={{
        flexShrink: 0, padding: "12px 16px", background: token.colorBgLayout,
        borderTop: "1px solid " + token.colorBorderSecondary,
      }}>
        {lot && <Button type="link" size="small" style={{ whiteSpace: "normal", height: "auto", marginBottom: 6 }}
          onClick={() => setTurns(previous => previous.slice(0, -1))}>
          {lot.lot_no ? `正在追问 ${lot.lot_no} · 结束调查` : "取消选择"}
        </Button>}
        <ChatControls
          key={revision && !historyOpen ? "revision-available" : "question-only"}
          revision={historyOpen ? undefined : revision}
          busy={turns.length > 0 && !turns[turns.length - 1].reply}
          canAskAssistant={canAskAssistant}
          canAskKnowledge={canAskKnowledge}
          onQuestion={sendQuestion}
        />
      </div>
    </div>
  );
}

export default function AssistantChat(props: AssistantChatProps) {
  const { canCreate, canView } = usePermission();
  const { identity } = useCapaCredentialIdentity();
  const userId = useAuthStore((state) => state.user?.is_active === false ? undefined : state.user?.user_id);
  const authToken = useAuthStore((state) => state.token);
  const canAskAssistant = Boolean(userId && authToken && canCreate("agent_task"));
  const canAskKnowledge = Boolean(userId && authToken && canView("knowledge_graph"));
  const sessionKey = JSON.stringify([identity, props.report?.id]);

  return <ChatSession key={sessionKey} {...props} canAskAssistant={canAskAssistant} canAskKnowledge={canAskKnowledge} />;
}
