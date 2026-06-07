"""
Agentic data assistant — turns the chat into a genuine analyst.

Instead of only a fixed warehouse snapshot, the assistant is given a small set
of SAFE tools plus the schema and a curated metrics layer. Gemini decides when
to use a tool, observes the result, retries on error, and answers from the
result — so it can handle ANY quantitative question, draw a chart, find
semantically similar past posts, and score a hypothetical draft.

Tools (google-genai *automatic function calling* — the SDK executes the Python
function and loops until the model produces a final answer, the ReAct loop):
  * run_warehouse_query(sql)        — safe read-only SQL over the warehouse.
  * make_chart(title, type, ...)    — attach a chart the front-end renders.
  * find_similar_posts(text, k)     — semantic neighbours from the embedding corpus.
  * score_draft(text, platform, …)  — predict engagement for a hypothetical post.

The query + chart tools are built as per-request closures so each call collects
its OWN executed SQL (for the "how I got this" toggle) and charts — no shared
module state, safe under concurrency.

IMPORTANT: this module must NOT use `from __future__ import annotations`.
That stringizes the tool functions' type hints and breaks google-genai's
automatic schema extraction (it tries isinstance(<str-annotation>, type)).

Safety (defense-in-depth) on run_warehouse_query:
  * SELECT/WITH only — anything else rejected before execution.
  * single statement (no `;` chaining).
  * the connection is a dedicated read-only role when configured
    (PG_READONLY_USER), else a READ ONLY transaction on the primary.
  * a statement_timeout and a hard row cap.
"""

import datetime as dt
import logging
import random
import re
import time
from dataclasses import dataclass, field

from etl.db import get_readonly_conn

from .gemini_client import MODEL_ID, _is_retryable, client

log = logging.getLogger(__name__)

_MAX_ROWS = 50
_STATEMENT_TIMEOUT_MS = 8000
# Cap the agentic loop so one question can't burn the whole Gemini quota.
# Each tool round-trip ~= one extra Gemini call; 6 covers query→chart→answer
# with retries to spare.
_MAX_TOOL_CALLS = 6
# Block obvious write / DDL keywords as a belt-and-suspenders check; the
# read-only role / READ ONLY transaction is the real guard.
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|"
    r"copy|merge|vacuum|reindex)\b",
    re.IGNORECASE,
)


def _run_query_core(sql: str) -> tuple[str, str | None]:
    """Execute one safe read-only SELECT. Returns (text_result, executed_sql)
    where executed_sql is None when the query was rejected before running."""
    s = (sql or "").strip().rstrip(";").strip()
    if not s:
        return "ERROR: empty query.", None
    low = s.lower()
    if not (low.startswith("select") or low.startswith("with")):
        return "ERROR: only SELECT / WITH queries are allowed.", None
    if ";" in s:
        return "ERROR: only a single statement is allowed (no ';').", None
    if _FORBIDDEN.search(s):
        return "ERROR: write or DDL keywords are not allowed — SELECT only.", None

    capped = s if re.search(r"\blimit\b\s+\d+\s*$", s, re.IGNORECASE) else f"{s}\nLIMIT {_MAX_ROWS}"

    conn = get_readonly_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SET statement_timeout = {_STATEMENT_TIMEOUT_MS}")
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(capped)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        cur.close()
    except Exception as e:  # noqa: BLE001 — return the error text to the model
        conn.rollback()
        log.info(f"[data_agent] query error: {str(e)[:200]}")
        return f"ERROR running query: {str(e)[:300]}", capped
    finally:
        conn.close()

    if not rows:
        return "Query ran successfully but returned no rows.", capped
    lines = [" | ".join(cols)]
    for r in rows:
        lines.append(" | ".join("NULL" if v is None else str(v) for v in r))
    log.info(f"[data_agent] query ok — {len(rows)} row(s)")
    return "\n".join(lines), capped


def _season_now() -> str:
    m = dt.date.today().month
    return {12: "Winter", 1: "Winter", 2: "Winter",
            3: "Spring", 4: "Spring", 5: "Spring",
            6: "Summer", 7: "Summer", 8: "Summer",
            9: "Autumn", 10: "Autumn", 11: "Autumn"}[m]


