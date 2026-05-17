"use client";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Input, Textarea } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/select";
import {
  api,
  type CategoriesResponse,
  type ScoreRequest,
  type ScoreResponse,
} from "@/lib/api";

type Props = {
  onResult: (r: ScoreResponse) => void;
  onError: (e: string) => void;
};

// ──────────────────────────────────────────────────────────────────────────
// ScoreForm — dropdowns are populated from /categories at runtime so the
// values always match what the model saw at training time. This is what
// makes the matched-cohort lookup return real rows instead of zeros.
//
// While /categories is in flight we render the form in a disabled state
// with a loading label; on failure we surface the error inline so the
// user knows the warehouse couldn't be reached.
// ──────────────────────────────────────────────────────────────────────────

export function ScoreForm({ onResult, onError }: Props) {
  const [submitting, setSubmitting] = useState(false);
  const [cats, setCats] = useState<CategoriesResponse | null>(null);
  const [catsError, setCatsError] = useState<string | null>(null);
  const [form, setForm] = useState<ScoreRequest | null>(null);

  // Fetch options once on mount and pick sensible defaults from the
  // first value of each list. Avoids hardcoded strings drifting from
  // the warehouse over time.
  useEffect(() => {
    api.categories()
      .then((c) => {
        setCats(c);
        setForm({
          title: "Tunisie qualifie pour la CAN 2026",
          description: "Notre équipe nationale a brillé hier soir contre la Libye.",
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

  // Quick lookup so updating `program` auto-fills `category` from the
  // program's canonical category. Built once per cats load.
  const programToCategory = useMemo(() => {
    const m = new Map<string, string | null>();
    cats?.programs.forEach((p) => m.set(p.name, p.category));
    return m;
  }, [cats]);

  function update<K extends keyof ScoreRequest>(key: K, value: ScoreRequest[K]) {
    if (!form) return;
    setForm((prev) => {
      if (!prev) return prev;
      const next = { ...prev, [key]: value };
      if (key === "program") {
        const auto = programToCategory.get(value as string);
        if (auto) next.category = auto;
      }
      return next;
    });
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (!form) return;
    setSubmitting(true);
    try {
      const result = await api.score(form);
      onResult(result);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }

  if (catsError) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Couldn’t load form options</CardTitle>
          <CardDescription>
            The API returned an error fetching the dropdown values from the
            warehouse. The model is loaded but you can’t score until this
            resolves.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm font-mono">
            {catsError}
          </div>
        </CardContent>
      </Card>
    );
  }

  if (!cats || !form) {
    return (
      <Card>
        <CardContent className="py-12 text-center text-muted-foreground">
          Loading form options from the warehouse…
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Score a draft post</CardTitle>
        <CardDescription>
          The engagement model returns a predicted ER plus an 80% conformal
          confidence interval, the top 5 features driving the prediction,
          and a matched-cohort historical reference from similar past posts.
          Dropdown values are pulled live from the warehouse — the model
          only sees what your data has actually seen.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={onSubmit} className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="md:col-span-2 space-y-1.5">
            <Label htmlFor="title">Post title</Label>
            <Input
              id="title"
              required
              value={form.title}
              onChange={(e) => update("title", e.target.value)}
              placeholder="E.g. Breaking — new music release"
            />
          </div>

          <div className="md:col-span-2 space-y-1.5">
            <Label htmlFor="description">Description</Label>
            <Textarea
              id="description"
              rows={3}
              value={form.description}
              onChange={(e) => update("description", e.target.value)}
              placeholder="Optional caption / body copy"
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="platform">Platform</Label>
            <NativeSelect
              id="platform"
              value={form.platform}
              onChange={(e) => update("platform", e.target.value)}
            >
              {cats.platforms.map((p) => <option key={p} value={p}>{p}</option>)}
            </NativeSelect>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="program">Program</Label>
            <NativeSelect
              id="program"
              value={form.program}
              onChange={(e) => update("program", e.target.value)}
            >
              {cats.programs.map((p) => (
                <option key={p.name} value={p.name}>{p.name}</option>
              ))}
            </NativeSelect>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="category" className="flex items-center gap-2">
              Category
              <span className="text-xs font-normal text-muted-foreground">
                (auto-derived from program)
              </span>
            </Label>
            <NativeSelect
              id="category"
              value={form.category}
              disabled
              aria-readonly="true"
              className="bg-ey-grey-100 cursor-not-allowed opacity-90"
            >
              {/* Show the current value AND all known categories so the
                  control's option list isn't confusingly empty. The select
                  is disabled — picking a different value is impossible. */}
              {cats.categories.includes(form.category) ? null : (
                <option value={form.category}>{form.category}</option>
              )}
              {cats.categories.map((c) => <option key={c} value={c}>{c}</option>)}
            </NativeSelect>
            <p className="text-xs text-muted-foreground">
              In Express FM’s data each program maps to exactly one category,
              so the model uses <strong>program</strong> as the discriminating
              feature. Changing category alone wouldn’t move the prediction.
            </p>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="language">Language</Label>
            <NativeSelect
              id="language"
              value={form.content_language}
              onChange={(e) => update("content_language", e.target.value)}
            >
              {cats.content_languages.map((l) => (
                <option key={l} value={l}>{l.toUpperCase()}</option>
              ))}
            </NativeSelect>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="day">Day of week</Label>
            <NativeSelect
              id="day"
              value={form.day_of_week}
              onChange={(e) => update("day_of_week", e.target.value)}
            >
              {cats.days_of_week.map((d) => <option key={d} value={d}>{d}</option>)}
            </NativeSelect>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="hour">Hour (0–23)</Label>
            <Input
              id="hour"
              type="number"
              min={0}
              max={23}
              value={form.published_hour}
              onChange={(e) => update("published_hour", Math.max(0, Math.min(23, +e.target.value)))}
            />
          </div>

          <div className="md:col-span-2 pt-2">
            <Button type="submit" disabled={submitting} size="lg" className="w-full md:w-auto">
              {submitting ? "Scoring…" : "Score this post"}
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  );
}
