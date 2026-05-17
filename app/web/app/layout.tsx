import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

export const metadata: Metadata = {
  title: "Engagement Intelligence — Engagement intelligence",
  description: "AI-powered content studio, engagement scoring, best-slot recommender, and news intelligence for Newsroom.",
};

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
        <header className="border-b bg-ey-black text-white sticky top-0 z-50 shadow-sm">
          <div className="container flex h-16 items-center justify-between">
            <Link href="/" className="flex items-center gap-3 hover:opacity-90 transition-opacity">
              <div className="w-9 h-9 rounded bg-ey-yellow flex items-center justify-center font-bold text-ey-black text-sm">
                brand
              </div>
              <div className="leading-tight">
                <div className="font-semibold text-white text-sm">Newsroom</div>
                <div className="text-[10px] uppercase tracking-widest text-ey-grey-300">
                  Engagement intelligence
                </div>
              </div>
            </Link>

            <nav className="hidden md:flex items-center gap-1 text-sm font-medium">
              <NavLink href="/" label="Score" />
              <NavLink href="/recommend" label="Best slot" />
              <NavLink href="/studio" label="Studio" highlight />
              <NavLink href="/news" label="News" />
              <NavLink href="/chat" label="Assistant" highlight />
              <div className="w-px h-5 bg-ey-grey-700 mx-2" />
              <a
                href="http://localhost:5000"
                target="_blank"
                rel="noreferrer"
                className="px-3 py-2 text-ey-grey-300 hover:text-ey-yellow transition-colors text-xs"
              >
                MLflow ↗
              </a>
              <a
                href="http://localhost:8080"
                target="_blank"
                rel="noreferrer"
                className="px-3 py-2 text-ey-grey-300 hover:text-ey-yellow transition-colors text-xs"
              >
                Airflow ↗
              </a>
            </nav>
          </div>
        </header>

        <main className="container py-8">{children}</main>

        <footer className="border-t mt-12 py-6 text-center text-xs text-muted-foreground">
          Engagement Intelligence — Engagement intelligence platform. Powered by
          machine learning + Gemini · {new Date().getFullYear()}
        </footer>
      </body>
    </html>
  );
}

function NavLink({ href, label, highlight = false }: { href: string; label: string; highlight?: boolean }) {
  return (
    <Link
      href={href}
      className={
        "px-3 py-2 rounded-md transition-colors " +
        (highlight
          ? "text-ey-yellow hover:bg-ey-grey-700/40"
          : "text-white/80 hover:text-white hover:bg-ey-grey-700/40")
      }
    >
      {label}
    </Link>
  );
}