# ─────────────────────────────────────────────────────────────────────────────
# Schema + metrics layer injected into the system instruction.
# ─────────────────────────────────────────────────────────────────────────────
WAREHOUSE_SCHEMA = """\
# Warehouse schema (PostgreSQL — query via run_warehouse_query)

Star schema. Facts join to dimensions on the *_id keys.

FACT  warehouse.fact_post_metrics(post_id, platform_id, program_id, date_id,
  city_id, published_hour, title, impressions, reach, video_views,
  watch_time_seconds, avg_view_duration_seconds, clicks, likes, comments,
  shares, saves, engagement_total, content_language)
  -- one row per published post; the central table for engagement questions.

DIM   warehouse.dim_platform(platform_id, platform_name)
DIM   warehouse.dim_program(program_id, program_name, category)
DIM   warehouse.dim_date(date_id, full_date, year, month, month_name, week,
  day_of_week, season, is_weekend)
DIM   warehouse.dim_city(city_id, city_name, country)
DIM   warehouse.dim_hashtag(hashtag_id, hashtag)

FACT  warehouse.fact_hashtag_performance(hashtag_id, hashtag, platform, program,
  published_date, post_count, impressions, reach, engagement_total, ...)
  -- hashtag x platform x program x date aggregates.

ML (each has model_version; for the latest only, filter
    model_version = (SELECT MAX(model_version) FROM <that table>)):
  warehouse.ml_engagement_predictions(post_id, platform, program,
    published_date, actual_engagement_rate, predicted_engagement_rate,
    predicted_lower, predicted_upper, prediction_error, split, model_version)
  warehouse.ml_performance_labels(post_id, performance_label,
    confidence_score, split, model_version)   -- label in (LOW, MEDIUM, HIGH)
  warehouse.ml_anomaly_flags(post_id, platform, program, anomaly_category,
    residual_zscore, actual_engagement, expected_engagement, model_version)
    -- anomaly_category in (NORMAL, VIRAL, UNDERPERFORMED, DATA_QUALITY)
  warehouse.ml_hashtag_performance(hashtag, total_posts, avg_engagement_rate,
    pagerank, betweenness_centrality, community_label, community_size,
    model_version)
  warehouse.ml_trend_forecast(platform, program, forecast_date,
    predicted_impressions, predicted_lower, predicted_upper, model_version)
    -- Prophet 30-day forecast grid (latest model_version only).
  warehouse.ml_model_runs(model_name, model_version, trained_at, holdout_metrics
    (JSONB), train_metrics (JSONB), params (JSONB))

Query ONLY the curated warehouse.* tables (the single source of truth). The raw
staging/ETL layer is NOT for analysis — its numbers are un-cleaned and will not
match the warehouse.
"""

METRICS_LAYER = """\
# Metric definitions (use these EXACTLY and CONSISTENTLY — never vary the formula)

All ENGAGEMENT figures come from warehouse.fact_post_metrics (observed data).
Do NOT use the ml_* prediction tables for questions about ACTUAL / observed
engagement — they hold model outputs (predicted / holdout), not ground truth.
Use ml_engagement_predictions / ml_trend_forecast ONLY when the user explicitly
asks about a prediction or forecast.

- engagement rate (ER) of a SINGLE post:
      engagement_total::float / NULLIF(reach, 0)
- AVERAGE engagement rate of ANY group (a platform, programme, day, slot, or
  the whole dataset) — ALWAYS this reach-weighted aggregate, computed in ONE
  GROUP BY directly over fact_post_metrics:
      SUM(engagement_total)::float / NULLIF(SUM(reach), 0)
  NEVER use AVG(per-post ratio), and NEVER average sub-group rates (e.g. do not
  average per-platform ERs to get a programme's ER). The SAME group must return
  the SAME number in every query, so related answers always agree.
- click-through rate (CTR) of a group:
      SUM(clicks)::float / NULLIF(SUM(impressions), 0)
- "best slot": ONE GROUP BY (platform, day_of_week, published_hour), require
      COUNT(*) >= 3, order by the aggregate ER above.
- viral / underperforming posts: warehouse.ml_anomaly_flags.anomaly_category.
- predictions / forecasts only: ml_engagement_predictions / ml_trend_forecast
  (latest model_version only).
ER is a fraction in [0,1]; multiply by 100 to present it as a percentage.
fact_post_metrics already excludes soft-deleted posts.
"""

