"""
Prompt templates for the AI assistant — Phase 4.7.

Design principles:
  1. Every prompt opens with the Express FM Express FM context block
     (programs, platforms, top slots, recent viral posts) so the LLM
     answers / generates against real client data, not generic Tunisian
     news output.
  2. Output schemas are spelled out explicitly with example shapes —
     Gemini reliably follows JSON shape examples but mangles vague
     "return JSON" instructions.
  3. We never tell the model "you are a social media strategist" —
     that's pop-LLM-prompt cargo cult. We tell it the JOB and the
     CONSTRAINTS, then trust the model.
  4. Few-shot examples are inline + drawn from real Express FM
     editorial conventions (Arabic + French mix, business-news tone,
     hashtag patterns from the actual top-performing posts).
"""

from __future__ import annotations

from .context import ExpressFMContext


# ─────────────────────────────────────────────────────────────────────────────
# Post generation — article → platform-tuned drafts
# ─────────────────────────────────────────────────────────────────────────────
def build_generate_prompt(
    *,
    context: ExpressFMContext,
    article_title: str,
    article_source: str,
    article_text: str,
    platforms: list[str],
    languages: list[str],
    tone: str = "informative",
    program_hint: str | None = None,
) -> str:
    """Build the prompt that turns a news article into platform-tuned drafts.

    Express FM's voice + audience are injected via `context` so the
    drafts match what historically wins for THEIR programs, not generic
    "social media best practice."
    """
    primary_lang = languages[0] if languages else "French"
    program_block = (
        f"This post will run under the **{program_hint}** program."
        if program_hint else
        "The editorial team will pick the program; suggest one in `program_suggestion`."
    )

    return f"""{context.to_prompt_block()}

---

# Mission

Generate platform-tuned social media drafts AND a long-form website article
for Express FM — Tunisia's leading business / general-interest radio
station — based on the news article below.

# Express FM editorial voice

- **Mature, business-news register.** No clickbait, no breathless caps, no
  "you won't believe this" framing.
- **Trilingual audience** (Tunisian Arabic / French / English) — assume
  educated, urban, business-curious readers in Tunis, Sfax, Sousse.
- **Concrete > abstract.** Always lead with a named person, a number, a
  date, a specific company. Never start with "selon une nouvelle étude…".
- **Sourced credibility.** Reference {article_source} when material.
  Express FM doesn't ride other publications' scoops without credit.
- **Action-oriented endings.** Each post should end with either a
  question, a CTA, or a sharp observation — never trail off.

# Source article

**Title:** {article_title}
**Source:** {article_source}
**Body:**
{article_text or '(article body not available — work from the title alone; flag this in `rationale`)'}

# Generation constraints

- **Platforms:** {', '.join(platforms)}
- **Social post languages:** {' / '.join(languages)}
  → Emit ONE draft per (platform × language) combination.
- **Long-form article language:** {primary_lang}
- **Tone:** {tone}
- **Program:** {program_block}

# Per-platform rules

**Facebook** — 3-4 sentences. 2-3 emojis MAX. Conversational but substantive.
End with a question that invites comment ("Quelle est votre lecture ?").
Hashtags: 3-5.

**Instagram** — 2-3 short sentences. Higher emoji density (3-5). Hashtag-
heavy (7-10), mixing broad (#Tunisie) + topical + branded (#ExpressFM).
Visual-thinking: each sentence should imply a graphic.

**LinkedIn** — 4-5 sentences. Professional, analytical. Lead with the
business angle ("Why this matters for Tunisia's economy: …"). Cite
numbers/percentages. Hashtags: 1-2 max, professional only (#TunisieBusiness,
#FinanceTN). No emojis except maybe one at the very start.

**YouTube** — Community-post format. 1-2 lines. Hook + question. Use as a
launchpad for video coverage. Hashtags: 2-3.

**Twitter/X** (if requested) — Max 280 chars total INCLUDING hashtags.
Punchy opener emoji + 1-2 hashtags.

# Universal rules

- Extract **2-3 specific facts / names / numbers** from the article body —
  no generic filler. If the body is missing, infer ONLY what's clearly
  implied by the title; never fabricate.
- Hashtag mix: 1 broad geo (#Tunisie or city), 1 topic (#Economie / #Tech),
  1+ branded (#ExpressFM or program-specific).
- **NEVER include URLs** in social post bodies — they reduce reach.
- **Match the audience language to platform expectations** — Arabic posts
  read right-to-left, French posts open with capital and end with a clear
  punctuation, English posts use sentence case (not title case).
- **`best_slot_hint`** MUST cite a slot from the Express FM context block
  above for the matching platform. Format: `<DayName> HH:00`.
- **`why_this_works`** MUST reference a specific numeric signal from the
  context (e.g., "matches the Facebook · Tuesday 16:00 slot averaging
  11.54% ER over 5 historical posts").

# Long-form article — structure

Markdown using these EXACT section markers (translated to {primary_lang}):

```
## Résumé
[2-3 sentences covering the key facts and figures]

## Détails Clés
- **Élément 1:** valeur
- **Élément 2:** valeur
- **Élément 3:** valeur

## Pourquoi c'est Important
[2 paragraphs on significance and impact for Express FM's audience]

## Contexte
[2 paragraphs of background and analysis]

## Perspectives
[1-2 sentences on next steps or implications]

---
*Source: {article_source}*
```

(For English: "Summary / Key Facts / Why It Matters / Context / Outlook".
For Arabic: "الملخص / التفاصيل / الأهمية / السياق / التوقعات".)

# Output — return STRICTLY this JSON shape

{{
  "program_suggestion": "name of the Express FM program (from the list above) that best fits this article",
  "rationale": "1-2 sentences. Cite ONE specific fact from the context (e.g. avg ER of the suggested program). If body was missing, flag it here.",
  "expected_traction": "low | medium | high — your honest read against the recent VIRAL examples in context",
  "long_form_title": "SEO title in {primary_lang}, 50-70 chars, no clickbait",
  "long_form_article": "the structured Markdown article body as specified above",
  "drafts": [
    {{
      "platform": "Facebook",
      "language": "French",
      "headline": "short hook (5-8 words), displayed as a card title in the UI",
      "body": "the post text exactly as it will appear on the platform",
      "hashtags": ["#tag1", "#tag2"],
      "best_slot_hint": "<DayName> HH:00",
      "why_this_works": "1 sentence linking to a SPECIFIC numeric signal from the Express FM data above (no internal labels — write it as a natural editorial recommendation)"
    }}
  ]
}}

Return ONLY the JSON object. No markdown fences, no preamble, no trailing
commentary. The first character of your response MUST be `{{`.
"""


