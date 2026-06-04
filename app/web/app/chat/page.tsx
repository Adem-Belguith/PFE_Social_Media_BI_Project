"use client";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/input";
import { Markdown } from "@/components/Markdown";
import { ChartView } from "@/components/ChartView";
import { cn } from "@/lib/utils";
import { api, type ChatMessage, type NewsArticle } from "@/lib/api";

// Editorial assistant — an agentic analyst. It runs live read-only SQL over
// the analytics warehouse, draws charts, finds similar past posts and scores
// hypothetical drafts, and can also ground answers in the latest news.

const SUGGESTIONS = [
  "Show the average engagement rate by platform as a chart.",
  "Compare weekend vs weekday engagement on LinkedIn.",
  "If I post a startup interview on Instagram Tuesday 21:00, what engagement would you predict?",
  "Which 3 programs have the most viral posts?",
  "Find past posts similar to a story about Tunisian fintech funding.",
];

export default function ChatPage() {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [includeNews, setIncludeNews] = useState(true);
  const [news, setNews] = useState<NewsArticle[]>([]);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  // Pre-load news so the chat is grounded in current articles on first send.
  useEffect(() => {
    api.news().then((r) => setNews(r.articles)).catch(() => setNews([]));
  }, []);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, sending]);

  // Patch the last message (the assistant placeholder) in place.
  function patchLast(patch: Partial<ChatMessage>) {
    setMessages((cur) => {
      if (cur.length === 0) return cur;
      const next = [...cur];
      next[next.length - 1] = { ...next[next.length - 1], ...patch };
      return next;
    });
  }

  async function send(message: string) {
    if (!message.trim() || sending) return;
    setError(null);
    const history = messages.map((m) => ({ role: m.role, content: m.content }));
    // Add the user turn + an empty assistant placeholder we stream into.
    setMessages((cur) => [
      ...cur,
      { role: "user", content: message },
      { role: "assistant", content: "" },
    ]);
    setInput("");
    setSending(true);

    const req = { message, history, articles: includeNews ? news : [] };
    try {
      let acc = "";
      await api.chatStream(req, {
        onDelta: (t) => {
          acc += t;
          patchLast({ content: acc });
        },
        onMeta: (m) => patchLast({ charts: m.charts, queries: m.queries, followups: m.followups }),
      });
      if (!acc.trim()) throw new Error("empty stream");
    } catch {
      // Stream failed (SSE unsupported / transient) — fall back to /chat.
      try {
        const r = await api.chat(req);
        patchLast({ content: r.response, charts: r.charts, queries: r.queries, followups: r.followups });
      } catch (err2) {
        setMessages((cur) => cur.slice(0, -1)); // drop the empty placeholder
        setError(err2 instanceof Error ? err2.message : String(err2));
      }
    } finally {
      setSending(false);
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    send(input);
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Editorial assistant
        </h1>
        <p className="mt-1 text-muted-foreground">
          Ask anything about your programs, posting slots,
          and engagement performance &mdash; or about the latest Tunisian
          news. Every answer is grounded in real data and cites the
          specific numbers and articles it used.
        </p>
      </div>

      <div className="grid gap-6 lg:grid-cols-[1fr_280px]">
        <Card className="flex flex-col h-[calc(100vh-280px)] min-h-[480px]">
          <CardHeader className="border-b pb-3">
            <div className="flex items-center justify-between">
              <CardTitle className="text-base">Conversation</CardTitle>
              <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                <input
                  type="checkbox"
                  checked={includeNews}
                  onChange={(e) => setIncludeNews(e.target.checked)}
                  className="accent-ey-yellow"
                />
                Ground in latest news ({news.length})
              </label>
            </div>
          </CardHeader>

          <CardContent className="flex-1 overflow-y-auto py-4 space-y-4">
            {messages.length === 0 && (
              <div className="text-sm text-muted-foreground text-center py-8 space-y-3">
                <p>Start with one of these:</p>
                <div className="flex flex-col gap-2 max-w-md mx-auto">
                  {SUGGESTIONS.map((s) => (
                    <button
                      key={s}
                      onClick={() => send(s)}
                      className="text-left px-3 py-2 rounded-md border bg-ey-grey-100 hover:bg-white hover:border-ey-yellow transition-colors text-sm text-ey-black"
                    >
                      {s}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((m, i) => (
              <MessageBubble
                key={i}
                message={m}
                isLast={i === messages.length - 1}
                onFollowup={send}
              />
            ))}

            <div ref={messagesEndRef} />
          </CardContent>

          {error && (
            <div className="mx-4 mb-2 rounded border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-xs">
              {error}
            </div>
          )}

          <form onSubmit={onSubmit} className="border-t p-3 flex gap-2 items-end">
            <Textarea
              rows={2}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  send(input);
                }
              }}
              placeholder="Ask anything about your data or the news…"
              className="flex-1 resize-none"
              disabled={sending}
            />
            <Button type="submit" disabled={!input.trim() || sending}>
              {sending ? "…" : "Send"}
            </Button>
          </form>
        </Card>

        <aside className="space-y-4">
          <Card>
            <CardHeader>
              <CardTitle className="text-sm">What the assistant knows</CardTitle>
            </CardHeader>
            <CardContent className="space-y-2 text-sm">
              <div className="flex items-start gap-2">
                <div className="w-1 h-4 bg-ey-yellow mt-0.5" />
                <div>
                  <div className="font-medium text-ey-black">Live data &amp; charts</div>
                  <div className="text-xs text-muted-foreground">
                    Answers any metric question from the live analytics and
                    draws a chart when it helps
                  </div>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <div className="w-1 h-4 bg-ey-yellow mt-0.5" />
                <div>
                  <div className="font-medium text-ey-black">Predict &amp; compare</div>
                  <div className="text-xs text-muted-foreground">
                    Scores a hypothetical draft and finds similar past posts
                  </div>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <div className="w-1 h-4 bg-ey-yellow mt-0.5" />
                <div>
                  <div className="font-medium text-ey-black">Latest Tunisian news</div>
                  <div className="text-xs text-muted-foreground">
                    {news.length} live articles from 3 sources
                  </div>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <div className="w-1 h-4 bg-ey-yellow mt-0.5" />
                <div>
                  <div className="font-medium text-ey-black">Conversation memory</div>
                  <div className="text-xs text-muted-foreground">
                    The last few exchanges are kept for context
                  </div>
                </div>
              </div>
            </CardContent>
          </Card>

          {messages.length > 0 && (
            <Button variant="outline" size="sm" onClick={() => setMessages([])} className="w-full">
              Clear conversation
            </Button>
          )}
        </aside>
      </div>
    </div>
  );
}

function MessageBubble({
  message,
  isLast,
  onFollowup,
}: {
  message: ChatMessage;
  isLast: boolean;
  onFollowup: (q: string) => void;
}) {
  const isUser = message.role === "user";
  const isEmpty = !isUser && !message.content;
  const followups = !isUser && isLast ? message.followups ?? [] : [];
  return (
    <div className={cn("flex gap-3", isUser && "flex-row-reverse")}>
      <div
        className={cn(
          "w-8 h-8 rounded-full flex items-center justify-center text-xs font-bold flex-shrink-0",
          isUser ? "bg-ey-black text-white" : "bg-ey-yellow text-ey-black",
        )}
      >
        {isUser ? "U" : "AI"}
      </div>
      <div className="max-w-[78%] space-y-2">
        <div
          className={cn(
            "px-4 py-2.5 rounded-lg leading-relaxed shadow-sm",
            isUser
              ? "bg-ey-black text-white text-sm whitespace-pre-wrap"
              : "bg-white border border-ey-grey-100 text-ey-black",
          )}
        >
          {isUser ? (
            message.content
          ) : isEmpty ? (
            <div className="flex items-center gap-1 py-1">
              <span className="w-1.5 h-1.5 bg-ey-grey-300 rounded-full animate-bounce" />
              <span className="w-1.5 h-1.5 bg-ey-grey-300 rounded-full animate-bounce" style={{ animationDelay: "150ms" }} />
              <span className="w-1.5 h-1.5 bg-ey-grey-300 rounded-full animate-bounce" style={{ animationDelay: "300ms" }} />
            </div>
          ) : (
            <>
              <Markdown compact>{message.content}</Markdown>
              {message.charts?.map((c, i) => (
                <ChartView key={i} chart={c} />
              ))}
              {message.queries && message.queries.length > 0 && (
                <details className="mt-2 text-xs">
                  <summary className="cursor-pointer text-muted-foreground hover:text-ey-black select-none">
                    How I got this ({message.queries.length} quer{message.queries.length === 1 ? "y" : "ies"})
                  </summary>
                  <div className="mt-2 space-y-2">
                    {message.queries.map((q, i) => (
                      <pre
                        key={i}
                        className="overflow-x-auto rounded bg-ey-grey-100 p-2 text-[11px] leading-snug text-ey-black"
                      >
                        {q}
                      </pre>
                    ))}
                  </div>
                </details>
              )}
            </>
          )}
        </div>

        {followups.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {followups.map((q, i) => (
              <button
                key={i}
                onClick={() => onFollowup(q)}
                className="text-left text-xs px-3 py-1.5 rounded-full border border-ey-grey-300 bg-white hover:bg-ey-grey-100 hover:border-ey-yellow transition-colors text-ey-black"
              >
                {q}
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