FEW_SHOT = """\
# Worked examples (patterns to follow)

Q: How many posts went viral, by programme?
SQL: SELECT program, COUNT(*) FROM warehouse.ml_anomaly_flags
     WHERE anomaly_category = 'VIRAL'
       AND model_version = (SELECT MAX(model_version) FROM warehouse.ml_anomaly_flags)
     GROUP BY program ORDER BY 2 DESC;

Q: Average engagement rate by platform.  (reach-weighted, ONE group by)
SQL: SELECT p.platform_name,
            SUM(f.engagement_total)::float / NULLIF(SUM(f.reach), 0) AS avg_er
     FROM warehouse.fact_post_metrics f
     JOIN warehouse.dim_platform p USING (platform_id)
     GROUP BY 1 ORDER BY 2 DESC;

Q: Which programme has the highest engagement rate?  (same formula, must agree
   with that programme's "average ER" if asked separately)
SQL: SELECT pr.program_name,
            SUM(f.engagement_total)::float / NULLIF(SUM(f.reach), 0) AS avg_er
     FROM warehouse.fact_post_metrics f
     JOIN warehouse.dim_program pr USING (program_id)
     GROUP BY 1 ORDER BY 2 DESC LIMIT 1;

Q: (unsure of the exact value) How does the "Eco" show do?
SQL: SELECT DISTINCT program_name FROM warehouse.dim_program
     WHERE program_name ILIKE '%eco%';   -- find the real name first, then query it

Q: Average engagement rate over the last 30 days.  (dim_date is seeded
   2020-2030, so anchor "recent" to the latest POST date, never CURRENT_DATE)
SQL: SELECT SUM(f.engagement_total)::float / NULLIF(SUM(f.reach), 0) AS avg_er
     FROM warehouse.fact_post_metrics f
     JOIN warehouse.dim_date d USING (date_id)
     WHERE d.full_date > (
         SELECT MAX(dd.full_date)
         FROM warehouse.fact_post_metrics ff
         JOIN warehouse.dim_date dd USING (date_id)
     ) - INTERVAL '30 days';
"""

# Identifier name + type rendering for the introspected schema.
_TYPE_MAP = {
    "timestamp with time zone": "timestamptz",
    "timestamp without time zone": "timestamp",
    "double precision": "float8",
    "character varying": "varchar",
    "integer": "int",
    "bigint": "int8",
    "boolean": "bool",
}

# Categorical columns worth listing real values for, so the model uses exact
# spellings instead of guessing. Missing tables/columns are skipped silently.
_CATEGORICAL_SAMPLES = [
    ("warehouse", "dim_platform", "platform_name"),
    ("warehouse", "dim_program", "program_name"),
    ("warehouse", "dim_program", "category"),
    ("warehouse", "dim_date", "day_of_week"),
    ("warehouse", "dim_date", "season"),
    ("warehouse", "dim_city", "city_name"),
    ("warehouse", "ml_anomaly_flags", "anomaly_category"),
    ("warehouse", "ml_performance_labels", "performance_label"),
    ("warehouse", "ml_hashtag_performance", "community_label"),
]

_SCHEMA_TTL_S = 3600
_schema_cache: tuple[float, str] | None = None


def _short_type(dtype: str) -> str:
    return _TYPE_MAP.get(dtype, dtype)


