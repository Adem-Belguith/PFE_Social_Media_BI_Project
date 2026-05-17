import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

export const metadata: Metadata = {
  title: "Engagement Intelligence",
  description: "Engagement scoring + best-slot recommender — Engagement Intelligence",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <head>
        {/* Inter via Google Fonts — matches the branded tailwind sans stack. */}
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="" />
        <link
          href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap"
          rel="stylesheet"
        />
      </head>
      <body className="min-h-screen bg-background font-sans">
        <header className="border-b bg-ey-black text-white">
          <div className="container flex h-16 items-center justify-between">
            <Link href="/" className="flex items-center gap-3">
              <div className="w-8 h-8 rounded-sm bg-ey-yellow flex items-center justify-center font-bold text-ey-black">
                brand
              </div>
              <div className="leading-tight">
                <div className="font-semibold text-white">Newsroom</div>
                <div className="text-xs text-ey-grey-300">Engagement intelligence</div>
              </div>
            </Link>
            <nav className="flex items-center gap-6 text-sm font-medium">
              <Link href="/" className="hover:text-ey-yellow transition-colors">
                Score
              </Link>
              <Link href="/recommend" className="hover:text-ey-yellow transition-colors">
                Best slot
              </Link>
              <Link
                href="http://localhost:5000"
                target="_blank"
                rel="noreferrer"
                className="text-ey-grey-300 hover:text-ey-yellow transition-colors"
              >
                MLflow ↗
              </Link>
              <Link
                href="http://localhost:8080"
                target="_blank"
                rel="noreferrer"
                className="text-ey-grey-300 hover:text-ey-yellow transition-colors"
              >
                Airflow ↗
              </Link>
            </nav>
          </div>
        </header>

        <main className="container py-8">{children}</main>

        <footer className="border-t mt-12 py-6 text-center text-xs text-muted-foreground">
          Newsroom social media BI — PFE 2026 · Powered by the engagement
          model promoted via MLflow{" "}
          <code className="text-ey-grey-700">@production</code> alias
        </footer>
      </body>
    </html>
  );
}
