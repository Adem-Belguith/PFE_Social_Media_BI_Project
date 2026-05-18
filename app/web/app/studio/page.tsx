"use client";
import { Suspense, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import Link from "next/link";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/select";
import { Markdown } from "@/components/Markdown";
import {
  api,
  type GeneratedDraft,
  type GeneratePostResponse,
} from "@/lib/api";
import { cn } from "@/lib/utils";

// ──────────────────────────────────────────────────────────────────────────
// Studio — the end-to-end content workflow:
//   1. Drop in (or import from /news) an article
//   2. AI generates 3 platform-tuned drafts grounded in Express FM context
//   3. Each draft shows the suggested best-slot from the model's history
//   4. One-click "Score this draft" sends it to /score for a real predicted
//      ER + conformal band on the editor's chosen slot
// ──────────────────────────────────────────────────────────────────────────

export default function StudioPage() {
  return (
    <Suspense fallback={<div className="text-muted-foreground">Loading studio…</div>}>
      <StudioInner />
    </Suspense>
  );
}

// YouTube is video-only for Express FM — removed from the studio
// platform picker since AI-generated text drafts don't fit the format.
// Re-add if Express FM starts treating YT community posts as a channel.
const ALL_PLATFORMS = ["Facebook", "Instagram", "LinkedIn"];
const ALL_LANGUAGES = ["French", "English", "Arabic"];

function StudioInner() {
  const params = useSearchParams();

  // Form state — article inputs
  const [title, setTitle] = useState("");
  const [source, setSource] = useState("");
  const [body, setBody] = useState("");
  const [importingBody, setImportingBody] = useState(false);

  // Form state — generation options
  const [platforms, setPlatforms] = useState<string[]>(["Facebook", "Instagram", "LinkedIn"]);
  const [languages, setLanguages] = useState<string[]>(["French"]);
  const [tone, setTone] = useState("informative");

  // Result state
  const [generating, setGenerating] = useState(false);
  const [result, setResult] = useState<GeneratePostResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Auto-import from /news if the URL has ?url=…&title=…&source=…
  const [bodyImportStatus, setBodyImportStatus] = useState<"idle" | "loading" | "ok" | "empty" | "error">("idle");
  useEffect(() => {
    const t = params.get("title");
    const s = params.get("source");
    const u = params.get("url");
    if (t) setTitle(t);
    if (s) setSource(s);
    if (u) {
      setImportingBody(true);
      setBodyImportStatus("loading");
      api.fetchArticleBody(u)
        .then((r) => {
          setBody(r.body);
          setBodyImportStatus(r.body && r.body.length > 100 ? "ok" : "empty");
        })
        .catch(() => setBodyImportStatus("error"))
        .finally(() => setImportingBody(false));
    }
  }, [params]);

  function togglePlatform(p: string) {
    setPlatforms((cur) => cur.includes(p) ? cur.filter((x) => x !== p) : [...cur, p]);
  }
  function toggleLanguage(l: string) {
    setLanguages((cur) => cur.includes(l) ? cur.filter((x) => x !== l) : [...cur, l]);
  }

  async function onGenerate() {
    if (!title.trim()) {
      setError("A post needs at least a title to work with.");
      return;
    }
    if (platforms.length === 0) {
      setError("Pick at least one platform.");
      return;
    }
    setGenerating(true);
    setError(null);
    try {
      const r = await api.generatePost({
        article_title: title,
        article_source: source || "(unspecified)",
        article_text: body,
        platforms,
        languages,
        tone,
      });
      setResult(r);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setGenerating(false);
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Content studio
        </h1>
        <p className="mt-1 text-muted-foreground">
          Generate platform-ready drafts from any news article &mdash;
          tailored to Express FM&rsquo;s voice, programs, and what&rsquo;s
          performed best historically. One click on a draft sends it to
          the predictor for a forecast and best posting time.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Source article</CardTitle>
          <CardDescription>
            Paste an article or open one from the{" "}
            <Link href="/news" className="text-ey-black underline underline-offset-2 hover:text-ey-yellow">
              News feed
            </Link>
            .
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 md:grid-cols-[1fr_220px] gap-4">
            <div className="space-y-1.5">
              <Label htmlFor="title">Article title</Label>
              <Input
                id="title"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="E.g. Tunisie: nouvelle loi sur l'investissement"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="source">Source</Label>
              <Input
                id="source"
                value={source}
                onChange={(e) => setSource(e.target.value)}
                placeholder="Business News"
              />
            </div>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="body">
              Article body{" "}
              <span className="text-xs font-normal text-muted-foreground">
                — optional but improves the output
              </span>
            </Label>
            <Textarea
              id="body"
              rows={5}
              value={body}
              onChange={(e) => setBody(e.target.value)}
              placeholder="Paste the article body for richer drafts. Without this, the AI works from the title alone."
            />
            {bodyImportStatus === "loading" && (
              <p className="text-xs text-muted-foreground">⏳ Importing article body…</p>
            )}
            {bodyImportStatus === "ok" && (
              <p className="text-xs text-green-700">✓ Body imported — {body.length.toLocaleString()} characters</p>
            )}
            {bodyImportStatus === "empty" && (
              <p className="text-xs text-amber-700">
                ⚠ This source is JavaScript-rendered — the body couldn't be
                scraped. The AI will work from the title only. You can paste
                the body manually for richer drafts.
              </p>
            )}
            {bodyImportStatus === "error" && (
              <p className="text-xs text-red-700">
                ✗ Couldn't fetch the article URL. You can paste the body
                manually below.
              </p>
            )}
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div className="space-y-1.5">
              <Label>Platforms</Label>
              <div className="flex flex-wrap gap-1.5">
                {ALL_PLATFORMS.map((p) => (
                  <button
                    key={p}
                    type="button"
                    onClick={() => togglePlatform(p)}
                    className={cn(
                      "px-3 py-1.5 text-xs rounded-md border transition-colors",
                      platforms.includes(p)
                        ? "bg-ey-yellow text-ey-black border-ey-yellow font-semibold"
                        : "bg-white text-ey-grey-700 border-input hover:border-ey-grey-700",
                    )}
                  >
                    {p}
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-1.5">
              <Label>Languages</Label>
              <div className="flex flex-wrap gap-1.5">
                {ALL_LANGUAGES.map((l) => (
                  <button
                    key={l}
                    type="button"
                    onClick={() => toggleLanguage(l)}
                    className={cn(
                      "px-3 py-1.5 text-xs rounded-md border transition-colors",
                      languages.includes(l)
                        ? "bg-ey-yellow text-ey-black border-ey-yellow font-semibold"
                        : "bg-white text-ey-grey-700 border-input hover:border-ey-grey-700",
                    )}
                  >
                    {l}
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="tone">Tone</Label>
              <NativeSelect id="tone" value={tone} onChange={(e) => setTone(e.target.value)}>
                <option value="informative">Informative</option>
                <option value="analytical">Analytical</option>
                <option value="energetic">Energetic</option>
                <option value="critical">Critical</option>
                <option value="celebratory">Celebratory</option>
              </NativeSelect>
            </div>
          </div>

          <div className="pt-2">
            <Button onClick={onGenerate} disabled={generating || importingBody} size="lg">
              {generating ? "Generating drafts (~30 sec)…" : "Generate drafts"}
            </Button>
          </div>
        </CardContent>
      </Card>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm">
          {error}
        </div>
      )}

      {result && <StudioResults result={result} />}
    </div>
  );
}

// ── Results ─────────────────────────────────────────────────────────────────
function StudioResults({ result }: { result: GeneratePostResponse }) {
  return (
    <div className="space-y-4">
      <Card className="border-l-4 border-l-ey-yellow">
        <CardContent className="pt-6">
          <div className="flex flex-wrap items-baseline gap-x-6 gap-y-2">
            <div>
              <div className="text-xs uppercase tracking-wide text-muted-foreground">
                Suggested program
              </div>
              <div className="text-lg font-semibold text-ey-black">
                {result.program_suggestion || "—"}
              </div>
            </div>
            <div className="flex-1 min-w-[200px]">
              <div className="text-xs uppercase tracking-wide text-muted-foreground">
                Expected traction
              </div>
              <TractionBadge level={result.expected_traction} />
            </div>
          </div>
          {result.rationale && (
            <p className="mt-3 text-sm text-muted-foreground italic">
              “{result.rationale}”
            </p>
          )}
        </CardContent>
      </Card>

      <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
        {result.drafts.map((d, i) => <DraftCard key={i} draft={d} />)}
      </div>

      {result.long_form_article && (
        <Card>
          <CardHeader>
            <CardTitle className="text-lg">
              {result.long_form_title || "Long-form website article"}
            </CardTitle>
            <CardDescription>
              Ready to paste into your CMS — sections rendered from the AI
              draft. Edit freely before publishing.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Markdown>{result.long_form_article}</Markdown>
          </CardContent>
        </Card>
      )}
    </div>
  );
}

function TractionBadge({ level }: { level: string }) {
  const colour = {
    high: "bg-green-100 text-green-800",
    medium: "bg-amber-100 text-amber-800",
    low: "bg-red-100 text-red-800",
  }[level] || "bg-ey-grey-100 text-ey-grey-700";
  return (
    <span className={cn("inline-block mt-1 px-2.5 py-0.5 rounded-md text-sm font-semibold uppercase", colour)}>
      {level || "unknown"}
    </span>
  );
}

function DraftCard({ draft }: { draft: GeneratedDraft }) {
  const [copied, setCopied] = useState(false);

  function copy() {
    const text = `${draft.body}\n\n${draft.hashtags.join(" ")}`;
    navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  }

  return (
    <Card className="flex flex-col">
      <CardHeader className="pb-2">
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            {draft.platform} · {draft.language}
          </span>
        </div>
        <CardTitle className="text-base leading-snug mt-2">
          {draft.headline}
        </CardTitle>
      </CardHeader>
      <CardContent className="flex-1 flex flex-col space-y-3">
        <p className="text-sm text-ey-black whitespace-pre-wrap">
          {draft.body}
        </p>
        {draft.hashtags.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {draft.hashtags.map((h, i) => (
              <span key={i} className="text-xs text-ey-grey-700 bg-ey-grey-100 px-1.5 py-0.5 rounded">
                {h}
              </span>
            ))}
          </div>
        )}
        {draft.best_slot_hint && (
          <div className="text-xs text-muted-foreground border-l-2 border-ey-yellow pl-3 py-1">
            <strong className="text-ey-black">Best slot:</strong> {draft.best_slot_hint}
            {draft.why_this_works && (
              <div className="mt-1 italic">{draft.why_this_works}</div>
            )}
          </div>
        )}
        <div className="mt-auto pt-3 border-t flex gap-2">
          <Button size="sm" variant="outline" onClick={copy} className="flex-1">
            {copied ? "Copied ✓" : "Copy"}
          </Button>
          <Link
            href={`/?prefill=${encodeURIComponent(JSON.stringify({
              title: draft.headline,
              description: draft.body,
              platform: draft.platform,
            }))}`}
            className="flex-1"
          >
            <Button size="sm" className="w-full">Score this →</Button>
          </Link>
        </div>
      </CardContent>
    </Card>
  );
}
