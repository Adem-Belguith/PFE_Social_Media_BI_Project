import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

// shadcn/ui's standard helper — composes Tailwind classes with conditional
// logic + dedupes conflicts (so `bg-red-500` + `bg-blue-500` → `bg-blue-500`).
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function pct(value: number, digits = 2): string {
  return `${(value * 100).toFixed(digits)}%`;
}

export function pp(value: number, digits = 2): string {
  // value is already in percentage points (the API converts SHAP into pp).
  const sign = value > 0 ? "+" : value < 0 ? "" : "";
  return `${sign}${value.toFixed(digits)} pp`;
}

// Translate raw feature names from the FeaturePipeline into business-friendly
// labels for non-technical viewers. Returns the original key if no mapping
// exists, so adding a new feature doesn't break the UI — it just shows the
// raw name until we add a friendly label.
const FEATURE_LABELS: Record<string, string> = {
  // time
  hour_sin: "Time of day pattern",
  hour_cos: "Time of day pattern",
  month_sin: "Month of year pattern",
  month_cos: "Month of year pattern",
  day_num: "Day of week",
  is_weekend_int: "Weekend posting",
  // volume
  impressions: "Expected reach",
  video_views: "Video views",
  // NLP stats
  text_length: "Post length",
  n_hashtags_in_text: "Hashtag count",
  n_emojis: "Emoji usage",
  n_uppercase_runs: "Emphasis (CAPS)",
  has_question_int: "Asks a question",
  has_exclamation_int: "Uses exclamations",
  has_url_int: "Contains a link",
  sentiment_score: "Sentiment tone",
  sentiment_confidence: "Sentiment confidence",
  // PCA on embeddings → "topic" components
  emb_pca_0: "Content style ・ 1",
  emb_pca_1: "Content style ・ 2",
  emb_pca_2: "Content style ・ 3",
  emb_pca_3: "Content style ・ 4",
  emb_pca_4: "Content style ・ 5",
};

// One-hot attributes. The API merges each attribute's columns into one
// driver named after the post's own value, e.g. "platform_LinkedIn", or the
// bare attribute ("platform") when the value was not seen in training.
const ONE_HOT_LABELS: Record<string, string> = {
  platform: "Platform",
  program: "Programme",
  category: "Category",
  season: "Season",
  content_language: "Language",
};

export function friendlyFeature(raw: string): string {
  if (raw in ONE_HOT_LABELS) return ONE_HOT_LABELS[raw];
  // "platform_Facebook" → "Platform: Facebook"
  for (const [attr, label] of Object.entries(ONE_HOT_LABELS)) {
    if (raw.startsWith(`${attr}_`)) {
      const value = raw.slice(attr.length + 1).replace(/_/g, " ");
      return `${label}: ${value}`;
    }
  }
  return FEATURE_LABELS[raw] || raw;
}