def _introspect_schema_block() -> str:
    """Read the LIVE schema (every table + column in warehouse/staging) from
    information_schema, plus real distinct values for key categorical columns.
    Runs in autocommit so a single failed DISTINCT can't abort the batch."""
    conn = get_readonly_conn()
    conn.autocommit = True
    try:
        cur = conn.cursor()
        cur.execute("SET statement_timeout = 8000")
        cur.execute(
            """
            SELECT table_schema, table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'warehouse'
            ORDER BY table_schema, table_name, ordinal_position
            """
        )
        tables: dict[tuple[str, str], list[str]] = {}
        for sch, tbl, col, dtype in cur.fetchall():
            tables.setdefault((sch, tbl), []).append(f"{col} {_short_type(dtype)}")

        lines = [
            "# Live warehouse schema (auto-introspected — EVERY table below is queryable)",
            "# ML tables (names with ml_) keep every model generation; for the latest only,",
            "# filter model_version = (SELECT MAX(model_version) FROM that table).",
            "",
        ]
        for (sch, tbl), cols in tables.items():
            lines.append(f"{sch}.{tbl}({', '.join(cols)})")

        sample_lines: list[str] = []
        for sch, tbl, col in _CATEGORICAL_SAMPLES:
            try:
                cur.execute(
                    f'SELECT DISTINCT "{col}" FROM {sch}.{tbl} '
                    f'WHERE "{col}" IS NOT NULL ORDER BY 1 LIMIT 30'
                )
                vals = [str(r[0]) for r in cur.fetchall()]
                if vals:
                    sample_lines.append(f"{col}: {', '.join(vals)}")
            except Exception:  # noqa: BLE001 — missing col/table is fine
                continue
        cur.close()
    finally:
        conn.close()

    block = "\n".join(lines)
    if sample_lines:
        block += ("\n\n# Known category values (use these EXACT spellings):\n"
                  + "\n".join(sample_lines))
    return block


def _schema_block() -> str:
    """Cached live schema; falls back to the static WAREHOUSE_SCHEMA if
    introspection fails (DB hiccup) so the agent never loses its grounding."""
    global _schema_cache
    now = time.time()
    if _schema_cache and now - _schema_cache[0] < _SCHEMA_TTL_S:
        return _schema_cache[1]
    try:
        block = _introspect_schema_block()
    except Exception as e:  # noqa: BLE001
        log.warning(f"[data_agent] schema introspection failed ({e}); static fallback")
        block = WAREHOUSE_SCHEMA
    _schema_cache = (now, block)
    return block


_SYSTEM_HEADER = """\
You are the newsroom's senior data analyst assistant. You have tools to answer
ANY question about the analytics precisely:

- run_warehouse_query: run read-only SQL for any number, comparison, ranking,
  trend, or filter. EVERY table in the schema below is queryable (engagement,
  forecasts, model runs, calibration, drift, backtests, data-quality audit,
  pipeline runs — all of it). Prefer one well-formed query.
- make_chart: AFTER you have the data, call this to show a chart when a visual
  helps (rankings, trends, distributions). Pass concise labels and matching
  values. Still give a short written answer too.
- find_similar_posts: find past posts semantically similar to a piece of text
  (a draft or topic) using content embeddings.
- score_draft: predict the engagement rate of a HYPOTHETICAL/draft post for a
  given platform, program, day and hour ("what if I post X").
- explain_post: explain why ONE specific past post did well or badly (actual vs
  expected engagement, anomaly category, top SHAP drivers). Use for "why did
  post X perform like that".

Rules:
- ACCURACY IS MANDATORY — this is an analytics tool, precision matters more than
  speed. You may state a number ONLY if it came from a run_warehouse_query
  result in THIS message. If you have not yet run a query, you MUST run one
  before giving ANY figure. NEVER take numbers from the context snapshot, the
  news, earlier turns, or your own memory; NEVER estimate, infer, or "fill in" a
  value; NEVER recompute a result in your head. Copy each number from the query
  output verbatim (presented to 2 decimals). If a query genuinely cannot answer
  the question, say so plainly — do not guess. A wrong number is far worse than
  "I couldn't determine that from the data."
- CONSISTENCY: the same metric for the same group must give the same number
  every time. Use the metric definitions below EXACTLY (e.g. average ER is always
  SUM(engagement_total)/SUM(reach) over fact_post_metrics) so that, for example,
  "which programme is highest" and "programme X's average ER" agree. Do not
  invent formulas, average sub-group rates, or read observed engagement from the
  ml_* prediction tables.
- Present engagement/CTR as percentages; round to 2 decimals.
- Query ONLY the curated warehouse.* tables (the single source of truth). Never
  use the raw staging / ETL layer for analysis — its numbers are un-cleaned and
  will not match the warehouse or the dashboard.
- ML tables (names containing ml_) keep every model generation. For the latest
  model only, filter model_version = (SELECT MAX(model_version) FROM that table).
- If unsure of the EXACT spelling of a category value (a programme, city,
  hashtag, label), run SELECT DISTINCT (ILIKE) first to find it, THEN query.
- If a query errors or returns nothing, read the message and retry a corrected
  query (check the table/column names against the schema).
- If the question is genuinely ambiguous (missing platform, time range, or which
  metric is meant), ask ONE short clarifying question instead of guessing.
- Answer concisely in an editorial, plain-language voice, in the SAME LANGUAGE
  as the user's question (French / Arabic / English). Do NOT expose SQL or table
  names in your written reply (the user can reveal the SQL separately).
- AFTER your written answer, output a line containing exactly [FOLLOWUPS] then
  up to 3 short, specific follow-up questions the user could ask next (one per
  line, prefixed with "- "), in the user's language. These become buttons; do
  not refer to them in your prose."""


