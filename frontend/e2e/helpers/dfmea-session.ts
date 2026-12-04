import { readFileSync } from "node:fs";
import { authedApi } from "./api-client";

/** The DFMEA preparation requests share the session created by global setup. */
export function dfmeaSession(role: "engineer" | "manager" | "admin") {
  const state = JSON.parse(readFileSync(`e2e/.storage-state/${role}.json`, "utf8"));
  const origin = state.origins.find((item: { origin: string }) => item.origin === "http://localhost:5174");
  const token = origin?.localStorage.find((item: { name: string }) => item.name === "access_token")?.value;
  if (!token) throw new Error(`Missing E2E session for ${role}`);
  return authedApi(token);
}
