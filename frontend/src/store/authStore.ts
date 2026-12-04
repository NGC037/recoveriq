import { create } from "zustand";

export interface UserProfile {
  id: string;
  full_name: string;
  email: string;
  role: "AGENT" | "L2_MANAGER" | "L1_MANAGER" | "EXECUTIVE" | "ADMIN";
  branch_code: string;
  tenant_id: string;
}

interface AuthState {
  token: string | null;
  user: UserProfile | null;
  setAuth: (token: string, user: UserProfile) => void;
  logout: () => void;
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
  logout: () => {
    localStorage.removeItem("recoveriq_token");
    localStorage.removeItem("recoveriq_user");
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