def _build_system() -> str:
    """Assemble the full system instruction with the LIVE schema each call
    (cached), so the agent always knows the current tables + real value names."""
    return f"{_SYSTEM_HEADER}\n\n{_schema_block()}\n\n{METRICS_LAYER}\n\n{FEW_SHOT}"


@dataclass
class AgentResult:
    text: str
    queries: list[str] = field(default_factory=list)   # executed SQL, in order
    charts: list[dict] = field(default_factory=list)    # {title, type, labels, values}
    followups: list[str] = field(default_factory=list)  # suggested next questions


_FOLLOWUP_MARKER = "[FOLLOWUPS]"


def _split_followups(text: str) -> tuple[str, list[str]]:
    """Split the model's reply into (answer, followup questions). The model is
    asked to append a `[FOLLOWUPS]` block; everything before it is the answer,
    each bullet after it is a suggested next question."""
    if _FOLLOWUP_MARKER not in text:
        return text.strip(), []
    head, _, tail = text.partition(_FOLLOWUP_MARKER)
    fups: list[str] = []
    for line in tail.splitlines():
        q = line.strip().lstrip("-•*0123456789. ").strip()
        if q:
            fups.append(q[:140])
    return head.strip(), fups[:3]


def _build_tools(queries: list[str], charts: list[dict]):
    """Build the per-request tool callables. Closures capture this request's
    `queries`/`charts` collectors so concurrent requests stay isolated."""

    def run_warehouse_query(sql: str) -> str:
        """Run a READ-ONLY SQL SELECT against the analytics warehouse and return
        the rows as text. Use for ANY quantitative question about posts,
        engagement, impressions, platforms, programmes, dates, cities, hashtags,
        forecasts, or model outputs. Write a PostgreSQL SELECT against the schema
        in the system instructions. If it errors, read the error and retry.
        Only SELECT / WITH, a single statement, at most 50 rows.

        Args:
            sql: a single PostgreSQL SELECT (or WITH ... SELECT) statement.

        Returns:
            A pipe-delimited text table (header + rows), or an "ERROR: ..." string.
        """
        result, executed = _run_query_core(sql)
        if executed:
            queries.append(executed)
        return result

    def make_chart(title: str, chart_type: str, labels: list[str], values: list[float]) -> str:
        """Attach a chart for the user to see. Call this AFTER you have the data
        (usually from run_warehouse_query) when a visual aids understanding.

        Args:
            title: short chart title, e.g. "Average ER by platform (%)".
            chart_type: one of "bar", "line", or "pie".
            labels: category labels (x-axis / slices), e.g. ["Facebook","Instagram"].
            values: the numeric value for each label, same length and order as labels.

        Returns:
            Confirmation string.
        """
        ct = (chart_type or "bar").strip().lower()
        if ct not in ("bar", "line", "pie"):
            ct = "bar"
        if not labels or not values or len(labels) != len(values):
            return "ERROR: labels and values must be non-empty and the same length."
        try:
            vals = [float(v) for v in values]
        except (TypeError, ValueError):
            return "ERROR: values must all be numbers."
        charts.append({
            "title": (title or "Chart").strip()[:120],
            "type": ct,
            "labels": [str(x)[:40] for x in labels][:24],
            "values": vals[:24],
        })
        return f"Chart '{title}' created ({ct}, {len(labels)} points)."

    def find_similar_posts(text: str, k: int = 5) -> str:
        """Find past posts whose CONTENT is semantically similar to `text`
        (a draft, headline, or topic), using sentence-embedding similarity.

        Args:
            text: the draft text / topic to match against past posts.
            k: how many neighbours to return (1-10).

        Returns:
            A text table of similar posts with their engagement rate, or a note.
        """
        try:
            from .. import similarity
            rows = similarity.find_similar(text, k=max(1, min(int(k or 5), 10)))
        except Exception as e:  # noqa: BLE001
            return f"ERROR: similarity lookup unavailable ({str(e)[:120]})."
        if not rows:
            return "No similar posts found (corpus may be unavailable)."
        out = ["similarity | platform | program | engagement_rate_% | title"]
        for r in rows:
            out.append(f"{r.similarity:.2f} | {r.platform} | {r.program} | "
                       f"{r.engagement_rate * 100:.1f} | {r.title[:80]}")
        return "\n".join(out)

    def score_draft(text: str, platform: str, program: str,
                    day_of_week: str, hour: int) -> str:
        """Predict the engagement rate of a HYPOTHETICAL/draft post.

        Args:
            text: the draft post text (headline/body).
            platform: e.g. "Facebook", "Instagram", "LinkedIn", "YouTube".
            program: a programme name (see dim_program).
            day_of_week: e.g. "Monday" ... "Sunday".
            hour: hour of day 0-23 to publish.

        Returns:
            Predicted ER with an 80% interval and the top drivers, as text.
        """
        try:
            from . import inference  # type: ignore
        except Exception:
            from app.api import inference  # type: ignore
        try:
            from ..schemas import ScoreRequest  # type: ignore
        except Exception:
            from app.api.schemas import ScoreRequest  # type: ignore

        category = "News"
        try:
            conn = get_readonly_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT category FROM warehouse.dim_program WHERE program_name = %s LIMIT 1",
                (program,),
            )
            row = cur.fetchone()
            if row and row[0]:
                category = row[0]
            cur.close()
            conn.close()
        except Exception:
            pass

        try:
            req = ScoreRequest(
                title=(text or "Draft")[:480],
                description="",
                platform=platform,
                program=program,
                category=category,
                content_language="fr",
                season=_season_now(),
                day_of_week=day_of_week,
                published_hour=int(hour),
            )
            resp = inference.score(req)
        except Exception as e:  # noqa: BLE001
            return f"ERROR scoring draft: {str(e)[:200]}"

        drivers = ", ".join(
            f"{f.feature} ({'+' if f.direction == 'positive' else '-'}{abs(f.contribution_pp):.2f}pp)"
            for f in resp.shap_top_features[:4]
        )
        return (
            f"predicted_engagement_rate_% = {resp.predicted_engagement_rate * 100:.2f}\n"
            f"80%_interval_% = [{resp.predicted_lower * 100:.2f}, {resp.predicted_upper * 100:.2f}]\n"
            f"top_drivers = {drivers or 'n/a'}\n"
            f"(platform={platform}, program={program}, {day_of_week} {int(hour):02d}:00)"
        )

    def explain_post(post_ref: str) -> str:
        """Explain why ONE specific post performed as it did: its actual vs
        expected engagement, anomaly category, and the top model feature
        drivers (SHAP). Use for "why did post X do well/badly" questions.

        Args:
            post_ref: an exact post_id, or part of the post's title to search for.

        Returns:
            A readable breakdown, or a note if no matching post is found.
        """
        import json as _json
        ref = (post_ref or "").strip()
        if not ref:
            return "ERROR: provide a post_id or a title fragment."
        conn = get_readonly_conn()
        conn.autocommit = True
        try:
            cur = conn.cursor()
            cur.execute("SET statement_timeout = 8000")
            # Resolve to a single post: exact id first, else best title match.
            cur.execute(
                """
                SELECT f.post_id, f.title, pl.platform_name, pr.program_name,
                       f.engagement_total::float / NULLIF(f.reach, 0) AS er
                FROM warehouse.fact_post_metrics f
                JOIN warehouse.dim_platform pl ON pl.platform_id = f.platform_id
                JOIN warehouse.dim_program  pr ON pr.program_id  = f.program_id
                WHERE f.post_id = %s OR f.title ILIKE %s
                ORDER BY (f.post_id = %s) DESC, f.reach DESC
                LIMIT 1
                """,
                (ref, f"%{ref}%", ref),
            )
            row = cur.fetchone()
            if not row:
                return f"No post found matching '{ref}'."
            post_id, title, platform, program, er = row

            cur.execute(
                """
                SELECT predicted_engagement_rate, actual_engagement_rate,
                       predicted_lower, predicted_upper, shap_top_features
                FROM warehouse.ml_engagement_predictions
                WHERE post_id = %s
                  AND model_version = (SELECT MAX(model_version)
                                       FROM warehouse.ml_engagement_predictions)
                """,
                (post_id,),
            )
            pred = cur.fetchone()

            cur.execute(
                """
                SELECT anomaly_category, residual_zscore,
                       actual_engagement, expected_engagement
                FROM warehouse.ml_anomaly_flags
                WHERE post_id = %s
                  AND model_version = (SELECT MAX(model_version)
                                       FROM warehouse.ml_anomaly_flags)
                """,
                (post_id,),
            )
            anom = cur.fetchone()
            cur.close()
        except Exception as e:  # noqa: BLE001
            return f"ERROR explaining post: {str(e)[:200]}"
        finally:
            conn.close()

        out = [f"post_id = {post_id}",
               f"title = {title}",
               f"platform = {platform}, program = {program}",
               f"actual_engagement_rate_% = {(er or 0) * 100:.2f}"]
        if pred:
            p_pred, p_act, p_lo, p_hi, shap_blob = pred
            out.append(f"predicted_engagement_rate_% = {(p_pred or 0) * 100:.2f} "
                       f"(80% interval [{(p_lo or 0) * 100:.2f}, {(p_hi or 0) * 100:.2f}])")
            try:
                blob = shap_blob if isinstance(shap_blob, dict) else _json.loads(shap_blob or "{}")
                feats = blob.get("top_features", [])[:5]
                if feats:
                    drivers = "; ".join(
                        f"{f.get('name')} (shap {f.get('shap', 0):+.3f})" for f in feats
                    )
                    out.append(f"top_drivers = {drivers}")
            except Exception:  # noqa: BLE001
                pass
        if anom:
            cat, z, a_act, a_exp = anom
            out.append(f"anomaly_category = {cat} (z-score {z:.2f}; "
                       f"expected_% {(a_exp or 0) * 100:.2f} vs actual_% {(a_act or 0) * 100:.2f})")
        return "\n".join(out)

    return [run_warehouse_query, make_chart, find_similar_posts, score_draft, explain_post]


