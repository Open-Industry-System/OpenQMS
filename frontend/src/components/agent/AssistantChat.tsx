import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ComponentRef, ReactNode } from "react";
import { CloseOutlined, RobotOutlined, SendOutlined } from "@ant-design/icons";
import { Button, Input, theme, Typography } from "antd";
import { isAxiosError } from "axios";
import { registerCapaRequest } from "../../api/capaRequestOwnership";
import { askQuestion } from "../../api/search";
import type { QAResponse } from "../../api/search";
import { PermissionLevel, usePermission } from "../../hooks/usePermission";
import { useAuthStore } from "../../store/authStore";

interface Revision {
  interpret: (text: string) => { error: string; label: string };
  send: (text: string) => void;
  examples: string[];
}

interface AssistantChatProps {
  children?: ReactNode;
  contextLabel?: string;
  revision?: Revision;
  onClose?: () => void;
}

type QuestionReply = { answer: QAResponse } | { error: string };

interface QuestionTurn {
  question: string;
  reply?: QuestionReply;
}

function questionError(error: unknown) {
  const status = isAxiosError(error) ? error.response?.status : undefined;
  if (status === 403) return "无法访问本次问答所需的资料。";
  if (status === 503) return "知识问答服务暂不可用，请稍后再试。";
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
  busy: boolean;
  canAsk: boolean;
  onQuestion: (question: string) => void;
}

