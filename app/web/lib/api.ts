// API wrapper — single place to change if the API URL or auth changes.
// All requests go through here so we can layer in retries / auth headers
// / loading state without touching individual pages.

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8001";

// Categorical values are sourced from /categories at runtime — what's in
// the warehouse is what's in the UI. Plain string types here so the front-end
// doesn't pin literal sets that drift from the warehouse over time.
export type Platform = string;
export type Program = string;
export type Category = string;
export type ContentLanguage = string;
export type Season = string;
export type DayOfWeek = string;

export interface ProgramOption {
  name: string;
  category: string | null;
}

export interface CategoriesResponse {
  platforms: string[];
  programs: ProgramOption[];
  categories: string[];
  seasons: string[];
  content_languages: string[];
  days_of_week: string[];
}

export interface ScoreRequest {
  title: string;
  description: string;
  platform: string;
  program: string;
  category: string;
  content_language: string;
  season: string;
  day_of_week: string;
  published_hour: number;
  impressions: number;
  video_views: number;
}

export interface ShapFeature {
  feature: string;
  contribution_pp: number;
  direction: "positive" | "negative";
}

export interface CohortReference {
  n_matched: number;
  avg_engagement_rate: number | null;
  median_engagement_rate: number | null;
  p25: number | null;
  p75: number | null;
}

export interface ScoreResponse {
  predicted_engagement_rate: number;
  predicted_lower: number;
  predicted_upper: number;
  conformal_alpha: number;
  shap_top_features: ShapFeature[];
  cohort: CohortReference;
  model_version: string;
  model_algorithm: string;
}

// ── /recommend response — best-slot recommender (Phase 4.6) ───────────────
export interface SlotScore {
  day_of_week: string;
  published_hour: number;
  predicted_engagement_rate: number;
  predicted_lower: number;
  predicted_upper: number;
}

export interface RecommendedSlot extends SlotScore {
  cohort: CohortReference;
  delta_vs_current_pp: number;
}

export interface RecommendResponse {
  current_slot: SlotScore;
  top_slots: RecommendedSlot[];
  all_slots: SlotScore[];
  model_version: string;
  model_algorithm: string;
}

export interface ModelInfo {
  model_name: string;
  registered_name: string;
  production_version: string;
  run_id: string;
  holdout_metrics: Record<string, number>;
  algorithm: string;
  mlflow_tracking_uri: string;
  loaded_at: string;
}

async function jsonFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`${API_URL}${path}`, {
    headers: { "Content-Type": "application/json" },
    cache: "no-store",
    ...init,
  });
  if (!r.ok) {
    let detail = await r.text();
    try { detail = JSON.parse(detail).detail ?? detail; } catch { /* keep text */ }
    throw new Error(`${r.status} ${r.statusText}: ${detail}`);
  }
  return r.json() as Promise<T>;
}

// ── AI assistant types (Phase 4.7) ────────────────────────────────────────
export interface NewsArticle {
  title: string;
  summary: string;
  link: string;
  source: string;
  published: string;
}

export interface NewsResponse {
  articles: NewsArticle[];
  total: number;
  sources: string[];
}

export interface GeneratedDraft {
  platform: string;
  language: string;
  headline: string;
  body: string;
  hashtags: string[];
  best_slot_hint: string;
  why_this_works: string;
}

export interface GeneratePostResponse {
  program_suggestion: string;
  rationale: string;
  expected_traction: "low" | "medium" | "high" | "";
  long_form_title: string;
  long_form_article: string;
  drafts: GeneratedDraft[];
}

export interface GeneratePostRequest {
  article_title: string;
  article_source: string;
  article_text?: string;
  platforms: string[];
  languages: string[];
  tone?: string;
  program_hint?: string | null;
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
}

export interface ChatRequest {
  message: string;
  history: ChatMessage[];
  articles: NewsArticle[];
}

export interface ChatResponse {
  response: string;
}

export const api = {
  health: () => jsonFetch<{ status: string; model_loaded: boolean }>("/health"),
  modelInfo: () => jsonFetch<ModelInfo>("/model-info"),
  categories: () => jsonFetch<CategoriesResponse>("/categories"),
  score: (req: ScoreRequest) =>
    jsonFetch<ScoreResponse>("/score", {
      method: "POST",
      body: JSON.stringify(req),
    }),
  recommend: (req: ScoreRequest, topK = 5) =>
    jsonFetch<RecommendResponse>(`/recommend?top_k=${topK}`, {
      method: "POST",
      body: JSON.stringify(req),
    }),

  // AI endpoints (Phase 4.7)
  news: (source?: string) =>
    jsonFetch<NewsResponse>(source ? `/news?source=${encodeURIComponent(source)}` : "/news"),
  fetchArticleBody: (url: string) =>
    jsonFetch<{ body: string }>("/news/article", {
      method: "POST",
      body: JSON.stringify({ url }),
    }),
  generatePost: (req: GeneratePostRequest) =>
    jsonFetch<GeneratePostResponse>("/generate-post", {
      method: "POST",
      body: JSON.stringify(req),
    }),
  chat: (req: ChatRequest) =>
    jsonFetch<ChatResponse>("/chat", {
      method: "POST",
      body: JSON.stringify(req),
    }),
};
