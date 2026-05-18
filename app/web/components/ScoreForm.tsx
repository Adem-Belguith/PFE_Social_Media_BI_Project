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

type Prefill = Partial<Pick<ScoreRequest, "title" | "description" | "platform">>;

type Props = {
  onResult: (r: ScoreResponse) => void;
  onError: (e: string) => void;
  // Optional prefill — typically passed by the Studio's "Score this draft"
  // hand-off so the user lands on the form with their draft already filled
  // in. Falls back to neutral defaults when omitted.
  prefill?: Prefill;
};

// ──────────────────────────────────────────────────────────────────────────
// ScoreForm — dropdowns are populated live from /categories so the
// values always match what the engagement model was trained on (i.e. real
// programs, real cities, real platforms from your own historical posts).
//
// While the options are loading we show a disabled placeholder; on
// failure we surface a clear, non-technical error message.
// ──────────────────────────────────────────────────────────────────────────

export function ScoreForm({ onResult, onError, prefill }: Props) {
  const [submitting, setSubmitting] = useState(false);
  const [cats, setCats] = useState<CategoriesResponse | null>(null);
  const [catsError, setCatsError] = useState<string | null>(null);
  const [form, setForm] = useState<ScoreRequest | null>(null);

  // Fetch the dropdown options once on mount and pick sensible defaults
  // from the first value of each list. Any prefill values (from a Studio
  // draft hand-off) override the placeholders so the user lands on the
  // page with their content already typed in.
  useEffect(() => {
    api.categories()
      .then((c) => {
        setCats(c);
        const platformDefault = c.platforms[0] ?? "";
        // Honour prefill.platform if it's one the engagement model knows;
        // otherwise fall back to the first valid option so the form
        // submission doesn't 422 on an unrecognised value.
        const prefilledPlatform =
          prefill?.platform && c.platforms.includes(prefill.platform)
            ? prefill.platform
            : platformDefault;
        setForm({
          title: prefill?.title ?? "Tunisie qualifie pour la CAN 2026",
          description:
            prefill?.description ??
            "Notre équipe nationale a brillé hier soir contre la Libye.",
          platform: prefilledPlatform,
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
    // prefill is read once at mount — subsequent prefill prop changes
    // (e.g. from rapid back-and-forth navigation) shouldn't blow away
    // edits the user has already made to the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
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
          <CardTitle>Couldn&rsquo;t load post options</CardTitle>
          <CardDescription>
            We hit a problem loading the program and platform options. The
            engagement predictor is online, but scoring needs these values
            first. Please refresh the page in a moment.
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
          Loading post options&hellip;
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Score a draft post</CardTitle>
        <CardDescription>
          Get a predicted engagement rate with a confidence range, the
          top factors driving the prediction, and a comparison to similar
          past posts at the same slot. Dropdowns reflect the real programs
          and platforms in your Express FM history.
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
              At Express FM each program belongs to a single category, so
              the prediction follows from the <strong>program</strong> you
              pick &mdash; the category field updates automatically.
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