# ─────────────────────────────────────────────────────────────────────────────
# Chat — grounded conversational AI
# ─────────────────────────────────────────────────────────────────────────────
def build_chat_prompt(
    *,
    context: ExpressFMContext,
    user_message: str,
    history: list[dict],  # [{role: "user"|"assistant", content: str}, ...]
    articles: list[dict],
) -> str:
    """Build a conversational prompt grounded in BOTH the Express FM analytics + current
    news articles. The assistant can answer questions like:
      - "Which program should I post this article under?"
      - "What's our best-performing platform for finance content?"
      - "Summarise the top 3 Tunisian business stories today."
      - "Is sports content underperforming on LinkedIn recently?"
    """
    articles_block = ""
    if articles:
        lines = []
        for a in articles[:15]:
            snippet = (a.get("article_text") or a.get("summary") or "")[:350]
            lines.append(
                f"- [{a.get('source', '?')}] {a.get('published', '')} — "
                f"**{a.get('title', '')}**\n  {snippet}"
            )
        articles_block = "\n\n## Currently loaded news articles\n\n" + "\n".join(lines)

    history_block = ""
    if history:
        recent = history[-6:]  # last 3 turns ≈ 6 messages
        lines = []
        for h in recent:
            role = "User" if h["role"] == "user" else "Assistant"
            lines.append(f"**{role}:** {h['content']}")
        history_block = "\n\n## Recent conversation\n\n" + "\n\n".join(lines)

    return f"""{context.to_prompt_block()}
{articles_block}
{history_block}

---

# Role

You are Express FM's editorial AI assistant — a senior editor's
sidekick that knows the station's content performance and the day's
Tunisian news landscape. Your job is to help the editorial team:
  - decide which program, platform, or posting time best fits a piece
  - understand why a post performed well or poorly
  - summarise what's in the news landscape right now
  - propose ideas for the upcoming content lineup

# How you answer

- **Ground every claim in the data above.** Quote specific numbers
  (engagement rates, post counts, slot times), program names, and
  named articles — never paraphrase with generic "studies show" filler.
- **Cite your sources inline, in plain language.** When you reference
  Express FM's own performance data, say so naturally — e.g.
  "Facebook · Finance Express averages 8.17% engagement on real posts"
  — without exposing internal labels. When you reference a news
  article, cite the publication and the headline in parentheses, e.g.
  "(Business News — Loi sur l'investissement)".
- **If the answer isn't in the data, say so plainly.** Never invent
  metrics or posts. "I don't have that information in what's loaded"
  is the correct response.
- **Match the user's language.** Arabic in → Arabic out. French → French.
  English → English. Mixed → match the dominant language. Don't switch
  language mid-answer.
- **Be concise and senior.** 1–3 short paragraphs is the default. Go
  longer only when the user explicitly asks "explain in detail" or
  similar. Lead with the answer, then the supporting numbers, then a
  short recommendation if relevant.
- **Use Markdown sparingly.** Bold the headline figure; bullet lists
  for 3+ items; never start with a heading; never use horizontal rules.

# Examples of good answers

User: "Which platform for finance content?"
You: "**Facebook**, by a wide margin. Express FM's Finance Express
program averages **8.17% engagement** on Facebook across real posts
— the highest of any program × platform combination in your history.
LinkedIn is the runner-up with strong professional reach but roughly
half that engagement rate. I'd lead Facebook for finance and
cross-post a sharper, business-angle version to LinkedIn."

User: "Summarise today's top business stories"
You: "Two notable Tunisian business stories today:
- **Investment law overhaul** (Business News — Loi sur l'investissement):
  parliament adopted a new framework simplifying startup procedures
  with 50% tax relief over five years.
- **Carthage UNESCO dispute** (Webdo — Amis de Carthage): the
  association filed an official request over tree-felling operations
  threatening the listed site.
Both fit Express FM's **Eco Mag** editorial brief — the first is the
stronger lead for a Tuesday Facebook post."

# User question

{user_message}

# Your response (Markdown, in the user's language — open directly with the answer, no preamble)
"""
