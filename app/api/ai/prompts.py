"""
Prompt templates for the AI assistant — Phase 4.7.

Design principles:
  1. Every prompt opens with the Express FM warehouse context block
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

# Task

Generate platform-tuned social media drafts AND a long-form website article
for Express FM, based on the news article below.

## Source article

**Title:** {article_title}
**Source:** {article_source}
**Body:**
{article_text or '(article body not available — work from the title alone)'}

## Constraints

- Target platforms: {', '.join(platforms)}
- Social post languages: {' / '.join(languages)}  (write each draft in EACH listed language)
- Long-form article language: {primary_lang}
- Tone: {tone}
- {program_block}

## Rules — by platform

| Platform | Length | Style |
|---|---|---|
| **Facebook**   | 3-4 sentences | 2-3 emojis, end with a question or CTA |
| **Instagram**  | 2-3 sentences | high emoji density, hashtag-heavy (5-8 tags) |
| **LinkedIn**   | 4-5 sentences | professional, business-angled, data-driven, 1-2 hashtags max |
| **YouTube**    | 1-2 lines as community-post format | engaging hook, link-friendly |

## Rules — universal

- Extract 2-3 SPECIFIC facts, names, numbers from the article — no generic filler
- Hashtags should be a mix of broad (#Tunisie, #Business) and topical (specific to the article)
- Match Express FM's editorial register: business-news, mature, no clickbait
- Reference the source publication when relevant ("via {article_source}")
- Adapt tone to platform: LinkedIn = analytical; Facebook = conversational; Instagram = energetic
- NEVER include URLs in social post bodies (they reduce reach)

## Output — return STRICTLY this JSON shape

{{
  "program_suggestion": "name of the Express FM program that best fits this article (from the list above)",
  "rationale": "1 sentence on why this article + this program work together for Express FM's audience",
  "expected_traction": "low | medium | high — your honest read based on similar past posts in the context above",
  "long_form_title": "SEO title in {primary_lang}, 50-70 chars",
  "long_form_article": "Markdown body with sections: ◆ Résumé ◆ Détails Clés ◆ Pourquoi c'est Important ◆ Contexte ◆ Perspectives (translate section names to {primary_lang} if non-French)",
  "drafts": [
    {{
      "platform": "Facebook",
      "language": "French",
      "headline": "short hook, displayed as a title in the UI",
      "body": "the post text as it will appear on the platform",
      "hashtags": ["#tag1", "#tag2"],
      "best_slot_hint": "day_of_week + hour — pulled from the top-performing slots in the context above for this platform",
      "why_this_works": "1 sentence linking back to a specific signal from the context (e.g. 'matches the FB · Friday 20:00 slot which averages 8.2% ER')"
    }}
  ]
}}

Return ONLY the JSON. No markdown fences, no preamble, no trailing commentary.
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
    """Build a conversational prompt grounded in BOTH warehouse + current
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

## Your job

You are the AI assistant for Express FM's editorial team. You have access
to (1) the Express FM warehouse context above and (2) the latest Tunisian
news articles. Answer the user's question concisely and accurately,
**grounding every claim** in either the warehouse data or one of the
articles.

Guidelines:
- Quote specific numbers when relevant ("Eco Mag avg ER is 8.17% based
  on the warehouse snapshot above").
- When asked which program/platform/slot to use, cite the matching row
  from the context.
- When asked about a news topic, reference the loaded article by source
  + title.
- If the question can't be answered from the available data, say so —
  don't invent numbers.
- Keep responses tight: 1-4 short paragraphs unless the user explicitly
  asks for depth.
- Use Markdown lists/bold sparingly for readability; no headings.
- Respond in the user's language (French / Arabic / English).

## User question

{user_message}

## Your response
"""
