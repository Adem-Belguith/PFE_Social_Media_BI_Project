"use client";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { CohortReference, ScoreResponse, SimilarPost } from "@/lib/api";
import { cn, friendlyFeature, pct, pp } from "@/lib/utils";

type Props = { result: ScoreResponse };

export function Results({ result }: Props) {
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <PredictionCard result={result} />
      <CohortCard
        cohort={result.cohort}
        subtitle="(same time slot, or similar content)"
      />
      <div className="md:col-span-2">
        <ShapCard result={result} />
      </div>
    </div>
  );
}

// ── Headline number + confidence-band visualization ─────────────────────────
function PredictionCard({ result }: Props) {
  const { predicted_engagement_rate, predicted_lower, predicted_upper, conformal_alpha } = result;
  const trackMin = 0;
  const trackMax = Math.max(0.10, predicted_upper * 1.2);
  const span = trackMax - trackMin || 1;
  const leftPct = ((predicted_lower - trackMin) / span) * 100;
  const widthPct = ((predicted_upper - predicted_lower) / span) * 100;
  const pointPct = ((predicted_engagement_rate - trackMin) / span) * 100;
  const coverage = (1 - conformal_alpha) * 100;

  return (
    <Card className="border-l-4 border-l-ey-yellow">
      <CardHeader>
        <CardTitle className="text-sm font-medium text-muted-foreground uppercase tracking-wide">
          Predicted engagement rate
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="text-5xl font-semibold text-ey-black tracking-tight">
          {pct(predicted_engagement_rate, 2)}
        </div>
        <div className="mt-2 text-sm text-muted-foreground">
          Likely range: {pct(predicted_lower, 2)} – {pct(predicted_upper, 2)}{" "}
          <span className="text-xs">({coverage.toFixed(0)}% confidence)</span>
        </div>

        <div className="mt-6 relative h-12">
          <div className="absolute inset-x-0 top-1/2 -translate-y-1/2 h-2 rounded-full bg-ey-grey-100" />
          <div
            className="conformal-band absolute top-1/2 -translate-y-1/2 h-3 rounded-full"
            style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
          />
          <div
            className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-5 h-5 rounded-full bg-ey-black border-2 border-ey-yellow shadow-md"
            style={{ left: `${pointPct}%` }}
          />
          <div
            className="absolute -bottom-5 text-xs text-muted-foreground"
            style={{ left: `${leftPct}%` }}
          >
            {pct(predicted_lower, 2)}
          </div>
          <div
            className="absolute -bottom-5 text-xs text-muted-foreground -translate-x-full"
            style={{ left: `${leftPct + widthPct}%` }}
          >
            {pct(predicted_upper, 2)}
          </div>
        </div>

        <div className="mt-8 flex justify-between text-xs text-muted-foreground">
          <span>{pct(trackMin, 0)}</span>
          <span>{pct(trackMax, 0)}</span>
        </div>

        <p className="mt-6 text-xs text-muted-foreground">
          The shaded band represents the range where the actual engagement
          rate is expected to fall, with {coverage}% confidence based on
          performance against held-out historical posts.
        </p>
      </CardContent>
    </Card>
  );
}

