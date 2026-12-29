import type { TaskWorkflow } from '../../types/agentTask';

// Only legacy completed tasks without a delivery need a proposal lookup by default.
export function taskOutcome(workflow?: TaskWorkflow | null) {
  const delivery = workflow?.delivery;
  if (workflow?.status === 'failed' || delivery?.kind === 'failed') {
    return { kind: 'failed', message: delivery?.message?.trim() || '分析失败。' } as const;
  }
  if (workflow?.status !== 'completed') return;
  if (!delivery || delivery.kind === 'proposal') return { kind: 'proposal' } as const;
  const message = delivery.message?.trim();
  const notice = '本轮未保存建议。';
  if (delivery.kind === 'answer' && message) return { kind: 'answer', message, notice } as const;
  return { kind: 'no_result', notice, message: message || '本次分析没有返回可用结果。' } as const;
}
