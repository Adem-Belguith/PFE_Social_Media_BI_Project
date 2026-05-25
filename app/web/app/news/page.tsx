"use client";
import { useEffect, useState } from "react";
import Link from "next/link";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { api, type NewsArticle } from "@/lib/api";

// News browser — lists latest articles from Tunisian RSS sources.
// Click an article to either (a) open in the Studio (auto-fill AI generator)
// or (b) view its full body inline.

export default function NewsPage() {
  const [articles, setArticles] = useState<NewsArticle[]>([]);
  const [sources, setSources] = useState<string[]>([]);
  const [activeSource, setActiveSource] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  async function load(source?: string | null) {
    setLoading(true);
    setError(null);
    try {
      const r = await api.news(source ?? undefined);
      setArticles(r.articles);
      setSources(r.sources);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { load(); }, []);

  const filtered = search
    ? articles.filter((a) =>
        a.title.toLowerCase().includes(search.toLowerCase()) ||
        a.summary.toLowerCase().includes(search.toLowerCase()),
      )
    : articles;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          News intelligence
        </h1>
        <p className="mt-1 text-muted-foreground">
          Latest Tunisian business + general-interest news. Click any article
          to open the AI content studio and generate platform-tuned drafts
          for the newsroom.
        </p>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Input
          placeholder="Search titles + summaries…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className="max-w-sm"
        />
        <div className="flex flex-wrap gap-2">
          <button
            onClick={() => { setActiveSource(null); load(); }}
            className={cn(
              "px-3 py-1.5 rounded-md text-sm border transition-colors",
              !activeSource
                ? "bg-ey-black text-white border-ey-black"
                : "bg-white text-ey-grey-700 border-input hover:border-ey-grey-700",
            )}
          >
            All ({articles.length})
          </button>
          {sources.map((s) => (
            <button
              key={s}
              onClick={() => { setActiveSource(s); load(s); }}
              className={cn(
                "px-3 py-1.5 rounded-md text-sm border transition-colors",
                activeSource === s
                  ? "bg-ey-black text-white border-ey-black"
                  : "bg-white text-ey-grey-700 border-input hover:border-ey-grey-700",
              )}
            >
              {s}
            </button>
          ))}
        </div>
        <Button variant="outline" size="sm" onClick={() => load(activeSource)} disabled={loading}>
          {loading ? "Refreshing…" : "Refresh"}
        </Button>
      </div>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm">
          {error}
        </div>
      )}

      {loading && articles.length === 0 ? (
        <div className="grid gap-3 md:grid-cols-2">
          {[...Array(6)].map((_, i) => (
            <div key={i} className="h-32 rounded-lg border bg-ey-grey-100 animate-pulse" />
          ))}
        </div>
      ) : (
        <div className="grid gap-3 md:grid-cols-2">
          {filtered.map((a) => (
            <Card
              key={a.link || a.title}
              className="hover:border-ey-yellow transition-colors cursor-pointer flex flex-col"
            >
              <CardHeader className="pb-2">
                <div className="flex items-center gap-2 text-xs">
                  <span className="px-2 py-0.5 bg-ey-grey-100 text-ey-grey-700 rounded font-medium uppercase tracking-wide">
                    {a.source}
                  </span>
                  {a.published && (
                    <span className="text-muted-foreground">{a.published}</span>
                  )}
                </div>
                <CardTitle className="text-base font-semibold leading-snug mt-2">
                  {a.title}
                </CardTitle>
              </CardHeader>
              <CardContent className="flex-1 flex flex-col">
                {a.summary && (
                  <p className="text-sm text-muted-foreground line-clamp-3 mb-3 flex-1">
                    {a.summary}
                  </p>
                )}
                <div className="flex items-center gap-2 mt-auto pt-2 border-t">
                  <Link
                    href={`/studio?url=${encodeURIComponent(a.link)}&title=${encodeURIComponent(a.title)}&source=${encodeURIComponent(a.source)}`}
                    className="flex-1"
                  >
                    <Button size="sm" className="w-full font-semibold">
                      Open in Studio →
                    </Button>
                  </Link>
                  {a.link && (
                    <a href={a.link} target="_blank" rel="noreferrer">
                      <Button size="sm" variant="outline">
                        Source ↗
                      </Button>
                    </a>
                  )}
                </div>
              </CardContent>
            </Card>
          ))}
        </div>
      )}
    </div>
  );
}
