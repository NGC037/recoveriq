import { create } from "zustand";
import { offlineDb } from "@/lib/offlineDb";

interface UserProfile {
  id: string;
  email: string;
  full_name: string;
  role: string;
  branch_code: string;
  tenant_id: string;
}

interface AuthState {
  token: string | null;
  user: UserProfile | null;
  setAuth: (token: string, user: UserProfile) => void;
  logout: () => Promise<void>;
  hydrate: () => void;
}

export const useAuthStore = create<AuthState>((set) => ({
  token: null,
  user: null,
  setAuth: (token, user) => {
    localStorage.setItem("recoveriq_token", token);
    localStorage.setItem("recoveriq_user", JSON.stringify(user));
    set({ token, user });
  },
  logout: async () => {
    localStorage.removeItem("recoveriq_token");
    localStorage.removeItem("recoveriq_user");
    try {
      await offlineDb.assignedCases.clear();
      await offlineDb.eventQueue.clear();
    } catch {
      // Ignore IndexedDB cleanup errors in SSR/private contexts
    }
    set({ token: null, user: null });
  },
  hydrate: () => {
    if (typeof window === "undefined") return;
    const token = localStorage.getItem("recoveriq_token");
    const rawUser = localStorage.getItem("recoveriq_user");
    if (token && rawUser) {
      set({ token, user: JSON.parse(rawUser) });
    }
  },
}));