// ── Reference cohort (reusable: takes cohort + subtitle props) ───────────
// Used by Score (slot UNION NLP-similar) and Studio (NLP-only, no slot).
export function CohortCard({
  cohort,
  subtitle,
}: {
  cohort: CohortReference;
  subtitle: string;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Similar past posts
        </CardTitle>
      </CardHeader>
      <CardContent>
        {cohort.n_matched === 0 ? (
          <div className="text-sm text-muted-foreground">
            No past posts found for this slot or topic. The prediction is
            based on the model alone &mdash; revisit once more data is
            available.
          </div>
        ) : (
          <>
            <div className="text-4xl font-semibold text-ey-black">
              {cohort.avg_engagement_rate !== null ? pct(cohort.avg_engagement_rate, 2) : "—"}
            </div>
            <div className="text-sm text-muted-foreground">
              average engagement across <strong>{cohort.n_matched}</strong> past posts
              <br />
              {subtitle}
            </div>
            {cohort.median_engagement_rate !== null && (
              <div className="mt-4 grid grid-cols-3 gap-3 text-center">
                <Stat label="P25" value={pct(cohort.p25 ?? 0, 2)} />
                <Stat label="Median" value={pct(cohort.median_engagement_rate, 2)} />
                <Stat label="P75" value={pct(cohort.p75 ?? 0, 2)} />
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}

// ── Most similar past content (semantic, embedding-cosine) ───────────────
export function SimilarPostsCard({ posts }: { posts: SimilarPost[] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Most similar past content
        </CardTitle>
        <p className="text-xs text-muted-foreground mt-1">
          Top {posts.length} past posts whose text is closest to this draft
          &mdash; matched on meaning, not time of day.
        </p>
      </CardHeader>
      <CardContent>
        <ul className="divide-y divide-ey-grey-100">
          {posts.map((p) => (
            <li
              key={p.post_id}
              className="grid grid-cols-[1fr_auto] gap-4 py-3 items-start"
            >
              <div className="min-w-0">
                <div
                  className="text-sm font-medium text-ey-black truncate"
                  title={p.title}
                >
                  {p.title}
                </div>
                <div className="text-xs text-muted-foreground mt-0.5">
                  {p.platform} &middot; {p.program}
                </div>
              </div>
              <div className="text-right shrink-0">
                <div className="text-sm font-semibold text-ey-black tabular-nums">
                  {pct(p.engagement_rate, 2)}
                </div>
                <div className="text-[11px] uppercase tracking-wide text-muted-foreground">
                  {(p.similarity * 100).toFixed(0)}% match
                </div>
              </div>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-md bg-ey-grey-100 p-3">
      <div className="text-xs uppercase tracking-wide text-muted-foreground">{label}</div>
      <div className="text-lg font-semibold text-ey-black">{value}</div>
    </div>
  );
}

// ── Top drivers (what's pulling the prediction up vs down) ─────────────────
function ShapCard({ result }: Props) {
  const features = result.shap_top_features;
  const max = Math.max(...features.map((f) => Math.abs(f.contribution_pp)), 0.01);

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm font-medium text-muted-foreground uppercase tracking-wide">
          What's driving this prediction
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="space-y-2.5">
          {features.map((f) => {
            const width = (Math.abs(f.contribution_pp) / max) * 50;
            const positive = f.direction === "positive";
            const label = friendlyFeature(f.feature);
            return (
              <div
                key={f.feature}
                className="grid grid-cols-[11rem_1fr_4.5rem] gap-3 items-center"
              >
                <div
                  className="text-sm font-medium text-ey-black truncate"
                  title={f.feature}
                >
                  {label}
                </div>
                <div className="relative h-6 bg-ey-grey-100 rounded overflow-hidden">
                  <div className="absolute inset-y-0 left-1/2 w-px bg-ey-grey-300" />
                  <div
                    className={cn(
                      "absolute inset-y-0 transition-all",
                      positive
                        ? "left-1/2 rounded-r bg-ey-yellow"
                        : "right-1/2 rounded-l bg-ey-grey-700",
                    )}
                    style={{ width: `${width}%` }}
                  />
                </div>
                <div
                  className={cn(
                    "text-sm font-mono text-right tabular-nums",
                    positive ? "text-ey-black font-semibold" : "text-ey-grey-700",
                  )}
                >
                  {pp(f.contribution_pp)}
                </div>
              </div>
            );
          })}
        </div>
        <div className="mt-4 text-xs text-muted-foreground leading-relaxed">
          <span className="inline-block w-2 h-2 bg-ey-yellow mr-1 align-middle" />
          Yellow = boosts engagement.
          <span className="inline-block w-2 h-2 bg-ey-grey-700 ml-3 mr-1 align-middle" />
          Grey = reduces it. Numbers are in percentage points of engagement rate.
        </div>
      </CardContent>
    </Card>
  );
}
