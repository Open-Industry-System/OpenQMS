import { create } from "zustand";
import type { ProductLine } from "../types";
import { listProductLines } from "../api/productLine";
import { useAuthStore } from "./authStore";

const STORAGE_KEY = "openqms_product_line";
let latestLoad = 0;

interface ProductLineState {
  productLines: ProductLine[];
  selected: string | null;
  setSelected: (code: string | null) => void;
  load: () => Promise<void>;
}

export const useProductLineStore = create<ProductLineState>((set) => ({
  productLines: [],
  selected: localStorage.getItem(STORAGE_KEY),
  setSelected: (code) => {
    if (code) {
      localStorage.setItem(STORAGE_KEY, code);
    } else {
      localStorage.removeItem(STORAGE_KEY);
    }
    set({ selected: code });
  },
  load: async () => {
    const request = ++latestLoad;
    const { user, currentFactoryId } = useAuthStore.getState();
    if (!user) return;
    const allowed = new Set(user.product_lines.filter((line) => (
      !currentFactoryId || !line.factory_id || line.factory_id === currentFactoryId
    )).map((line) => line.product_line_code));
    const current = useProductLineStore.getState().selected;
    if (current && !allowed.has(current)) useProductLineStore.getState().setSelected(null);
    set((state) => ({ productLines: state.productLines.filter((line) => allowed.has(line.code)) }));
    if (!allowed.size) return;
    try {
      const rows = await listProductLines(true, currentFactoryId ?? undefined);
      if (request !== latestLoad) return;
      const items = rows.filter((row) => allowed.has(row.code));
      const latestSelected = useProductLineStore.getState().selected;
      if (latestSelected && !items.some((line) => line.code === latestSelected)) {
        useProductLineStore.getState().setSelected(null);
      }
      set({ productLines: items });
    } catch {
      // silently fail — selector will show empty
    }
  },
}));
