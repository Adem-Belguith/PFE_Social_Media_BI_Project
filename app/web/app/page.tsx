"use client";
import { useEffect, useState } from "react";
import { ScoreForm } from "@/components/ScoreForm";
import { Results } from "@/components/Results";
import { api, type ScoreResponse, type ModelInfo } from "@/lib/api";

export default function ScorePage() {
  const [result, setResult] = useState<ScoreResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [modelInfo, setModelInfo] = useState<ModelInfo | null>(null);

  // Pull the production model card once on mount — lets the user see
  // which model version + algorithm they're scoring against without
  // running a request first.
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
          Predict engagement rate with an 80% conformal interval and
          per-feature SHAP attribution. Anchored to a matched-cohort of
          historical posts at the same slot.
        </p>
      </div>

      {modelInfo && (
        <div className="rounded-md border bg-ey-grey-100 px-4 py-3 text-sm flex flex-wrap items-center gap-x-6 gap-y-1">
          <span>
            <span className="text-muted-foreground">Model </span>
            <strong className="text-ey-black">{modelInfo.registered_name}</strong>
          </span>
          <span>
            <span className="text-muted-foreground">@production</span>{" "}
            <strong className="text-ey-black">{modelInfo.production_version}</strong>
          </span>
          <span>
            <span className="text-muted-foreground">algorithm </span>
            <strong className="text-ey-black">{modelInfo.algorithm}</strong>
          </span>
          {typeof modelInfo.holdout_metrics?.holdout_mae === "number" && (
            <span>
              <span className="text-muted-foreground">holdout MAE </span>
              <strong className="text-ey-black">
                {modelInfo.holdout_metrics.holdout_mae.toFixed(4)}
              </strong>
            </span>
          )}
          {typeof modelInfo.holdout_metrics?.holdout_coverage === "number" && (
            <span>
              <span className="text-muted-foreground">empirical coverage </span>
              <strong className="text-ey-black">
                {(modelInfo.holdout_metrics.holdout_coverage * 100).toFixed(1)}%
              </strong>
            </span>
          )}
        </div>
      )}

      <ScoreForm onResult={(r) => { setResult(r); setError(null); }} onError={setError} />

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-4 py-3 text-sm">
          {error}
        </div>
      )}

      {result && <Results result={result} />}
    </div>
  );
}
