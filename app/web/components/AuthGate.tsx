"use client";
import { useEffect, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth-context";

// ──────────────────────────────────────────────────────────────────────────
// Wrap a page in <ProtectedRoute> to redirect anonymous users to /login.
// Renders a small "Checking your session…" placeholder while AuthProvider
// resolves its initial /auth/me probe.
//
// <AdminRoute> additionally requires user.role === "admin" — non-admins
// land on / (home) instead.
// ──────────────────────────────────────────────────────────────────────────

function Placeholder({ msg }: { msg: string }) {
  return (
    <div className="py-24 text-center text-sm text-muted-foreground">{msg}</div>
  );
}

export function ProtectedRoute({ children }: { children: ReactNode }) {
  const { status, user } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (status === "anonymous") router.replace("/login");
  }, [status, router]);

  if (status === "loading") return <Placeholder msg="Checking your session…" />;
  if (status === "anonymous") return <Placeholder msg="Redirecting to sign in…" />;
  // Pending users are caught by the API (403 on every endpoint); guide
  // them rather than letting every page surface its own 403.
  if (user?.status === "pending")
    return (
      <Placeholder msg="Your account is awaiting administrator approval. You'll receive access once an admin reviews your request." />
    );
  if (user?.status === "rejected")
    return (
      <Placeholder msg="Your account request was not approved. Please contact your administrator." />
    );
  return <>{children}</>;
}

export function AdminRoute({ children }: { children: ReactNode }) {
  const { status, user } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (status === "anonymous") router.replace("/login");
    else if (status === "authenticated" && user?.role !== "admin") router.replace("/");
  }, [status, user, router]);

  if (status === "loading") return <Placeholder msg="Checking your session…" />;
  if (status === "anonymous" || user?.role !== "admin")
    return <Placeholder msg="Redirecting…" />;
  return <>{children}</>;
}
