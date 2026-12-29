import type { TFunction } from "i18next";
import type { ConflictInfo } from "../types/collaboration";

export function readFMEAError(error: unknown, t: TFunction) {
  const response = (error as { response?: { status?: number; data?: { detail?: unknown } } })?.response;
  const detail = response?.data?.detail;
  return {
    message: formatFMEAError(detail, t),
    conflict: response?.status === 409 ? getFMEAConflict(detail) : null,
  };
}

// 409 也可能是状态或范围变更。只有带真实版本号的冲突才允许用户确认覆盖。
export function getFMEAConflict(detail: unknown): ConflictInfo | null {
  if (typeof detail === "string") {
    if (!detail.trimStart().startsWith("{")) return null;
    try {
      detail = JSON.parse(detail);
    } catch {
      return null;
    }
  }
  const conflict = (detail as { conflict?: Partial<ConflictInfo> } | null)?.conflict;
  if (!conflict) return null;
  const { latest_lock_version, saved_by, saved_at } = conflict;
  if (typeof latest_lock_version !== "number" || !Number.isSafeInteger(latest_lock_version) || latest_lock_version < 0) {
    return null;
  }
  return {
    latest_lock_version,
    saved_by: typeof saved_by === "string" ? saved_by : null,
    saved_at: typeof saved_at === "string" ? saved_at : null,
  };
}

/**
 * 把后端已知的英文错误 detail 映射成本地化文案。
 * FMEA 后端有少数错误是英文（编号重复 / 非法状态转换 / 未找到），
 * 其余多数本身就是中文；未命中的原样返回，让中文消息直接透传。
 */
export function formatFMEAError(detail: unknown, t: TFunction): string {
  // FastAPI 的 422 可能包含校验项数组。只展示首条可用文案，不渲染原始对象。
  if (Array.isArray(detail)) {
    return detail.find(item => typeof item?.msg === "string" && item.msg.trim())?.msg ?? "";
  }
  if (typeof detail !== "string" || !detail.trim()) return "";

  // FMEA document number 'XXX' already exists.
  const dup = detail.match(/document number '([^']+)' already exists/i);
  if (dup) return t("messages.documentNoExists", { no: dup[1] });

  // Cannot transition from X to Y. Allowed: [...]
  const tr = detail.match(/^Cannot transition from (\w+) to (\w+)\. Allowed: (.+)$/);
  if (tr) return t("messages.cannotTransition", { from: tr[1], to: tr[2], allowed: tr[3] });

  if (/^FMEA not found$/i.test(detail)) return t("messages.notFound");

  return detail;
}
