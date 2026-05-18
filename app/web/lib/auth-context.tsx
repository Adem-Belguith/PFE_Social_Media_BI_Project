"use client";
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { api, type AuthUser } from "@/lib/api";

// ──────────────────────────────────────────────────────────────────────────
// AuthProvider — single source of truth for "who's logged in?" across the
// React tree.
//
// On mount the provider calls /auth/me. A 200 → user is logged in;
// 401 → not logged in. The result is cached so subsequent navigations
// don't refetch unless the user logs in/out.
//
// Routes that need protection import useAuth() to read the user, and
// use the wrapper <ProtectedRoute /> (in components/AuthGate.tsx) to
// redirect to /login when no session exists.
// ──────────────────────────────────────────────────────────────────────────

type Status = "loading" | "anonymous" | "authenticated";

interface AuthContextValue {
  status: Status;
  user: AuthUser | null;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue>({
  status: "loading",
  user: null,
  refresh: async () => {},
  logout: async () => {},
});

export function AuthProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const [status, setStatus] = useState<Status>("loading");
  const [user, setUser] = useState<AuthUser | null>(null);

  const refresh = useCallback(async () => {
    try {
      const me = await api.me();
      setUser(me);
      setStatus("authenticated");
    } catch {
      setUser(null);
      setStatus("anonymous");
    }
  }, []);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      // Logout endpoint can return 401 if cookie was already invalid —
      // either way, treat the client as logged out.
    }
    setUser(null);
    setStatus("anonymous");
    router.push("/login");
  }, [router]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  return (
    <AuthContext.Provider value={{ status, user, refresh, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return useContext(AuthContext);
}
