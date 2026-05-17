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
        <div className="rounded-lg border bg-gradient-to-r from-white to-ey-grey-100 px-5 py-4 flex flex-wrap items-center gap-x-6 gap-y-2">
          <div className="flex items-center gap-2">
            <div className="w-2 h-2 rounded-full bg-green-500 animate-pulse" />
            <span className="text-sm font-medium text-ey-black">
              Production engagement predictor
            </span>
          </div>
          {typeof modelInfo.holdout_metrics?.holdout_coverage === "number" && (
            <div className="text-xs text-muted-foreground">
              Validated at{" "}
              <strong className="text-ey-black">
                {(modelInfo.holdout_metrics.holdout_coverage * 100).toFixed(1)}%
              </strong>{" "}
              confidence accuracy on the latest validation set
            </div>
          )}
          <details className="ml-auto text-xs">
            <summary className="cursor-pointer text-muted-foreground hover:text-ey-black select-none">
              Model details
            </summary>
            <div className="absolute mt-2 right-0 bg-white border rounded-md shadow-lg p-3 text-xs space-y-1 z-10 min-w-[260px]">
              <div>
                <span className="text-muted-foreground">Model: </span>
                <strong className="text-ey-black">{modelInfo.registered_name}</strong>{" "}
                <span className="text-muted-foreground">{modelInfo.production_version}</span>
              </div>
              <div>
                <span className="text-muted-foreground">Algorithm: </span>
                <strong className="text-ey-black">{modelInfo.algorithm}</strong>
              </div>
              {typeof modelInfo.holdout_metrics?.holdout_mae === "number" && (
                <div>
                  <span className="text-muted-foreground">Holdout MAE: </span>
                  <strong className="text-ey-black">
                    {modelInfo.holdout_metrics.holdout_mae.toFixed(4)}
                  </strong>
                </div>
              )}
              <div className="pt-1 border-t text-[10px] text-muted-foreground">
                Trained on Express FM warehouse · auto-promoted by MLflow registry
              </div>
            </div>
          </details>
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
