"use client";
import { useMemo, useState } from "react";
import { Card } from "@/components/ui/card";
import { useAuth } from "@/lib/auth-context";
import { cn } from "@/lib/utils";

// /dashboard — embeds the Power BI report. Everyone sees the same shell;
// only admins see the "ML Insights" tab. Power BI's own bottom tab strip
// is hidden (navContentPaneEnabled=false) so users can't navigate around
// the role gating from inside the iframe.

const REPORT_ID = "f0acfc6b-a182-4ed7-9d95-23481a6ccf6c";
const REPORT_EMBED_BASE =
  `https://app.powerbi.com/reportEmbed?reportId=${REPORT_ID}` +
  "&autoAuth=true" +
  "&ctid=604f1a96-cbe8-43f8-abbf-f8eaf5d85730";

type PageConfig = {
  id: string;
  label: string;
  pageName: string;
  adminOnly: boolean;
};

// Power BI page IDs (path segment after /<reportId>/ in app.powerbi.com URLs).
const PAGES: PageConfig[] = [
  { id: "overview", label: "Overview", pageName: "5b08cc881dcb3458e37e", adminOnly: false },
  { id: "platform", label: "Platforms", pageName: "06d929a4fa1aef4b9e9b", adminOnly: false },
  { id: "programs", label: "Programs & Content", pageName: "89a278c922c430ce4347", adminOnly: false },
  { id: "audience", label: "Audience & Hashtags", pageName: "09b1edae337a120f8fb9", adminOnly: false },
  { id: "timing", label: "Timing", pageName: "b972beb41061c6c0ce1b", adminOnly: false },
  { id: "ml", label: "ML Insights", pageName: "dca723903608ecc9ad2d", adminOnly: true },
];

export default function DashboardPage() {
  const { user } = useAuth();
  const isAdmin = user?.role === "admin";

  const visible = useMemo(
    () => PAGES.filter((p) => !p.adminOnly || isAdmin),
    [isAdmin],
  );
  const [activeId, setActiveId] = useState<string>(visible[0]?.id ?? "overview");
  const active = visible.find((p) => p.id === activeId) ?? visible[0];

  const src =
    `${REPORT_EMBED_BASE}` +
    `&pageName=${encodeURIComponent(active.pageName)}` +
    `&navContentPaneEnabled=false` +
    `&filterPaneEnabled=true`;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Dashboard
        </h1>
        <p className="mt-1 text-muted-foreground">
          Editorial analytics across posts, programs, audience, and posting cadence.
        </p>
      </div>

      <nav
        role="tablist"
        aria-label="Dashboard sections"
        className="flex flex-wrap gap-1 border-b"
      >
        {visible.map((p) => {
          const selected = p.id === active.id;
          return (
            <button
              key={p.id}
              role="tab"
              type="button"
              aria-selected={selected}
              onClick={() => setActiveId(p.id)}
              className={cn(
                "px-4 py-2 text-sm font-medium border-b-2 -mb-px transition-colors",
                selected
                  ? "border-ey-yellow text-ey-black"
                  : "border-transparent text-muted-foreground hover:text-ey-black",
              )}
            >
              {p.label}
              {p.adminOnly && (
                <span className="ml-2 rounded bg-ey-yellow/20 px-1.5 py-0.5 text-[10px] uppercase tracking-wider text-ey-black/70">
                  Admin
                </span>
              )}
            </button>
          );
        })}
      </nav>

      <Card className="overflow-hidden">
        <div
          className="relative w-full"
          style={{ aspectRatio: "1140 / 541.25" }}
        >
          <iframe
            key={active.id}
            title={`Dashboard — ${active.label}`}
            src={src}
            className="absolute inset-0 h-full w-full border-0"
            allowFullScreen
          />
        </div>
      </Card>
    </div>
  );
}