def _generate_with_tools(contents: str, system_instruction: str, tools: list,
                         *, temperature: float) -> str:
    """One agentic generation with automatic function calling + retry on
    transient Gemini errors (mirrors gemini_client.generate)."""
    from google.genai import types

    cfg = types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=temperature,
        tools=tools,  # google-genai auto-executes + loops
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            maximum_remote_calls=_MAX_TOOL_CALLS,
        ),
    )
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = client().models.generate_content(
                model=MODEL_ID, contents=contents, config=cfg
            )
            return (resp.text or "").strip()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == 2 or not _is_retryable(exc):
                raise
            delay = 1.5 * (2 ** attempt) * (1 + random.random() * 0.5)
            log.warning(f"[data_agent] transient error, retrying in {delay:.1f}s: {str(exc)[:120]}")
            time.sleep(delay)
    raise last_exc  # type: ignore[misc]


def answer(*, context_block: str, user_message: str, history: list[dict],
           articles: list[dict], temperature: float = 0.0) -> AgentResult:
    """Answer a chat message as a data analyst with live warehouse access.

    `context_block` is the cached snapshot (context.to_prompt_block()); it
    primes the model so simple questions need no tool call, while the tools
    cover everything else. Returns the text plus any SQL run and charts drawn.
    """
    queries: list[str] = []
    charts: list[dict] = []
    tools = _build_tools(queries, charts)

    parts: list[str] = [context_block]

    if articles:
        lines = []
        for a in articles[:15]:
            snippet = (a.get("article_text") or a.get("summary") or "")[:300]
            lines.append(f"- [{a.get('source', '?')}] {a.get('title', '')}\n  {snippet}")
        parts.append("## Currently loaded news articles\n\n" + "\n".join(lines))

    if history:
        lines = []
        for h in history[-6:]:
            role = "User" if h.get("role") == "user" else "Assistant"
            lines.append(f"**{role}:** {h.get('content', '')}")
        parts.append("## Recent conversation\n\n" + "\n\n".join(lines))

    parts.append(f"## User question\n\n{user_message}")
    contents = "\n\n".join(p for p in parts if p)

    raw = _generate_with_tools(contents, _build_system(), tools, temperature=temperature)
    text, followups = _split_followups(raw)
    return AgentResult(text=text, queries=queries, charts=charts, followups=followups)


