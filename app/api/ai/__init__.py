"""
AI assistant module — Gemini-powered content studio + news intelligence
for Express FM (Phase 4.7).

Endpoints exposed via app/api/main.py:
  GET  /news               — RSS aggregation from Tunisian sources
  POST /news/article       — full-content fetch for one article
  POST /generate-post      — generate platform-tuned drafts from an article
  POST /chat               — conversational AI grounded in warehouse data

The "smart" prompting comes from `context.py` which pulls Express FM's
own warehouse data (top programs, best slots, recent viral patterns,
audience composition) and injects it into every Gemini call so drafts
match Express FM's actual editorial voice and audience behaviour, not
generic news-suggester output.
"""