function Composer({ revision, busy, canAsk, onQuestion }: ComposerProps) {
  const { token } = theme.useToken();
  const [draft, setDraft] = useState("");
  const composing = useRef(false);
  const input = useRef<ComponentRef<typeof Input.TextArea>>(null);
  const direction = revision && draft.trim() ? revision.interpret(draft) : undefined;
  const unavailable = !revision && !canAsk;
  const invalidDirection = Boolean(revision && (!direction?.label || direction.error));
  const canSend = Boolean(draft.trim()) && !invalidDirection && !unavailable && (Boolean(revision) || !busy);

  function submit() {
    if (!canSend || composing.current) return;
    if (revision) revision.send(draft);
    else onQuestion(draft.trim());
    setDraft("");
  }

  return (
    <form aria-label={revision ? "修改分析结果" : "知识问答"} onSubmit={(event) => {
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
          placeholder={revision ? "说说希望怎么调整结果" : "询问质量知识或历史案例"}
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
      {unavailable && <Typography.Text type="secondary">当前账号没有知识问答权限。</Typography.Text>}
      {direction && (
        <Typography.Text type={direction.error ? "danger" : "secondary"} role="status" style={{ display: "block", marginTop: 6 }}>
          {direction.error || "仅发送修改方向 · " + direction.label}
        </Typography.Text>
      )}
    </form>
  );
}

function ChatSession({
  children, contextLabel, revision, onClose, canAsk,
}: AssistantChatProps & { canAsk: boolean }) {
  const { token } = theme.useToken();
  const [preferQuestion, setPreferQuestion] = useState(false);
  const [turns, setTurns] = useState<QuestionTurn[]>([]);
  const pending = useRef<AbortController | null>(null);
  const scrollArea = useRef<HTMLDivElement>(null);
  const activeRevision = preferQuestion ? undefined : revision;

  useLayoutEffect(() => () => { pending.current?.abort(); }, []);
  useEffect(() => {
    if (turns.length && scrollArea.current) {
      scrollArea.current.scrollTop = scrollArea.current.scrollHeight;
    }
  }, [turns.length]);

  async function sendQuestion(question: string) {
    if (!canAsk || pending.current) return;
    const session = useAuthStore.getState();
    const controller = new AbortController();
    const owns = () => {
      const current = useAuthStore.getState();
      return !controller.signal.aborted
        && current.token === session.token
        && localStorage.getItem("access_token") === session.token
        && current.user?.user_id === session.user?.user_id
        && current.user?.tenant_id === session.user?.tenant_id
        && current.currentFactoryId === session.currentFactoryId
        && (current.user?.permissions.knowledge_graph ?? 0) >= PermissionLevel.VIEW;
    };
    if (!owns()) return;
    pending.current = controller;
    // Bind interceptor refreshes and late responses to the open view and credential.
    registerCapaRequest(controller.signal, owns);
    setTurns((previous) => [...previous, { question }]);

    let reply: QuestionReply;
    try {
      reply = { answer: await askQuestion({ question }, controller.signal) };
    } catch (error) {
      reply = { error: questionError(error) };
    } finally {
      if (pending.current === controller) pending.current = null;
    }
    if (owns()) setTurns((previous) => [...previous.slice(0, -1), { question, reply }]);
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
        {children ?? (
          <div style={{ display: "flex", alignItems: "flex-start", gap: 10, lineHeight: 1.65 }}>
            <RobotOutlined aria-hidden style={{
              marginTop: 2, padding: 8, borderRadius: token.borderRadius, color: token.colorPrimary,
              background: token.colorPrimaryBg,
            }} />
            <div>
              <Typography.Text strong>你好，我是你的质量助手。</Typography.Text>
              <div><Typography.Text type="secondary">你可以询问质量知识或查询相关历史记录。</Typography.Text></div>
            </div>
          </div>
        )}
        <div role="log" aria-label="问答记录" style={{
          display: "grid", gap: 12, marginTop: turns.length ? 16 : 0,
          whiteSpace: "pre-wrap", overflowWrap: "anywhere", lineHeight: 1.6,
        }}>
          {turns.map(({ question, reply }, index) => (
            <div key={index} style={{ display: "grid", gap: 8 }}>
              <div style={{
                justifySelf: "end", maxWidth: "90%", padding: "8px 12px",
                background: token.colorPrimaryBg, color: token.colorText,
                borderRadius: token.borderRadiusLG,
              }}>{question}</div>
              <div style={{
                justifySelf: "start", maxWidth: "95%", padding: "8px 12px",
                background: token.colorFillQuaternary, borderRadius: token.borderRadiusLG,
              }}>
                {!reply && <Typography.Text type="secondary">正在查找资料…</Typography.Text>}
                {reply && ("answer" in reply
                  ? <Answer answer={reply.answer} />
                  : <Typography.Text role="alert" type="danger">{reply.error}</Typography.Text>)}
              </div>
            </div>
          ))}
        </div>
      </div>
      <div style={{
        flexShrink: 0, padding: "12px 16px", background: token.colorBgLayout,
        borderTop: "1px solid " + token.colorBorderSecondary,
      }}>
        {revision && (
          <div role="group" aria-label="聊天模式" style={{ display: "flex", gap: 6, marginBottom: 8 }}>
            <Button size="small" type={activeRevision ? "default" : "text"} aria-pressed={Boolean(activeRevision)}
              onClick={() => setPreferQuestion(false)}>
              修改建议
            </Button>
            <Button size="small" type={activeRevision ? "text" : "default"} aria-pressed={!activeRevision}
              onClick={() => setPreferQuestion(true)}>
              知识问答
            </Button>
          </div>
        )}
        <Composer
          key={activeRevision ? "revision" : "question"}
          revision={activeRevision}
          busy={turns.length > 0 && !turns[turns.length - 1].reply}
          canAsk={canAsk}
          onQuestion={sendQuestion}
        />
      </div>
    </div>
  );
}

export default function AssistantChat(props: AssistantChatProps) {
  const { canView } = usePermission();
  const userId = useAuthStore((state) => state.user?.user_id);
  const tenantId = useAuthStore((state) => state.user?.tenant_id);
  const authToken = useAuthStore((state) => state.token);
  const factoryId = useAuthStore((state) => state.currentFactoryId);
  const canAsk = Boolean(userId && authToken && canView("knowledge_graph"));
  const sessionKey = JSON.stringify([userId, tenantId, authToken, factoryId, canAsk]);

  return <ChatSession key={sessionKey} {...props} canAsk={canAsk} />;
}