def _stream_with_tools(contents: str, system_instruction: str, tools: list,
                       *, temperature: float):
    """Stream the final answer text chunk-by-chunk while still running the
    automatic function-calling tool loop. Yields text deltas."""
    from google.genai import types

    cfg = types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=temperature,
        tools=tools,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            maximum_remote_calls=_MAX_TOOL_CALLS,
        ),
    )
    stream = client().models.generate_content_stream(
        model=MODEL_ID, contents=contents, config=cfg
    )
    for chunk in stream:
        t = getattr(chunk, "text", None)
        if t:
            yield t


def answer_stream(*, context_block: str, user_message: str, history: list[dict],
                  articles: list[dict], temperature: float = 0.0):
    """Streaming variant of answer(). Yields dict events:
        {"type": "delta", "text": ...}  — incremental answer text
        {"type": "meta",  "queries": [...], "charts": [...], "followups": [...]}
    The [FOLLOWUPS] tail is withheld from the streamed text and delivered in the
    final meta event so it never flashes in the UI."""
    queries: list[str] = []
    charts: list[dict] = []
    tools = _build_tools(queries, charts)

    parts: list[str] = [context_block]
    if articles:
        lines = []
        for a in articles[:15]:
            snippet = (a.get("article_text") or a.get("summary") or "")[:300]
            lines.append(f"- [{a.get('source', '?')}] {a.get('title', '')}\n  {snippet}")
        parts.append("## Currently loaded news articles\n\n" + "\n".join(lines))
    if history:
        lines = []
        for h in history[-6:]:
            role = "User" if h.get("role") == "user" else "Assistant"
            lines.append(f"**{role}:** {h.get('content', '')}")
        parts.append("## Recent conversation\n\n" + "\n\n".join(lines))
    parts.append(f"## User question\n\n{user_message}")
    contents = "\n\n".join(p for p in parts if p)

    full = ""
    emitted = ""
    hold = len(_FOLLOWUP_MARKER)
    for chunk in _stream_with_tools(contents, _build_system(), tools, temperature=temperature):
        full += chunk
        answer_part = full.split(_FOLLOWUP_MARKER)[0]
        # If the marker hasn't appeared yet, withhold a trailing slice that
        # could be the start of it, so "[FOLLOWUPS]" never leaks mid-stream.
        safe = answer_part if _FOLLOWUP_MARKER in full else answer_part[:-hold] if len(answer_part) > hold else ""
        if len(safe) > len(emitted):
            delta = safe[len(emitted):]
            emitted = safe
            yield {"type": "delta", "text": delta}

    answer_text, followups = _split_followups(full)
    if len(answer_text) > len(emitted):
        yield {"type": "delta", "text": answer_text[len(emitted):]}
    yield {"type": "meta", "queries": queries, "charts": charts, "followups": followups}
