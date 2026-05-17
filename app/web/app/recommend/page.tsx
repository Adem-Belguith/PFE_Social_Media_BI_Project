"use client";
import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Input, Textarea } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/select";
import { RecommendResults } from "@/components/RecommendResults";
import {
  api,
  type CategoriesResponse,
  type RecommendResponse,
  type ScoreRequest,
} from "@/lib/api";

// The Recommend page uses the same form schema as Score (the input is a
// draft post) but the result is the 168-slot scan, not a single-slot
// prediction. Reusing the form fields keeps the UX consistent — what
// you'd score becomes what you'd recommend slots for, with no re-entry.

export default function RecommendPage() {
  const [cats, setCats] = useState<CategoriesResponse | null>(null);
  const [catsError, setCatsError] = useState<string | null>(null);
  const [form, setForm] = useState<ScoreRequest | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<RecommendResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.categories()
      .then((c) => {
        setCats(c);
        setForm({
          title: "Nouvelle analyse fiscale pour startups",
          description: "Décryptage des mesures budgétaires 2026.",
          platform: c.platforms[0] ?? "",
          program: c.programs[0]?.name ?? "",
          category: c.programs[0]?.category ?? c.categories[0] ?? "",
          content_language: c.content_languages[0] ?? "fr",
          season: c.seasons[0] ?? "Spring",
          day_of_week: c.days_of_week[4] ?? "Friday",
          published_hour: 20,
          impressions: 0,
          video_views: 0,
        });
      })
      .catch((err) => setCatsError(err instanceof Error ? err.message : String(err)));
  }, []);

  function update<K extends keyof ScoreRequest>(key: K, value: ScoreRequest[K]) {
    if (!form) return;
    setForm((prev) => {
      if (!prev) return prev;
      const next = { ...prev, [key]: value };
      if (key === "program") {
        const auto = cats?.programs.find((p) => p.name === value);
        if (auto?.category) next.category = auto.category;
      }
      return next;
    });
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (!form) return;
    setSubmitting(true);
    setError(null);
    try {
      const r = await api.recommend(form, 5);
      setResult(r);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }

  if (catsError) {
    return (
      <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm">
        Couldn’t load categories: {catsError}
      </div>
    );
  }

  if (!cats || !form) {
    return (
      <Card>
        <CardContent className="py-12 text-center text-muted-foreground">
          Loading form options…
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Best slot recommender
        </h1>
        <p className="mt-1 text-muted-foreground">
          Scans all 168 (day × hour) candidate slots for your draft post and
          returns the top 5 by predicted engagement rate. Each top slot is
          enriched with a matched-cohort historical reference for context.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Draft post</CardTitle>
          <CardDescription>
            The post content + platform + program are fixed; the recommender
            varies the day-of-week and posting hour to find better slots.
            Your <em>current</em> choice (Day / Hour fields below) is the
            comparison baseline — the top-5 list shows how many percentage
            points better each recommendation is.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={onSubmit} className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="md:col-span-2 space-y-1.5">
              <Label htmlFor="title">Post title</Label>
              <Input
                id="title" required
                value={form.title}
                onChange={(e) => update("title", e.target.value)}
              />
            </div>

            <div className="md:col-span-2 space-y-1.5">
              <Label htmlFor="description">Description</Label>
              <Textarea
                id="description" rows={2}
                value={form.description}
                onChange={(e) => update("description", e.target.value)}
              />
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="platform">Platform</Label>
              <NativeSelect
                id="platform" value={form.platform}
                onChange={(e) => update("platform", e.target.value)}
              >
                {cats.platforms.map((p) => <option key={p} value={p}>{p}</option>)}
              </NativeSelect>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="program">Program</Label>
              <NativeSelect
                id="program" value={form.program}
                onChange={(e) => update("program", e.target.value)}
              >
                {cats.programs.map((p) => <option key={p.name} value={p.name}>{p.name}</option>)}
              </NativeSelect>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="language">Language</Label>
              <NativeSelect
                id="language" value={form.content_language}
                onChange={(e) => update("content_language", e.target.value)}
              >
                {cats.content_languages.map((l) => (
                  <option key={l} value={l}>{l.toUpperCase()}</option>
                ))}
              </NativeSelect>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="season">Season</Label>
              <NativeSelect
                id="season" value={form.season}
                onChange={(e) => update("season", e.target.value)}
              >
                {cats.seasons.map((s) => <option key={s} value={s}>{s}</option>)}
              </NativeSelect>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="day">Current day</Label>
              <NativeSelect
                id="day" value={form.day_of_week}
                onChange={(e) => update("day_of_week", e.target.value)}
              >
                {cats.days_of_week.map((d) => <option key={d} value={d}>{d}</option>)}
              </NativeSelect>
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="hour">Current hour (0–23)</Label>
              <Input
                id="hour" type="number" min={0} max={23}
                value={form.published_hour}
                onChange={(e) => update("published_hour", Math.max(0, Math.min(23, +e.target.value)))}
              />
            </div>

            <div className="md:col-span-2 pt-2">
              <Button type="submit" disabled={submitting} size="lg" className="w-full md:w-auto">
                {submitting ? "Scanning 168 slots…" : "Find best slots"}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm">
          {error}
        </div>
      )}

      {result && <RecommendResults result={result} />}
    </div>
  );
}
