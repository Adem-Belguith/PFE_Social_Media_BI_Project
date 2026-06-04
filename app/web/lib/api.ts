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

export interface SimilarPost {
  post_id: string;
  title: string;
  platform: string;
  program: string;
  engagement_rate: number;
  similarity: number;
}

export interface ScoreResponse {
  predicted_engagement_rate: number;
  predicted_lower: number;
  predicted_upper: number;
  conformal_alpha: number;
  shap_top_features: ShapFeature[];
  cohort: CohortReference;
  similar_posts: SimilarPost[];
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
    // Send + accept the session cookie cross-origin (web:3000 → api:8001).
    // FastAPI's CORS middleware is configured with allow_credentials=true
    // and explicit origins (not "*") so this is safe.
    credentials: "include",
    ...init,
  });
  if (!r.ok) {
    let detail = await r.text();
    try { detail = JSON.parse(detail).detail ?? detail; } catch { /* keep text */ }
    const err = new Error(`${r.status} ${r.statusText}: ${detail}`) as Error & { status: number };
    err.status = r.status;
    throw err;
  }
  return r.json() as Promise<T>;
}

// ── Auth types ────────────────────────────────────────────────────────────
export interface AuthUser {
  id: number;
  email: string;
  role: "user" | "admin";
  status: "pending" | "approved" | "rejected";
}

export interface AuthConfig {
  captcha_enabled: boolean;
  captcha_provider: "hcaptcha" | null;
  captcha_site_key: string;
  email_verification_enabled: boolean;
}

export interface PendingUser {
  id: number;
  email: string;
  created_at: string;
}

export interface AdminUser {
  id: number;
  email: string;
  role: "user" | "admin";
  status: "pending" | "approved" | "rejected" | "blocked";
  email_verified: boolean;
  created_at: string;
  last_login_at: string | null;
  approved_at: string | null;
}

export interface SignupResponse {
  id: number;
  email: string;
  status: string;
  verification_required: boolean;
  message: string;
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
  similar_posts: SimilarPost[];
  cohort: CohortReference | null;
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

export interface ChartSpec {
  title: string;
  type: "bar" | "line" | "pie";
  labels: string[];
  values: number[];
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  // Present only on assistant messages produced by the data agent.
  charts?: ChartSpec[];
  queries?: string[];
  followups?: string[];
}

export interface ChatRequest {
  message: string;
  history: ChatMessage[];
  articles: NewsArticle[];
}

export interface ChatResponse {
  response: string;
  queries?: string[];
  charts?: ChartSpec[];
  followups?: string[];
}

export interface ChatStreamMeta {
  queries?: string[];
  charts?: ChartSpec[];
  followups?: string[];
}

export interface ChatStreamHandlers {
  onDelta: (text: string) => void;
  onMeta: (meta: ChatStreamMeta) => void;
  signal?: AbortSignal;
}

export const api = {
  // ── Auth ────────────────────────────────────────────────────────────────
  authConfig: () => jsonFetch<AuthConfig>("/auth/config"),
  me: () => jsonFetch<AuthUser>("/auth/me"),
  signup: (email: string, password: string, captchaToken?: string) =>
    jsonFetch<SignupResponse>("/auth/signup", {
      method: "POST",
      body: JSON.stringify({ email, password, captcha_token: captchaToken || null }),
    }),
  verifyEmail: (email: string, code: string) =>
    jsonFetch<{ ok: boolean; message: string }>("/auth/verify-email", {
      method: "POST",
      body: JSON.stringify({ email, code }),
    }),
  resendVerification: (email: string) =>
    jsonFetch<{ ok: boolean; message: string }>("/auth/resend-verification", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  login: (email: string, password: string, captchaToken?: string) =>
    jsonFetch<AuthUser>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password, captcha_token: captchaToken || null }),
    }),
  logout: () => jsonFetch<{ ok: boolean }>("/auth/logout", { method: "POST" }),
  forgotPassword: (email: string) =>
    jsonFetch<{ ok: boolean; message: string }>("/auth/forgot-password", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  resetPassword: (token: string, password: string) =>
    jsonFetch<{ ok: boolean; message: string }>("/auth/reset-password", {
      method: "POST",
      body: JSON.stringify({ token, password }),
    }),
  adminPending: () => jsonFetch<PendingUser[]>("/auth/admin/pending"),
  adminUsers: () => jsonFetch<AdminUser[]>("/auth/admin/users"),
  adminApprove: (userId: number) =>
    jsonFetch<{ ok: boolean }>(`/auth/admin/approve/${userId}`, { method: "POST" }),
  adminReject: (userId: number) =>
    jsonFetch<{ ok: boolean }>(`/auth/admin/reject/${userId}`, { method: "POST" }),
  adminBlock: (userId: number) =>
    jsonFetch<{ ok: boolean }>(`/auth/admin/block/${userId}`, { method: "POST" }),
  adminUnblock: (userId: number) =>
    jsonFetch<{ ok: boolean }>(`/auth/admin/unblock/${userId}`, { method: "POST" }),
  adminDeleteUser: (userId: number) =>
    jsonFetch<{ ok: boolean }>(`/auth/admin/user/${userId}`, { method: "DELETE" }),

  // ── Product ─────────────────────────────────────────────────────────────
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

  // Streaming chat (SSE). Calls onDelta as text arrives, onMeta at the end.
  // Throws on transport/stream error so the caller can fall back to chat().
  chatStream: async (req: ChatRequest, h: ChatStreamHandlers): Promise<void> => {
    const res = await fetch(`${API_URL}/chat/stream`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(req),
      signal: h.signal,
    });
    if (!res.ok || !res.body) throw new Error(`stream failed (${res.status})`);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const frames = buf.split("\n\n");
      buf = frames.pop() ?? "";
      for (const frame of frames) {
        const line = frame.split("\n").find((l) => l.startsWith("data:"));
        if (!line) continue;
        const payload = line.slice(5).trim();
        if (!payload) continue;
        const evt = JSON.parse(payload) as
          | { type: "delta"; text: string }
          | ({ type: "meta" } & ChatStreamMeta)
          | { type: "error"; detail: string };
        if (evt.type === "delta") h.onDelta(evt.text);
        else if (evt.type === "meta") h.onMeta(evt);
        else if (evt.type === "error") throw new Error(evt.detail || "stream error");
      }
    }
  },
};
