# BI / ETL Pipeline — Code Walkthrough

Data flow: **platform JSON/CSV → `staging` schema → `warehouse` star schema → Power BI**.
Runs standalone via [run_pipeline.py](../run_pipeline.py) or in production via the [Airflow DAG](../dags/express_fm_etl_dag.py). Both call the same `etl/*.run()` functions.

```
extract_and_load  →  transform  →  (ml_predictions)  →  quality_gate  →  notify
   (CDC upsert)      (star schema)                       (assertions)
```

Every code excerpt below is copied from the real source; the heading links to the file.

---

## Stage 0 — Shared connection helper — [etl/db.py](../etl/db.py)

The **only** place `psycopg2.connect` is allowed. Every module gets its connection here so credentials come from one env-driven place ([config/settings.py](../config/settings.py) → `pg_kwargs()`), and batch inserts go through one `execute_values` helper.

**Role:** single DB entry point → no scattered connection strings, consistent tuning surface.

---

## Stage 1 — Data Quality — [etl/data_quality.py](../etl/data_quality.py)

A **9-pass cleaning engine** that returns `(clean_records, QualityReport)`. Every mutation becomes an auditable `AuditEntry` carrying a severity.

### 1a. The audit record — nothing changes silently

```python
@dataclass
class AuditEntry:
    post_id:   str
    pass_name: str
    field:     str
    old_value: Any
    new_value: Any
    action:    str           # FIXED | CAPPED | DROPPED | FLAGGED | RECOMPUTED
    severity:  str = "INFO"  # INFO | WARN | ERROR
```

`DROPPED` defaults to `ERROR` (data loss), `CAPPED`/`FLAGGED` to `WARN`, benign fixes to `INFO`. The downstream quality gate then **fails only on ERROR**, so informational flags don't block the warehouse.

### 1b. The pass orchestrator — `clean_and_validate()`

Per-record passes run first, then dataset-level passes:

```python
r = pass_schema_fix(r, report)          # 'id' → 'post_id'
if r is None: continue
r = pass_required_fields(r, report)     # drop rows missing critical fields
if r is None: continue
r = pass_type_coercion(r, report)       # cast metrics to correct types
r = pass_range_clamp(r, report)         # clamp to physically-possible ranges
r = pass_logical_checks(r, report)      # reach≤impressions, recompute engagement_total
r = pass_string_normalisation(r, report)
r = pass_hashtag_cleaning(r, report)
r = pass_er_recalculation(r, report)    # writes er_by_reach, er_by_impressions, ctr_computed
stage1.append(r)
# ── Dataset-level pass ──
stage2 = pass_outlier_detection(stage1, report)
```

**Role:** every pass is an individually testable function; thresholds live in `config/settings.py`, never hard-coded in the engine.

### 1c. Per-platform outlier fences (the defensible detail)

Outliers are computed **per platform** with interpolated quartiles, so a 4-hour YouTube watch-time doesn't move the LinkedIn fence:

```python
by_platform: dict[str, list[dict]] = defaultdict(list)
for r in records:
    by_platform[r.get("platform", "UNKNOWN")].append(r)

for platform, platform_records in by_platform.items():
    for metric in OUTLIER_METRICS:
        vals = [r["metrics"].get(metric, 0) for r in platform_records]
        fences = _compute_fences(vals)          # IQR × multiplier
        ...
        is_outlier = val > upper_fence or (lower_fence > 0 and val < lower_fence)
        if OUTLIER_ACTION == "cap":
            capped = min(val, upper_fence) if val > upper_fence else max(val, lower_fence)
            report.record(pid, "outlier_detection", metric, val, capped, "CAPPED")
```

**KPI ownership note:** the engine only persists physical metrics (raw counts) + the 3 recomputed rates. Higher-level KPIs (`reach_rate`, `content_score`, …) live in **Power BI DAX**, not Python — by design.

### 1d. Source-boundary validation — [etl/schemas.py](../etl/schemas.py)

Pydantic models (`RawPost`, `RawEnvelope`) validate the JSON envelope **before** the engine runs, so a malformed file fails loud (with file + post_id) instead of dropping rows silently mid-pipeline.

---

## Stage 2 — Extract & Load — [etl/extract_load.py](../etl/extract_load.py)

**True incremental CDC**, not truncate-reload.

### 2a. Row fingerprint = change detection

```python
def _row_hash(row: dict) -> str:
    """MD5 of the metric fields — changes if any raw metric is updated."""
    metric_keys = ["impressions","reach","likes","comments","shares","saves",
                   "clicks","video_views","watch_time_seconds",
                   "avg_view_duration_seconds","engagement_total"]
    payload = "|".join(str(row.get(k, "")) for k in metric_keys)
    return hashlib.md5(payload.encode(), usedforsecurity=False).hexdigest()
```

### 2b. NEW / UPDATED / DELETED classification

```python
for row in rows:
    if pid not in existing:
        stats.new += 1
        change_log_rows.append((run_id, pid, "NEW", None, new_hash))
    elif existing[pid]["hash"] != new_hash or existing[pid]["deleted"]:
        stats.updated += 1
        change_log_rows.append((run_id, pid, "UPDATED", existing[pid]["hash"], new_hash))

# Soft-delete posts that disappeared from the source (scan ALL active posts, not just the batch)
deleted_ids = [pid for pid in active_in_db if pid not in incoming_set]
if deleted_ids:
    cur.execute("UPDATE staging.raw_posts SET is_deleted = TRUE, last_seen_at = NOW() "
                "WHERE post_id = ANY(%s)", (deleted_ids,))
```

