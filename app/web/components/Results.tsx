"use client";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { ScoreResponse } from "@/lib/api";
import { pct, pp } from "@/lib/utils";

type Props = { result: ScoreResponse };

export function Results({ result }: Props) {
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <PredictionCard result={result} />
      <CohortCard result={result} />
      <div className="md:col-span-2">
        <ShapCard result={result} />
      </div>
    </div>
  );
}

// ── Headline number + conformal band visualization ─────────────────────────
function PredictionCard({ result }: Props) {
  const { predicted_engagement_rate, predicted_lower, predicted_upper, conformal_alpha } = result;
  // Render the band on a 0–10% range (typical for organic ER). Clamp the
  // span and compute the point marker position as a percentage of the
  // visual track.
  const trackMin = 0;
  const trackMax = Math.max(0.10, predicted_upper * 1.2);
  const span = trackMax - trackMin || 1;
  const leftPct = ((predicted_lower - trackMin) / span) * 100;
  const widthPct = ((predicted_upper - predicted_lower) / span) * 100;
  const pointPct = ((predicted_engagement_rate - trackMin) / span) * 100;
  const coverage = (1 - conformal_alpha) * 100;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Predicted engagement rate
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="text-5xl font-semibold text-ey-black">
          {pct(predicted_engagement_rate, 2)}
        </div>
        <div className="mt-2 text-sm text-muted-foreground">
          {coverage.toFixed(0)}% conformal confidence interval
        </div>

        <div className="mt-6 relative h-12">
          {/* Track */}
          <div className="absolute inset-x-0 top-1/2 -translate-y-1/2 h-2 rounded-full bg-ey-grey-100" />
          {/* Band */}
          <div
            className="conformal-band absolute top-1/2 -translate-y-1/2 h-3 rounded-full"
            style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
          />
          {/* Point marker */}
          <div
            className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-4 h-4 rounded-full bg-ey-black border-2 border-ey-yellow"
            style={{ left: `${pointPct}%` }}
          />
          {/* Labels */}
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

        <div className="mt-6 flex items-center gap-2 text-xs text-muted-foreground">
          <span className="inline-block w-2 h-2 rounded-full bg-ey-yellow" />
          <span>
            Served by <strong>{result.model_algorithm}</strong> ({result.model_version})
          </span>
        </div>
      </CardContent>
    </Card>
  );
}

// ── Matched-cohort historical reference ────────────────────────────────────
function CohortCard({ result }: Props) {
  const { cohort } = result;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Matched-cohort reference
        </CardTitle>
      </CardHeader>
      <CardContent>
        {cohort.n_matched === 0 ? (
          <div className="text-sm text-muted-foreground">
            No matching historical posts found for this slot. The prediction
            stands on the model alone — try widening the slot or running
            ETL on more data.
          </div>
        ) : (
          <>
            <div className="text-4xl font-semibold text-ey-black">
              {cohort.avg_engagement_rate !== null ? pct(cohort.avg_engagement_rate, 2) : "—"}
            </div>
            <div className="text-sm text-muted-foreground">
              average ER across <strong>{cohort.n_matched}</strong> similar past posts
              <br />
              (same platform · same program · same weekday · same hour ± 1)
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

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-md bg-ey-grey-100 p-3">
      <div className="text-xs uppercase tracking-wide text-muted-foreground">{label}</div>
      <div className="text-lg font-semibold text-ey-black">{value}</div>
    </div>
  );
}

// ── SHAP top-K horizontal waterfall ────────────────────────────────────────
function ShapCard({ result }: Props) {
  const features = result.shap_top_features;
  // Normalise bar widths against the largest absolute contribution so the
  // chart fills its row regardless of the actual magnitudes.
  const max = Math.max(...features.map((f) => Math.abs(f.contribution_pp)), 0.01);

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Top contributing features (TreeSHAP)
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="space-y-2.5">
          {features.map((f) => {
            const width = (Math.abs(f.contribution_pp) / max) * 50; // half-width — left or right of center
            const positive = f.direction === "positive";
            return (
              <div key={f.feature} className="grid grid-cols-[10rem_1fr_4.5rem] gap-3 items-center">
                <div className="text-sm font-medium text-ey-black truncate" title={f.feature}>
                  {f.feature}
                </div>
                <div className="relative h-6 bg-ey-grey-100 rounded">
                  <div className="absolute inset-y-0 left-1/2 w-px bg-ey-grey-300" />
                  <div
                    className={
                      positive
                        ? "absolute inset-y-0 left-1/2 rounded-r bg-ey-yellow"
                        : "absolute inset-y-0 right-1/2 rounded-l bg-ey-grey-700"
                    }
                    style={{ width: `${width}%` }}
                  />
                </div>
                <div
                  className={
                    "text-sm font-mono text-right " +
                    (positive ? "text-ey-black" : "text-ey-grey-700")
                  }
                >
                  {pp(f.contribution_pp)}
                </div>
              </div>
            );
          })}
        </div>
        <div className="mt-4 text-xs text-muted-foreground">
          Yellow bars push the prediction <strong>up</strong>; grey bars push
          it <strong>down</strong>. Contributions are in percentage points of
          engagement rate.
        </div>
      </CardContent>
    </Card>
  );
}
