export interface ConnectionHealth {
  status: "healthy" | "failed" | "unverified";
  failure_reason: "timeout" | "credentials" | "unreachable" | "check_sync" | null;
}
