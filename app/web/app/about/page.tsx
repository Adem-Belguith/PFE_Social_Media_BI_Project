"use client";
import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { api, type ModelInfo } from "@/lib/api";

// About / "the technology behind the platform" page.
// All the model-internal information (algorithm name, registry name,
// validation metrics) that used to leak into the client-facing pages
// lives here. Curious users can click "About" in the nav; the rest of
// the product reads as a clean editorial tool.

export default function AboutPage() {
  const [modelInfo, setModelInfo] = useState<ModelInfo | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.modelInfo().then(setModelInfo).catch((e) => setError(String(e)));
  }, []);

  return (
    <div className="space-y-6 max-w-4xl">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          About this platform
        </h1>
        <p className="mt-1 text-muted-foreground">
          A behind-the-scenes look at how Express FM&rsquo;s editorial
          intelligence works.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">What it does</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed">
          <p>
            The platform turns Express FM&rsquo;s posting history into
            decision support for the editorial team. It uses four
            connected capabilities:
          </p>
          <ul className="list-disc pl-5 space-y-2 marker:text-ey-yellow">
            <li>
              <strong className="text-ey-black">Score</strong> &mdash; predict
              the engagement rate of a draft post for any program, platform,
              language, and posting time, with a confidence range and the
              key factors driving the prediction.
            </li>
            <li>
              <strong className="text-ey-black">Best time</strong> &mdash;
              for any draft, scan all 168 (day &times; hour) windows in
              the week and surface the top 5 by predicted engagement.
            </li>
            <li>
              <strong className="text-ey-black">Studio</strong> &mdash;
              generate platform-tailored drafts from any news article,
              grounded in what historically performs well for Express FM.
            </li>
            <li>
              <strong className="text-ey-black">Assistant</strong> &mdash;
              ask questions about programs, posting performance, and the
              live Tunisian news landscape; every answer cites the data
              it used.
            </li>
          </ul>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">How it learns</CardTitle>
          <CardDescription>
            The engagement predictor is trained continuously on Express
            FM&rsquo;s own historical posts.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed">
          <p>
            Every night, the pipeline ingests the latest posts, cleans
            them against quality rules, and re-evaluates the engagement
            predictor. A separate weekly check tries multiple algorithm
            choices and automatically promotes the best performer
            &mdash; so the predictor improves on its own as more data
            arrives, without any code release.
          </p>
          <p>
            Predictions come with a confidence range, not a single
            number. That range is calibrated against held-out historical
            posts so a stated &ldquo;80% confident&rdquo; really means
            roughly 80% of past posts fell inside their predicted range.
          </p>
        </CardContent>
      </Card>

      {modelInfo && (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Live model</CardTitle>
            <CardDescription>
              Snapshot of the predictor currently serving requests.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-8 gap-y-3 text-sm">
              <div>
                <dt className="text-xs uppercase tracking-wide text-muted-foreground">
                  Predictor
                </dt>
                <dd className="text-ey-black font-medium">
                  {modelInfo.registered_name}
                </dd>
              </div>
              <div>
                <dt className="text-xs uppercase tracking-wide text-muted-foreground">
                  Version
                </dt>
                <dd className="text-ey-black font-medium">
                  {modelInfo.production_version}
                </dd>
              </div>
              <div>
                <dt className="text-xs uppercase tracking-wide text-muted-foreground">
                  Algorithm
                </dt>
                <dd className="text-ey-black font-medium">{modelInfo.algorithm}</dd>
              </div>
              {typeof modelInfo.holdout_metrics?.holdout_mae === "number" && (
                <div>
                  <dt className="text-xs uppercase tracking-wide text-muted-foreground">
                    Average prediction error
                  </dt>
                  <dd className="text-ey-black font-medium">
                    {(modelInfo.holdout_metrics.holdout_mae * 100).toFixed(2)} pp
                  </dd>
                </div>
              )}
              {typeof modelInfo.holdout_metrics?.holdout_coverage ===
                "number" && (
                <div>
                  <dt className="text-xs uppercase tracking-wide text-muted-foreground">
                    Confidence accuracy
                  </dt>
                  <dd className="text-ey-black font-medium">
                    {(modelInfo.holdout_metrics.holdout_coverage * 100).toFixed(
                      1
                    )}
                    %
                  </dd>
                </div>
              )}
            </dl>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Trust &amp; transparency</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed">
          <ul className="list-disc pl-5 space-y-2 marker:text-ey-yellow">
            <li>
              <strong className="text-ey-black">Honest validation:</strong>{" "}
              predictors are evaluated on posts they&rsquo;ve never seen,
              not the ones they trained on.
            </li>
            <li>
              <strong className="text-ey-black">Explainable predictions:</strong>{" "}
              every score comes with the top factors that pulled the
              prediction up or down, so you can see why.
            </li>
            <li>
              <strong className="text-ey-black">Quality gates:</strong> the
              nightly pipeline halts and alerts the team if data quality
              degrades, instead of silently serving bad predictions.
            </li>
            <li>
              <strong className="text-ey-black">Drift monitoring:</strong>{" "}
              the platform watches for changes in what the data looks like
              over time and flags them for review.
            </li>
          </ul>
        </CardContent>
      </Card>

      {error && (
        <div className="text-xs text-muted-foreground">
          Live model details unavailable right now.
        </div>
      )}
    </div>
  );
}
