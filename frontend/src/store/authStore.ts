import { create } from "zustand";
import type { User, FactoryScope, Factory } from "../types";
import { login as apiLogin, getMe, refreshToken as apiRefreshToken } from "../api/auth";

const FACTORY_STORAGE_KEY = "current_factory_id";
let sessionRevision = 0;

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
  setUser: (user: User | null) => void;
  setCurrentFactoryId: (factoryId: string | null) => void;
  tryRefreshToken: () => Promise<string | null>;
}

export const useAuthStore = create<AuthState>((set, get) => ({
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
    localStorage.setItem("refresh_token", resp.refresh_token);
    set({
      user: resp.user,
      token: resp.access_token,
      loading: false,
      ...userScope(resp.user),
    });
  },

  logout: () => {
    ++sessionRevision;
    localStorage.removeItem("access_token");
    localStorage.removeItem("refresh_token");
    localStorage.removeItem(FACTORY_STORAGE_KEY);
    set({ user: null, token: null, loading: false, factoryScope: null, factories: [], currentFactoryId: null });
  },

  fetchUser: async () => {
    if (!localStorage.getItem("access_token")) return;
    const revision = sessionRevision;
    try {
      set({ loading: true });
      const user = await getMe();
      if (revision !== sessionRevision) return;
      set({ user, loading: false, ...userScope(user, localStorage.getItem(FACTORY_STORAGE_KEY)) });
    } catch {
      if (revision === sessionRevision) get().logout();
    }
  },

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

  tryRefreshToken: async () => {
    const refresh_token = localStorage.getItem("refresh_token");
    if (!refresh_token) return null;
    const revision = sessionRevision;
    try {
      const resp = await apiRefreshToken(refresh_token);
      if (revision !== sessionRevision) return null;
      localStorage.setItem("access_token", resp.access_token);
      localStorage.setItem("refresh_token", resp.refresh_token);
      set({ token: resp.access_token });
      return resp.access_token;
    } catch {
      // Refresh failed — clear tokens and let caller handle redirect
      if (revision === sessionRevision) get().logout();
      return null;
    }
  },
}));
