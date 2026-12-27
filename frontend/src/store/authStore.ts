import { create } from "zustand";
import { isAuthGenerationChangedError } from "../utils/authGeneration";
import { classifyToken, getSessionId, getTokenSubject } from "../utils/jwt";
import type { User, FactoryScope, Factory } from "../types";
import { login as apiLogin, getMe, refreshToken as apiRefreshToken } from "../api/auth";

// Discard any previous JS-readable credential on upgrade, before bootstrapping.
localStorage.removeItem("refresh_token");

const FACTORY_STORAGE_KEY = "current_factory_id";

function userScope(user: User, savedFactory: string | null = null) {
  const factories = user.factories ?? [];
  const factoryScope = user.factory_scope ?? null;
  const defaultFactory = factoryScope?.default_factory_id ?? null;
  const currentFactoryId = [savedFactory, defaultFactory].find((id) => id && factories.some((factory) => factory.id === id))
    ?? (factories.length === 1 ? factories[0].id : null);
  if (currentFactoryId) localStorage.setItem(FACTORY_STORAGE_KEY, currentFactoryId);
  else localStorage.removeItem(FACTORY_STORAGE_KEY);
  return { factoryScope, factories, currentFactoryId };
}

interface AuthState {
  user: User | null;
  token: string | null;
  loading: boolean;
  factoryScope: FactoryScope | null;
  factories: Factory[];
  currentFactoryId: string | null;
  login: (username: string, password: string) => Promise<void>;
  logout: () => void;
  fetchUser: () => Promise<void>;
  syncStoredAccessToken: () => string | null;
  setUser: (user: User | null) => void;
  setCurrentFactoryId: (factoryId: string | null) => void;
  tryRefreshToken: (isCurrent?: () => boolean, signal?: AbortSignal) => Promise<string | null>;
}

