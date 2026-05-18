"use client";
import Image from "next/image";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { type ReactNode } from "react";
import { AuthProvider, useAuth } from "@/lib/auth-context";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

// ──────────────────────────────────────────────────────────────────────────
// AppShell — the client-side chrome wrapping every page.
//
// - Hosts the AuthProvider context.
// - Renders the top nav: brand mark, product links, and the user pill
//   (email + logout) when signed in. Admin role gets an extra "Admin"
//   nav link.
// - Decides whether each page is gated:
//     /login, /signup → rendered as-is (anonymous OK)
//     everything else → wrapped in a client-side auth gate that pushes
//     unauthenticated users to /login.
// - Hides the top nav on auth pages (login/signup) so they feel like
//   their own surface, not part of the app's nav.
// ──────────────────────────────────────────────────────────────────────────

const PUBLIC_PATHS = new Set(["/login", "/signup"]);

export function AppShell({ children }: { children: ReactNode }) {
  return (
    <AuthProvider>
      <ShellInner>{children}</ShellInner>
    </AuthProvider>
  );
}

function ShellInner({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const isPublic = PUBLIC_PATHS.has(pathname || "");

  return (
    <>
      {!isPublic && <TopNav />}
      <main className={isPublic ? "py-8" : "container py-8"}>
        {isPublic ? children : <Gate>{children}</Gate>}
      </main>
      <footer className="border-t mt-12 py-6 text-center text-xs text-muted-foreground">
        Newsroom &times; Engagement Intelligence &middot;{new Date().getFullYear()}
      </footer>
    </>
  );
}

function Gate({ children }: { children: ReactNode }) {
  const { status, user } = useAuth();

  if (status === "loading") {
    return (
      <div className="py-24 text-center text-sm text-muted-foreground">
        Loading&hellip;
      </div>
    );
  }
  if (status === "anonymous") {
    // Use a <meta refresh> rather than router.replace to avoid hooks-in-conditions.
    if (typeof window !== "undefined") window.location.replace("/login");
    return (
      <div className="py-24 text-center text-sm text-muted-foreground">
        Redirecting to sign in&hellip;
      </div>
    );
  }
  if (user?.status === "pending") {
    return (
      <div className="max-w-lg mx-auto py-16 text-center space-y-3">
        <h2 className="text-xl font-semibold text-ey-black">
          Awaiting approval
        </h2>
        <p className="text-sm text-muted-foreground">
          Your account request has been received. An administrator will
          review it shortly &mdash; you&rsquo;ll be able to sign in once
          it&rsquo;s approved.
        </p>
      </div>
    );
  }
  if (user?.status === "rejected") {
    return (
      <div className="max-w-lg mx-auto py-16 text-center space-y-3">
        <h2 className="text-xl font-semibold text-ey-black">
          Account not approved
        </h2>
        <p className="text-sm text-muted-foreground">
          Your access request was not approved. Please contact your
          Newsroom administrator if you believe this is an error.
        </p>
      </div>
    );
  }
  return <>{children}</>;
}

function TopNav() {
  const { user, status, logout } = useAuth();

  return (
    <header className="border-b bg-ey-black text-white sticky top-0 z-50 shadow-sm">
      <div className="container flex h-20 items-center justify-between">
        <Link
          href="/"
          aria-label="Newsroom home"
          className="flex items-center hover:opacity-90 transition-opacity"
        >
          <div className="w-14 h-14 rounded-md bg-ey-yellow flex items-center justify-center p-1.5 shadow-md">
            <Image
              src="/logo.png"
              alt="Engagement Intelligence"
              width={48}
              height={48}
              className="object-contain"
              priority
              unoptimized
            />
          </div>
        </Link>

        <nav className="hidden md:flex items-center gap-1 text-sm font-medium">
          <NavLink href="/" label="Score" />
          <NavLink href="/recommend" label="Best time" />
          <NavLink href="/studio" label="Studio" highlight />
          <NavLink href="/news" label="News" />
          <NavLink href="/chat" label="Assistant" highlight />
          <div className="w-px h-5 bg-ey-grey-700 mx-2" />
          <NavLink href="/about" label="About" />
          {user?.role === "admin" && <NavLink href="/admin" label="Admin" />}
        </nav>

        <div className="flex items-center gap-3">
          {status === "authenticated" && user && (
            <>
              <div className="hidden md:flex flex-col items-end leading-tight text-right">
                <span className="text-xs text-white">{user.email}</span>
                <span className="text-[10px] uppercase tracking-wider text-ey-grey-300">
                  {user.role === "admin" ? "Administrator" : "Member"}
                </span>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => logout()}
                className="bg-transparent border-ey-grey-700 text-white hover:bg-ey-grey-700/40 hover:text-white"
              >
                Sign out
              </Button>
            </>
          )}
        </div>
      </div>
    </header>
  );
}

function NavLink({
  href,
  label,
  highlight = false,
}: {
  href: string;
  label: string;
  highlight?: boolean;
}) {
  return (
    <Link
      href={href}
      className={cn(
        "px-3 py-2 rounded-md transition-colors",
        highlight
          ? "text-ey-yellow hover:bg-ey-grey-700/40"
          : "text-white/80 hover:text-white hover:bg-ey-grey-700/40"
      )}
    >
      {label}
    </Link>
  );
}
