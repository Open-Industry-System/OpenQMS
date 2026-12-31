import { createContext, useContext, useLayoutEffect, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Button, Drawer, Space } from 'antd';
import { CommentOutlined } from '@ant-design/icons';
import { useCapaCredentialIdentity } from '../capa/useCapaViewRequests';
import { useAgentTaskContext } from './AgentTaskContext';
import AssistantChat from './AssistantChat';
import './PageAssistant.css';

interface PageChat {
  pageKey: string;
  open: boolean;
  setOpen: (open: boolean) => void;
  host: HTMLDivElement | null;
  setContextual: (available: boolean) => void;
}
const PageContext = createContext<PageChat | null>(null);

// The layout owns the window. A page can supply a conversation without
// copying report data, credentials or action callbacks into a global store.
export function PageAssistantProvider({ children, pageKey, menu, launcherHost }: {
  children: ReactNode;
  pageKey: string;
  menu?: { key: string; label: string };
  launcherHost?: HTMLElement | null;
}) {
  const [open, setOpen] = useState(false);
  const [contextual, setContextual] = useState(false);
  const [host, setHost] = useState<HTMLDivElement | null>(null);
  const { identity } = useCapaCredentialIdentity();
  const tasks = useAgentTaskContext();
  useLayoutEffect(() => {
    if (tasks?.open) setOpen(false);
  }, [tasks?.open]);
  const pageContext = { pageKey, page: menu?.key, contextLabel: menu && '当前页面 · ' + menu.label };
  const launcher = <Button shape="round" type="primary"
    icon={<CommentOutlined aria-hidden="true" />} onClick={() => { tasks?.setOpen(false); setOpen(true); }}>AI 助手</Button>;
  return <PageContext.Provider value={{ pageKey, open, setOpen, host, setContextual }}>
    <div className={open ? 'page-assistant-visible' : undefined}>{children}</div>
    {!open && (launcherHost ? createPortal(launcher, launcherHost) : launcher)}
    <Drawer title={<Space><CommentOutlined aria-hidden="true" />AI 助手</Space>} open={open} mask={false}
      width="min(456px, 100vw)" styles={{ body: { padding: 0, overflow: 'hidden' } }}
      onClose={() => setOpen(false)}>
      <div ref={setHost} style={{ height: '100%' }}>
        {open && !contextual && <AssistantChat key={identity} {...pageContext} onShowTasks={() => setOpen(false)} />}
      </div>
    </Drawer>
  </PageContext.Provider>;
}

export function usePageAssistant() {
  const chat = useContext(PageContext);
  const register = chat?.setContextual;
  useLayoutEffect(() => {
    register?.(true);
    return () => register?.(false);
  }, [register]);
  return {
    pageKey: chat?.pageKey,
    open: !!chat?.open,
    show: () => chat?.setOpen(true),
    close: () => chat?.setOpen(false),
    render: (content: ReactNode) => chat?.host ? createPortal(content, chat.host) : null,
  };
}
