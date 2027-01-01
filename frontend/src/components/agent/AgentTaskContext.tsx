import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { getTaskAvailability } from "../../api/agentTasks";
import { usePermission } from "../../hooks/usePermission";
import { useAuthStore } from "../../store/authStore";
import type { AgentTask } from "../../types/agentTask";
import { useCapaCredentialIdentity } from "../capa/useCapaViewRequests";
import { readAgentCredential, readAgentIdentity } from "./useAgentTaskActivity";
interface AgentTaskContextValue {
  available: boolean;
  canStart: boolean;
  identity: string;
  credential: string;
  scope: string;
  selectedTask: AgentTask | null;
  reportId: string | null;
  currentReportId: string | null;
  setCurrentReportId: (id: string | null) => void;
  creationReportId: string | null;
  open: boolean;
  requestEpoch: number;
  setOpen: (open: boolean) => void;
  beginCreate: () => void;
  beginSelection: () => () => boolean;
  initialView: "conversation" | "calls";
  selectTask: (task: AgentTask, initialView?: "conversation" | "calls") => void;
  clearTask: () => void;
  refresh: () => void;
}
const Context = createContext<AgentTaskContextValue | null>(null);
function subscribeIdentity(callback: () => void) {
  const unsubscribe = useAuthStore.subscribe(callback);
  window.addEventListener("storage", callback);
  const timer = setInterval(callback, 250);
  return () => {
    unsubscribe();
    window.removeEventListener("storage", callback);
    clearInterval(timer);
  };
}
const readSession = () => JSON.stringify([readAgentIdentity(), readAgentCredential()]);
export function AgentTaskProvider({ children }: {
  children: ReactNode;
}) {
  const snapshot = useSyncExternalStore(subscribeIdentity, readSession, readSession);
  const [identity, credential] = JSON.parse(snapshot) as [
    string,
    string
  ];
  // A new identity owns a new provider immediately. Credential refresh retains
  // selection while aborting/refetching protected bodies through the hook.
  return <IdentitySession key={identity} identity={identity} credential={credential}>{children}</IdentitySession>;
}
function IdentitySession({ children, identity, credential }: {
  children: ReactNode;
  identity: string;
  credential: string;
}) {
  // Older servers omit the hint. Only the authenticated availability check can enable tasks.
  const disabled = useAuthStore(({ user }) => user?.agent_task_runtime_enabled === false ||
    user?.is_active === false || user?.permissions?.capa === 0);
  const [confirmed, setAvailable] = useState(false);
  const available = !disabled && confirmed;
  const selection = useRef(0);
  const [initialView, setInitialView] = useState<"conversation" | "calls">("conversation");
  const [selectedTask, setTask] = useState<AgentTask | null>(null);
  const { identity: scope, current } = useCapaCredentialIdentity();
  const [report, setReport] = useState<{ id: string; scope: string } | null>(null);
  const [creating, setCreating] = useState(false);
  const setCurrentReportId = useCallback((id: string | null) => {
    setReport(id ? { id, scope } : null);
    setCreating(false);
  }, [scope]);
  const [open, setOpen] = useState(false);
  const [requestEpoch, setEpoch] = useState(0);
  const { canCreate } = usePermission();
  const canStart = canCreate("agent_task");
  const reportId = available && report?.scope === scope ? report.id : null;
  const currentReportId = canStart ? reportId : null;
  useEffect(() => {
    const reset = () => {
      setAvailable(false);
      setTask(null);
      setCreating(false);
      setOpen(false);
    };
    if (!identity || disabled) return reset();
    const controller = new AbortController();
    void getTaskAvailability(controller.signal).then(() => {
      if (!controller.signal.aborted && identity === readAgentIdentity()) setAvailable(true);
    }).catch(() => {
      if (!controller.signal.aborted) reset();
    });
    return () => controller.abort();
  }, [identity, disabled]);
  const value: AgentTaskContextValue = {
    available,
    canStart,
    identity,
    credential,
    selectedTask: available ? selectedTask : null,
    initialView,
    scope,
    reportId,
    currentReportId,
    setCurrentReportId,
    creationReportId: creating ? currentReportId : null,
    open,
    requestEpoch,
    setOpen,
    // Multiple rows may be waiting for authorization. Only the last click may open a task.
    beginSelection: () => {
      const ticket = ++selection.current;
      return () => selection.current === ticket;
    },
    beginCreate: () => {
      if (currentReportId && current() && identity === readAgentIdentity()) setCreating(true);
    },
    selectTask: (task, view = "conversation") => {
      if (available && current() && identity === readAgentIdentity()) {
        setInitialView(view);
        setTask({ ...task });
        setCreating(false);
        setOpen(true);
        setEpoch(n => n + 1);
      }
    },
    clearTask: () => {
      setTask(null);
      setCreating(false);
      setEpoch(n => n + 1);
    },
    refresh: () => setEpoch(n => n + 1),
  };
  return <Context.Provider value={value}>{children}</Context.Provider>;
}
export function useAgentTaskContext(reportId?: string) {
  const context = useContext(Context);
  const register = context?.available ? context.setCurrentReportId : undefined;
  // Only a loaded report owns report-bound views. Navigation preserves the selected task.
  useLayoutEffect(() => {
    if (!register || !reportId) return;
    register(reportId);
    return () => register(null);
  }, [register, reportId]);
  return context;
}
