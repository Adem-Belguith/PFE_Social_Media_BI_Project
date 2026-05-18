import type { Metadata } from "next";
import { AppShell } from "@/components/AppShell";
import "./globals.css";

export const metadata: Metadata = {
  title: "Engagement Intelligence — Engagement Intelligence",
  description:
    "AI-powered content studio, engagement forecasting, best-time recommender, and editorial assistant for Newsroom.",
};

// Server-rendered root: ships html/body + global CSS + fonts only.
// The interactive chrome (top nav, AuthProvider, route gating, logout
// button) lives inside AppShell which is a client component — keeps
// auth state cleanly client-side and lets us swap nav based on role
// without server-side cookie inspection.
export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <head>
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="" />
        <link
          href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap"
          rel="stylesheet"
        />
      </head>
      <body className="min-h-screen bg-background font-sans antialiased">
        <AppShell>{children}</AppShell>
      </body>
    </html>
  );
}