### 2c. The upsert — `INSERT … ON CONFLICT DO UPDATE`

```python
psycopg2.extras.execute_values(
    cur,
    f"INSERT INTO staging.raw_posts ({col_list}) VALUES %s "
    f"ON CONFLICT (post_id) DO UPDATE SET {update_clause}",
    values,
    page_size=500,
)
```

**Role:** posts are upserted (never wiped), disappeared posts are soft-deleted, and every run writes to `staging.post_change_log` + `staging.pipeline_runs` + `staging.quality_audit_log`. This is what makes the pipeline **auditable and re-runnable** — you can always answer "what changed on this run?".

Timezone handling: naive timestamps → treated as Africa/Tunis (UTC+1); aware UTC → converted to local before deriving `published_hour`/`day_of_week`; `published_at` stored as UTC.

---

## Stage 3 — Transform to Star Schema — [etl/transform.py](../etl/transform.py)

`staging` → `warehouse` (schema **v4**):

```
Dimensions: dim_platform, dim_program, dim_date, dim_city, dim_hashtag
Facts:      fact_post_metrics, fact_hashtag_performance
```

### 3a. Fact load = incremental upsert with dimension joins

```sql
INSERT INTO warehouse.fact_post_metrics (
    post_id, platform_id, program_id, date_id, city_id, published_hour, title,
    impressions, reach, ..., engagement_total, quality_flags, content_language, ...)
SELECT
    p.post_id, pl.platform_id, pr.program_id,
    TO_CHAR(p.published_date, 'YYYYMMDD')::INTEGER,     -- date_id
    c.city_id, p.published_hour, p.title, p.impressions, p.reach, ...
FROM staging.raw_posts p
JOIN warehouse.dim_platform pl ON pl.platform_name = p.platform
JOIN warehouse.dim_program  pr ON pr.program_name  = p.program
JOIN warehouse.dim_city      c ON c.city_name = COALESCE(NULLIF(p.top_city, ''), 'Unknown')
WHERE p.is_deleted = FALSE
ON CONFLICT (post_id) DO UPDATE SET
    impressions = EXCLUDED.impressions, ..., updated_at = NOW()
```

Soft-deleted staging rows are propagated with a matching `DELETE FROM warehouse.fact_post_metrics`. `dim_hashtag` + `fact_hashtag_performance` (grain: hashtag × platform × program × date) replaced the old `bridge_post_hashtag` anti-pattern so Power BI relationships are clean.

**Role:** the star schema is the **contract with Power BI** — relationships + DAX measures depend on these keys. Changing a fact/dim key breaks `DashboardPFE.pbix`, so the schema "v" comment is bumped on change.

---

## Stage 4 — Quality Gate — [etl/quality_gate.py](../etl/quality_gate.py)

Single source of truth for assertions. `WAREHOUSE_ASSERTIONS` run **inside** `transform.run()` (raise → halt before ML); `ML_OUTPUT_ASSERTIONS` run **after** ML in the DAG.

```python
WAREHOUSE_ASSERTIONS: list[tuple[str, str]] = [
    ("No reach > impressions in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE reach > impressions"),
    ("No null platform_id in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE platform_id IS NULL"),
    ("Fact count matches active staging",
     """SELECT ABS(
            (SELECT COUNT(*) FROM warehouse.fact_post_metrics)
          - (SELECT COUNT(*) FROM staging.raw_posts WHERE is_deleted = FALSE))"""),
    ("No orphan hashtag_id in fact_hashtag_performance", "... LEFT JOIN dim_hashtag ..."),
]
```

Each SQL returns `0 = pass`, `>0 = violation count`. **Role:** adding a check = editing one file; never inline SQL assertions in the DAG or transform module.

---

## Power BI layer (`DashboardPFE.pbix`)

Import mode (survives a Docker hiccup). Power Query filters every `ml_*` table to `model_version = List.Max(...)` so new runs auto-appear. All higher-level KPIs are **DAX measures** (documented in [docs/POWERBI_DAX_MEASURES.md](POWERBI_DAX_MEASURES.md)). 6 pages: Overview, Platform Intelligence, Programs & Content, Audience & Hashtags, Timing Intelligence, ML Insights.

---

## One-line summary of each critical BI file

| File | Role |
|---|---|
| [etl/db.py](../etl/db.py) | Only place `psycopg2.connect` lives; `get_conn` + `execute_values` |
| [config/settings.py](../config/settings.py) | Single env-driven tuning surface (thresholds, ranges, dedup strategy) |
| [etl/schemas.py](../etl/schemas.py) | Pydantic source-boundary validation before cleaning |
| [etl/data_quality.py](../etl/data_quality.py) | 9-pass cleaning engine + audit trail |
| [etl/extract_load.py](../etl/extract_load.py) | Incremental CDC upsert + soft delete + change log |
| [etl/transform.py](../etl/transform.py) | staging → warehouse star schema (v4) |
| [etl/quality_gate.py](../etl/quality_gate.py) | Centralised assertions (warehouse + ML output) |
| [scripts/init_db.py](../scripts/init_db.py) | Idempotent schema owner (staging + warehouse + ML + migrations) |
| [run_pipeline.py](../run_pipeline.py) / [dags/express_fm_etl_dag.py](../dags/express_fm_etl_dag.py) | Dev runner / production orchestrator |
