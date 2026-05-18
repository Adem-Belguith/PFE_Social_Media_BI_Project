"use client";
import { Suspense, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "next/navigation";
import { ScoreForm } from "@/components/ScoreForm";
import { Results } from "@/components/Results";
import { api, type ScoreResponse, type ModelInfo } from "@/lib/api";

export default function ScorePage() {
  return (
    <Suspense fallback={<div className="text-muted-foreground">Loading&hellip;</div>}>
      <ScorePageInner />
    </Suspense>
  );
}

function ScorePageInner() {
  const [result, setResult] = useState<ScoreResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [modelInfo, setModelInfo] = useState<ModelInfo | null>(null);

  // Studio → Score hand-off: the "Score this" button in /studio links here
  // with ?prefill=<JSON-encoded {title, description, platform}>. We parse
  // it once on mount and pass the values into ScoreForm so the user lands
  // on the page with their draft already typed in.
  const searchParams = useSearchParams();
  const prefill = useMemo(() => {
    const raw = searchParams?.get("prefill");
    if (!raw) return undefined;
    try {
      const parsed = JSON.parse(raw);
      return {
        title: typeof parsed?.title === "string" ? parsed.title : undefined,
        description:
          typeof parsed?.description === "string" ? parsed.description : undefined,
        platform: typeof parsed?.platform === "string" ? parsed.platform : undefined,
      };
    } catch {
      // Malformed param — silently ignore, user sees the default placeholders.
      return undefined;
    }
  }, [searchParams]);

  // Load the live model card once on mount so the user sees the engagement
  // predictor's confidence stats before they run a request.
  useEffect(() => {
    api.modelInfo().then(setModelInfo).catch(() => setModelInfo(null));
  }, []);

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Score a draft post
        </h1>
        <p className="mt-1 text-muted-foreground">
          Get a predicted engagement rate with a confidence range, the key
          factors driving the prediction, and a comparison to similar past
          posts at the same time slot.
        </p>
      </div>

      {modelInfo && (
        <div className="rounded-lg border bg-gradient-to-r from-white to-ey-grey-100 px-5 py-4 flex flex-wrap items-center gap-x-6 gap-y-2">
          <div className="flex items-center gap-2">
            <div className="w-2 h-2 rounded-full bg-green-500 animate-pulse" />
            <span className="text-sm font-medium text-ey-black">
              Engagement predictor online
            </span>
          </div>
          {typeof modelInfo.holdout_metrics?.holdout_coverage === "number" && (
            <div className="text-xs text-muted-foreground">
              Confidence accuracy{" "}
              <strong className="text-ey-black">
                {(modelInfo.holdout_metrics.holdout_coverage * 100).toFixed(1)}%
              </strong>{" "}
              on the latest validation set
            </div>
          )}
          {typeof modelInfo.holdout_metrics?.holdout_mae === "number" && (
            <div className="ml-auto text-xs text-muted-foreground">
              Avg. prediction error{" "}
              <strong className="text-ey-black">
                {(modelInfo.holdout_metrics.holdout_mae * 100).toFixed(2)} pp
              </strong>
            </div>
          )}
        </div>
      )}

      <ScoreForm
        onResult={(r) => {
          setResult(r);
          setError(null);
        }}
        onError={setError}
        prefill={prefill}
      />

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm">
          {error}
        </div>
      )}

      {result && <Results result={result} />}
    </div>
  );
}