export const useAuthStore = create<AuthState>((set, get) => {
  let activeFetchOperation: symbol | null = null;
  let sessionRevision = 0;

  const syncStoredAccessToken = () => {
    const accessToken = localStorage.getItem("access_token");
    if (accessToken === get().token) return accessToken;

    activeFetchOperation = null;

    if (accessToken && classifyToken(accessToken) !== "valid") {
      if (localStorage.getItem("access_token") === accessToken) localStorage.removeItem("access_token");
      set({ user: null, token: null, loading: false, factoryScope: null, factories: [], currentFactoryId: null });
      return null;
    }

    set({ user: null, token: accessToken, loading: false, factoryScope: null, factories: [], currentFactoryId: null });
    return accessToken;
  };

  const applyUser = (user: User) => {
    set({ user, loading: false, ...userScope(user, localStorage.getItem(FACTORY_STORAGE_KEY)) });
  };

  return ({
  user: null,
  token: localStorage.getItem("access_token"),
  loading: false,
  factoryScope: null,
  factories: [],
  currentFactoryId: null,

  login: async (username, password) => {
    const revision = ++sessionRevision;
    const resp = await apiLogin({ username, password });
    if (revision !== sessionRevision) return;
    localStorage.setItem("access_token", resp.access_token);
    localStorage.removeItem("refresh_token");
    activeFetchOperation = null;
    set({
      user: resp.user,
      token: resp.access_token,
      loading: false,
      ...userScope(resp.user),
    });
  },

  logout: () => {
    ++sessionRevision;
    const sessionId = getSessionId(get().token);
    activeFetchOperation = null;
    localStorage.removeItem("access_token");
    localStorage.removeItem("refresh_token");
    localStorage.removeItem(FACTORY_STORAGE_KEY);
    set({ user: null, token: null, loading: false, factoryScope: null, factories: [], currentFactoryId: null });
    if (sessionId) {
      // Select only this session. A delayed logout cannot revoke a newer login.
      const headers: Record<string, string> = { "X-OpenQMS-Browser": sessionId };
      const tenantSlug = localStorage.getItem("tenant_slug");
      if (import.meta.env.DEV && tenantSlug) headers["X-Tenant-ID"] = tenantSlug;
      void fetch("/api/auth/logout", {
        method: "POST", headers, credentials: "same-origin", keepalive: true,
      }).catch(() => {});
    }
  },

  fetchUser: async () => {
    const previousToken = get().token;
    const accessToken = syncStoredAccessToken();
    if (accessToken !== previousToken || !accessToken) return;

    const fetchOperation = Symbol();
    activeFetchOperation = fetchOperation;
    const releaseLoading = () => {
      if (activeFetchOperation !== fetchOperation) return;
      activeFetchOperation = null;
      set({ loading: false });
    };
    const applyFetchedUser = (user: User) => {
      if (activeFetchOperation !== fetchOperation) return;
      activeFetchOperation = null;
      applyUser(user);
    };

    try {
      set({ loading: true });
      const { user, requestAccessToken } = await getMe();
      const storedToken = localStorage.getItem("access_token");
      if (storedToken !== accessToken) {
        const currentState = get();
        const capturedSubject = getTokenSubject(accessToken);
        if (
          requestAccessToken === storedToken
          && storedToken
          && classifyToken(storedToken) === "valid"
          && capturedSubject
          && getTokenSubject(storedToken) === capturedSubject
        ) {
          if (currentState.token !== storedToken) syncStoredAccessToken();
          const latestState = get();
          if (
            localStorage.getItem("access_token") === storedToken
            && latestState.token === storedToken
          ) {
            applyFetchedUser(user);
            return;
          }
        }

        syncStoredAccessToken();
        releaseLoading();
        return;
      }

      applyFetchedUser(user);
    } catch (error) {
      if (isAuthGenerationChangedError(error)) {
        syncStoredAccessToken();
        releaseLoading();
        return;
      }
      if (localStorage.getItem("access_token") !== accessToken) {
        syncStoredAccessToken();
        releaseLoading();
        return;
      }
      if (activeFetchOperation !== fetchOperation) return;
      get().logout();
    }
  },

  syncStoredAccessToken,

  setUser: (user) => {
    const current = get();
    if (user && current.user?.user_id === user.user_id) {
      set({ user, ...userScope(user, current.currentFactoryId) });
    }
  },

  setCurrentFactoryId: (factoryId) => {
    if (factoryId) localStorage.setItem(FACTORY_STORAGE_KEY, factoryId);
    else localStorage.removeItem(FACTORY_STORAGE_KEY);
    set({ currentFactoryId: factoryId });
  },

  tryRefreshToken: async (isCurrent, signal) => {
    if (isCurrent && !isCurrent()) return null;
    const previousToken = get().token;
    const adoptedToken = syncStoredAccessToken();
    if (adoptedToken !== previousToken) return adoptedToken;

    if (!adoptedToken) return null;
    const sessionId = getSessionId(adoptedToken);
    const revision = sessionRevision;
    const tenant = localStorage.getItem("tenant_slug");
    const ownsView = () => !isCurrent || isCurrent();
    const unchanged = () => revision === sessionRevision
      && localStorage.getItem("access_token") === adoptedToken
      && localStorage.getItem("tenant_slug") === tenant;

    const rotate = async () => {
      if (!ownsView()) return null;
      if (!unchanged()) return syncStoredAccessToken();
      try {
        const resp = await apiRefreshToken(sessionId ?? "missing", signal);
        if (!ownsView()) return null;
        if (!unchanged()) return syncStoredAccessToken();
        if (classifyToken(resp.access_token) !== "valid"
            || getSessionId(resp.access_token) !== sessionId
            || getTokenSubject(resp.access_token) !== getTokenSubject(adoptedToken)) {
          get().logout();
          return null;
        }

        localStorage.setItem("access_token", resp.access_token);
        localStorage.removeItem("refresh_token");
        set({ token: resp.access_token });
        return resp.access_token;
      } catch (error) {
        if (!ownsView()) return null;
        if (!unchanged() || isAuthGenerationChangedError(error)) return syncStoredAccessToken();
        get().logout();
        return null;
      }
    };
    // A second tab must adopt the winner, never replay a rotated cookie.
    return navigator.locks ? navigator.locks.request("openqms-refresh", rotate) : rotate();
  },
  });
});

const storageListener = (event: StorageEvent) => {
  if (event.key === "access_token" || event.key === null) useAuthStore.getState().syncStoredAccessToken();
};

if (typeof window !== "undefined") {
  window.addEventListener("storage", storageListener);
  if (import.meta.hot) import.meta.hot.dispose(() => window.removeEventListener("storage", storageListener));
}
