"use client";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/input";
import { Markdown } from "@/components/Markdown";
import { cn } from "@/lib/utils";
import { api, type ChatMessage, type NewsArticle } from "@/lib/api";

// AI assistant — chat grounded in (1) Express FM warehouse data and
// (2) optionally the latest Tunisian news articles. Suggested questions
// help the user discover what the assistant knows.

const SUGGESTIONS = [
  "Which program gets the best engagement rate?",
  "What's the single best posting slot across all platforms?",
  "Summarise today's top 3 Tunisian business stories.",
  "Which platform should I prioritise for finance content?",
  "What kind of post recently went viral?",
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

  async function send(message: string) {
    if (!message.trim() || sending) return;
    setError(null);
    const userMsg: ChatMessage = { role: "user", content: message };
    setMessages((cur) => [...cur, userMsg]);
    setInput("");
    setSending(true);
    try {
      const r = await api.chat({
        message,
        history: messages,
        articles: includeNews ? news : [],
      });
      setMessages((cur) => [...cur, { role: "assistant", content: r.response }]);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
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
          Ask anything about Express FM&rsquo;s programs, posting slots,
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

            {messages.map((m, i) => <MessageBubble key={i} message={m} />)}

            {sending && (
              <div className="flex gap-3">
                <div className="w-8 h-8 rounded-full bg-ey-yellow flex items-center justify-center text-xs font-bold text-ey-black flex-shrink-0">
                  AI
                </div>
                <div className="flex items-center gap-1 px-3 py-2">
                  <span className="w-1.5 h-1.5 bg-ey-grey-300 rounded-full animate-bounce" />
                  <span className="w-1.5 h-1.5 bg-ey-grey-300 rounded-full animate-bounce" style={{ animationDelay: "150ms" }} />
                  <span className="w-1.5 h-1.5 bg-ey-grey-300 rounded-full animate-bounce" style={{ animationDelay: "300ms" }} />
                </div>
              </div>
            )}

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
                  <div className="font-medium text-ey-black">Express FM analytics</div>
                  <div className="text-xs text-muted-foreground">
                    Programs, platforms, best posting slots, recent
                    top-performing posts
                  </div>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <div className="w-1 h-4 bg-ey-yellow mt-0.5" />
                <div>
                  <div className="font-medium text-ey-black">Latest Tunisian news</div>
                  <div className="text-xs text-muted-foreground">
                    {news.length} live articles from 4 sources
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

function MessageBubble({ message }: { message: ChatMessage }) {
  const isUser = message.role === "user";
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
      <div
        className={cn(
          "max-w-[78%] px-4 py-2.5 rounded-lg leading-relaxed shadow-sm",
          isUser
            ? "bg-ey-black text-white text-sm whitespace-pre-wrap"
            : "bg-white border border-ey-grey-100 text-ey-black",
        )}
      >
        {isUser ? (
          message.content
        ) : (
          <Markdown compact>{message.content}</Markdown>
        )}
      </div>
    </div>
  );
}
