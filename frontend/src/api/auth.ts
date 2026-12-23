import client from "./client";
import type { LoginRequest, TokenResponse, User, RegisterRequest, UserUpdateRequest, AssignableRoleOption, Factory } from "../types";

export async function login(data: LoginRequest): Promise<TokenResponse> {
  const resp = await client.post("/auth/login", data, { headers: { "X-OpenQMS-Browser": "login" } });
  return resp.data;
}

export async function refreshToken(sessionId: string, signal?: AbortSignal): Promise<{ access_token: string }> {
  const resp = await client.post("/auth/refresh", null, {
    headers: { "X-OpenQMS-Browser": sessionId }, signal,
  });
  return resp.data;
}

export async function getMe(): Promise<{ user: User; requestAccessToken: string | null }> {
  const resp = await client.get("/auth/me");
  const authorization = resp.config.headers.Authorization;
  const requestAccessToken = typeof authorization === "string" && authorization.startsWith("Bearer ")
    ? authorization.slice("Bearer ".length)
    : null;
  return { user: resp.data, requestAccessToken };
}

export async function listUsers(): Promise<User[]> {
  const resp = await client.get("/auth/users");
  return resp.data;
}

export async function registerUser(data: RegisterRequest): Promise<User> {
  const resp = await client.post("/auth/register", data);
  return resp.data;
}

export async function updateUser(user_id: string, payload: UserUpdateRequest): Promise<User> {
  const resp = await client.patch(`/auth/users/${user_id}`, payload);
  return resp.data;
}

export async function deleteUser(user_id: string): Promise<void> {
  await client.delete(`/auth/users/${user_id}`);
}

export async function listAssignableRoles(): Promise<AssignableRoleOption[]> {
  const resp = await client.get("/auth/roles");
  return resp.data;
}

export async function listFactories(): Promise<Factory[]> {
  const resp = await client.get("/auth/factories");
  return resp.data;
}
