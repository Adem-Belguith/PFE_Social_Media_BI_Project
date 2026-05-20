# Power BI — DAX Measures & Setup

Working notes for [DashboardPFE.pbix](../DashboardPFE.pbix) — refresh for Phase 3a/3b ML outputs.

Table naming convention (Power BI import-mode default): `'warehouse <table_name>'`.
If your model uses a different prefix, Find & Replace once at the top of each section.

Connection: PostgreSQL · `localhost:5433` · database `expressfm` · schema `warehouse`.

---

## Setup — Power Query filters (one-time)

### Why

ML tables use composite `(post_id, model_version)` PKs and **accumulate** every model generation by design (per CLAUDE.md, for backtesting + audit). To keep the report clean, filter each ML table to its latest version at the data-load layer. `List.Max(...)` recalculates on every refresh, so a new pipeline run is picked up automatically — zero manual selection.

### What to filter

✅ Filter to latest version:
- `ml_anomaly_flags`
- `ml_engagement_predictions`
- `ml_performance_labels`
- `ml_calibration`
- `ml_trend_forecast`
- `ml_hashtag_performance`
- `features_post` (column is `feature_set_version`, not `model_version`)

❌ Do NOT filter — these need full history for "model improvement over time" visuals:
- `ml_model_runs`
- `ml_backtest_summary`
- `ml_backtest_posts`
- `ml_drift_log`

### M code template

In Power Query Editor → click table → Home → Advanced Editor → replace contents:

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_<TABLE> = Source{[Schema="warehouse",Item="<TABLE>"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_<TABLE>, each [model_version] = List.Max(warehouse_<TABLE>[model_version]))
in
    #"Latest Only"
```

Replace `<TABLE>` with the table name. For `features_post`, swap `model_version` → `feature_set_version`.

### Concrete blocks (copy/paste)

**ml_anomaly_flags**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_ml_anomaly_flags = Source{[Schema="warehouse",Item="ml_anomaly_flags"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_anomaly_flags, each [model_version] = List.Max(warehouse_ml_anomaly_flags[model_version]))
in
    #"Latest Only"
```

**ml_engagement_predictions**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_ml_engagement_predictions = Source{[Schema="warehouse",Item="ml_engagement_predictions"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_engagement_predictions, each [model_version] = List.Max(warehouse_ml_engagement_predictions[model_version]))
in
    #"Latest Only"
```

**ml_performance_labels**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_ml_performance_labels = Source{[Schema="warehouse",Item="ml_performance_labels"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_performance_labels, each [model_version] = List.Max(warehouse_ml_performance_labels[model_version]))
in
    #"Latest Only"
```

**ml_calibration**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_ml_calibration = Source{[Schema="warehouse",Item="ml_calibration"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_calibration, each [model_version] = List.Max(warehouse_ml_calibration[model_version]))
in
    #"Latest Only"
```

**ml_trend_forecast**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_ml_trend_forecast = Source{[Schema="warehouse",Item="ml_trend_forecast"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_trend_forecast, each [model_version] = List.Max(warehouse_ml_trend_forecast[model_version]))
in
    #"Latest Only"
```

**ml_hashtag_performance**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_ml_hashtag_performance = Source{[Schema="warehouse",Item="ml_hashtag_performance"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_hashtag_performance, each [model_version] = List.Max(warehouse_ml_hashtag_performance[model_version]))
in
    #"Latest Only"
```

**features_post** (note: `feature_set_version`, not `model_version`)

```m
let
    Source = PostgreSQL.Database("localhost:5433", "expressfm"),
    warehouse_features_post = Source{[Schema="warehouse",Item="features_post"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_features_post, each [feature_set_version] = List.Max(warehouse_features_post[feature_set_version]))
in
    #"Latest Only"
```

### Relationships to add in Model view

| From (many side) | To (one side) | Type |
|---|---|---|
| `ml_engagement_predictions[post_id]` | `fact_post_metrics[post_id]` | Many-to-one, single |
| `ml_performance_labels[post_id]` | `fact_post_metrics[post_id]` | Many-to-one, single |
| `ml_anomaly_flags[post_id]` | `fact_post_metrics[post_id]` | Many-to-one, single |
| `ml_hashtag_performance[hashtag_id]` | `dim_hashtag[hashtag_id]` | Many-to-one, single |

---

## Page 1 — Overview

### Header subtitle

```DAX
Report Subtitle =
VAR _platforms = COUNTROWS ( ALL ( 'warehouse dim_platform' ) )
VAR _posts     = COUNTROWS ( ALL ( 'warehouse fact_post_metrics' ) )
VAR _min_date  = MINX ( ALL ( 'warehouse fact_post_metrics' ), RELATED ( 'warehouse dim_date'[full_date] ) )
VAR _max_date  = MAXX ( ALL ( 'warehouse fact_post_metrics' ), RELATED ( 'warehouse dim_date'[full_date] ) )
RETURN
    FORMAT ( _min_date, "MMM YYYY" ) & " – " & FORMAT ( _max_date, "MMM YYYY" )
        & " | " & _platforms & " Platforms"
        & " | " & FORMAT ( _posts, "#,0" ) & " Posts"
```

### Volume KPIs

```DAX
Total Posts =
COUNTROWS ( 'warehouse fact_post_metrics' )

Total Impressions =
SUM ( 'warehouse fact_post_metrics'[impressions] )

Total Reach =
SUM ( 'warehouse fact_post_metrics'[reach] )

Total Engagements =
SUM ( 'warehouse fact_post_metrics'[engagement_total] )

Total Watch Hours =
DIVIDE (
    SUM ( 'warehouse fact_post_metrics'[watch_time_seconds] ),
    3600
)
```

### Engagement rate (aggregate — methodologically honest)

```DAX
Avg ER by Reach % =
DIVIDE (
    [Total Engagements],
    SUM ( 'warehouse fact_post_metrics'[reach] )
) * 100
```

### ML helper measures (used by Overview cards + other pages)

```DAX
Latest Engagement Model Version =
CALCULATE (
    MAX ( 'warehouse ml_engagement_predictions'[model_version] ),
    ALL ( 'warehouse ml_engagement_predictions' )
)

Latest Anomaly Model Version =
CALCULATE (
    MAX ( 'warehouse ml_anomaly_flags'[model_version] ),
    ALL ( 'warehouse ml_anomaly_flags' )
)
```

### ML teaser cards (Overview top row)

```DAX
-- Display: "19 May" (compact — matches the width of numeric KPI cards).
-- The model_version column stores values like "v20260519_095512" (YYYYMMDD_HHMMSS)
-- so we strip the leading "v" before parsing the date portion.
ML Model =
VAR _ver = [Latest Engagement Model Version]
VAR _stripped = IF ( LEFT ( _ver, 1 ) = "v", MID ( _ver, 2, 99 ), _ver )
VAR _datepart = LEFT ( _stripped, 8 )
RETURN
    IFERROR (
        FORMAT (
            DATE (
                VALUE ( MID ( _datepart, 1, 4 ) ),
                VALUE ( MID ( _datepart, 5, 2 ) ),
                VALUE ( MID ( _datepart, 7, 2 ) )
            ),
            "DD MMM"
        ),
        _ver
    )

Viral Detected =
VAR _latest = [Latest Anomaly Model Version]
RETURN
CALCULATE (
    COUNTROWS ( 'warehouse ml_anomaly_flags' ),
    'warehouse ml_anomaly_flags'[anomaly_category] = "VIRAL",
    'warehouse ml_anomaly_flags'[model_version] = _latest
)

Underperformers =
VAR _latest = [Latest Anomaly Model Version]
RETURN
CALCULATE (
    COUNTROWS ( 'warehouse ml_anomaly_flags' ),
    'warehouse ml_anomaly_flags'[anomaly_category] = "UNDERPERFORMED",
    'warehouse ml_anomaly_flags'[model_version] = _latest
)
```

### Top Viral Posts table measures

```DAX
-- VIRAL posts table: actual vs expected engagement and how many σ above expected.
-- Power Query already filters ml_anomaly_flags to the latest version, but these
-- measures keep the explicit filter as a belt-and-braces guard if anyone removes
-- the Power Query step later.

Actual ER % =
VAR _latest = [Latest Anomaly Model Version]
RETURN
CALCULATE (
    AVERAGE ( 'warehouse ml_anomaly_flags'[actual_engagement] ) * 100,
    'warehouse ml_anomaly_flags'[model_version] = _latest
)

Expected ER % =
VAR _latest = [Latest Anomaly Model Version]
RETURN
CALCULATE (
    AVERAGE ( 'warehouse ml_anomaly_flags'[expected_engagement] ) * 100,
    'warehouse ml_anomaly_flags'[model_version] = _latest
)

Anomaly Z-Score =
VAR _latest = [Latest Anomaly Model Version]
RETURN
CALCULATE (
    AVERAGE ( 'warehouse ml_anomaly_flags'[residual_zscore] ),
    'warehouse ml_anomaly_flags'[model_version] = _latest
)
```

### Overview layout

| Row | Content |
|---|---|
| 1 | EY logo + "Social Intelligence" title + `[Report Subtitle]` |
| 2 | 6 KPI cards: `Total Posts`, `Total Engagements`, `Avg ER by Reach %`, `ML Model`, `Viral Detected`, `Underperformers` |
| 3 | Monthly Impressions (column) · Engagement Rate (line) · Engagement Mix (donut) |
| 4 | Reach by Month/Platform (bar) · Top 5 Viral Posts (table) |

**Top 5 Viral Posts table config:**
- Visual: Table
- Columns: `post_id`, `title`, `platform_name`, `[Actual ER %]`, `[Expected ER %]`, `[Anomaly Z-Score]`
- Visual-level filter: `'warehouse ml_anomaly_flags'[anomaly_category]` = `"VIRAL"`
- Top N filter on `post_id`: Top 5 by `[Anomaly Z-Score]` descending
- Title: "Top 5 Viral Posts (Latest Model)"

---

## ETL fix (companion to the dashboard)

The original `engagement_total` column in `warehouse.fact_post_metrics` was missing the `saves` component (source data quirk on older platform exports). Power BI's `Total Engagements = SUM(engagement_total)` would have read 148M instead of the true 165M.

Fix landed in [etl/data_quality.py](../etl/data_quality.py): `pass_logical_checks` always recomputes `engagement_total = likes + comments + shares + saves` (Pass 5), and the post-outlier consistency rescue block re-derives it again after outlier capping (since `engagement_total` is in `OUTLIER_METRICS` and was being capped without the parts being capped — leaving the stored total smaller than the sum). All 44 tests still pass. Re-run the pipeline to backfill the warehouse.

---

## Page 2 — Platforms

### Existing measures (carried from before the refresh, kept as-is)

```DAX
Avg Reach Rate % =
DIVIDE (
    SUM ( 'warehouse fact_post_metrics'[reach] ),
    SUM ( 'warehouse fact_post_metrics'[impressions] )
) * 100

Platform ER Rank =
RANKX (
    ALL ( 'warehouse dim_platform'[platform_name] ),
    [Avg ER by Reach %],
    ,
    DESC,
    DENSE
)
```

### New ML measures for Page 2

```DAX
-- Average predicted ER % (latest model — Power Query already filters to latest)
Predicted ER % =
AVERAGE ( 'warehouse ml_engagement_predictions'[predicted_engagement_rate] ) * 100

-- Average MAPE per post (|actual − predicted| / actual × 100)
Avg Prediction Error % =
AVERAGE ( 'warehouse ml_engagement_predictions'[abs_error_pct] )

-- Average width of the conformal 80% prediction interval (model uncertainty)
Avg Interval Width % =
AVERAGEX (
    'warehouse ml_engagement_predictions',
    ( 'warehouse ml_engagement_predictions'[predicted_upper]
      - 'warehouse ml_engagement_predictions'[predicted_lower] ) * 100
)

-- Per-platform anomaly counts (auto-slice when platform_name is on the axis)
Viral Count =
CALCULATE (
    COUNTROWS ( 'warehouse ml_anomaly_flags' ),
    'warehouse ml_anomaly_flags'[anomaly_category] = "VIRAL"
)

Underperformed Count =
CALCULATE (
    COUNTROWS ( 'warehouse ml_anomaly_flags' ),
    'warehouse ml_anomaly_flags'[anomaly_category] = "UNDERPERFORMED"
)

Normal Count =
CALCULATE (
    COUNTROWS ( 'warehouse ml_anomaly_flags' ),
    'warehouse ml_anomaly_flags'[anomaly_category] = "NORMAL"
)

Data Quality Count =
CALCULATE (
    COUNTROWS ( 'warehouse ml_anomaly_flags' ),
    'warehouse ml_anomaly_flags'[anomaly_category] = "DATA_QUALITY"
)
```

### Calculated column on fact_post_metrics — `PostDate`

Lets the date slicer's slider bounds match actual data range without touching `dim_date` (which must keep the full 2020-2030 range for Prophet forecasts):

```DAX
PostDate = RELATED ( 'warehouse dim_date'[full_date] )
```

After adding, set the column's Data type to **Date** (drops the time portion). Then the date slicer uses `'warehouse fact_post_metrics'[PostDate]` instead of `dim_date[full_date]`.

### Page 2 layout

| Row | Content |
|---|---|
| 1 | Header (EY logo + "Platform Intelligence" + Report Subtitle) |
| 2 | 5 KPI cards: `Instagram ER %`, `YouTube ER %`, `Facebook ER %`, `LinkedIn ER %`, **`Predicted ER %`** · Date slicer (`PostDate` Between) · Clear filters reset button |
| 3 | Engagement Rate by Platform (bar) · Total Watch Hours by Platform (column) · Share of Impressions (donut) |
| 4 | Platform Performance Summary (table — enriched) · **Anomaly Distribution by Platform (stacked column — NEW)** |
| 5 | Filter by platform slicer |

**Platform Performance Summary table columns (in order):**
`Platform` → `Total Posts` → `Total Impressions` → `Total Reach` → `Avg Reach Rate %` → `Total Watch Hours` → `Predicted ER %` → `Avg Prediction Error %` → `Platform ER Rank`

**Anomaly Distribution by Platform visual config:**
- Visual: Stacked column chart
- X-axis: `'warehouse dim_platform'[platform_name]`
- Y-axis: `[Viral Count]`, `[Underperformed Count]`, `[Data Quality Count]` (Normal dropped so the anomaly slices stay visible)
- Colors: Viral = yellow (EY brand), Underperformed = red/orange, Data Quality = dark grey
- Title: "Anomaly Distribution by Platform"
- Y-axis title: OFF (legend already explains)

**Clear Filters button:**
- Insert → Button → Reset
- Action type: Bookmark
- Bookmark: `Clear Filters` (created with all slicers cleared, Data + Display + Current page all enabled in bookmark properties)

---

## Page 3 — Programs & Content

### Existing measures (kept from the original .pbix, fixed where needed)

```DAX
-- Aggregate CTR (clicks / impressions)
Avg CTR % =
DIVIDE (
    SUM ( 'warehouse fact_post_metrics'[clicks] ),
    SUM ( 'warehouse fact_post_metrics'[impressions] )
) * 100

-- FIXED: was using AVERAGEX (per-post average) which is methodologically inconsistent
-- with Page 1's Avg ER by Reach % (aggregate). Now uses aggregate sum/sum so small-N
-- posts don't skew the result.
Avg ER by Impressions % =
DIVIDE (
    [Total Engagements],
    SUM ( 'warehouse fact_post_metrics'[impressions] )
) * 100

-- Composite quality score: weighted sum of ER + CTR + log10(watch_hours)
-- Now reads correctly thanks to the engagement_total ETL fix (was showing the
-- under-counted 148M version before; now uses the corrected 165M aggregate).
Content Score =
VAR er =
    DIVIDE (
        SUM ( 'warehouse fact_post_metrics'[engagement_total] ),
        SUM ( 'warehouse fact_post_metrics'[reach] )
    ) * 100
VAR ctr =
    DIVIDE (
        SUM ( 'warehouse fact_post_metrics'[clicks] ),
        SUM ( 'warehouse fact_post_metrics'[impressions] )
    ) * 100
VAR wh =
    DIVIDE (
        SUM ( 'warehouse fact_post_metrics'[watch_time_seconds] ),
        3600
    )
RETURN
    ( er * 4 ) + ( ctr * 3 ) + ( LOG10 ( wh + 1 ) * 3 )

Program ER Rank =
RANKX (
    ALL ( 'warehouse dim_program' ),
    [Avg ER by Reach %],
    ,
    DESC,
    DENSE
)
```

### Page 3 layout

| Row | Content |
|---|---|
| 1 | Header (EY logo + "Programs & Content" + Report Subtitle) |
| 2 | Filters: `All ▼` dropdown · 6 program buttons (Eco Mag, Express Morning, Finance Express, Invité du Jour, Startup Tunisia, Tech Trends TN) · Date slicer (`PostDate` Between, copied from Page 2) · Clear Filters reset button (bookmark: `Reset P3`) |
| 3 | Program Performance Leaderboard (ENRICHED with Predicted ER % + Avg Prediction Error %) |
| 4 | Watch Hours by Program (bar) · Viral Share by Program (donut — filtered to `[Viral Count]` only, NEW) · Volume vs Quality (scatter) |
| 5 | ER % by Category (donut) · Top 5 Posts by Content Score (bar) |

**Program Performance Leaderboard columns (in order):**
`Program Name` → `category` → `Total Impressions` → `Avg ER by Reach %` → **`Predicted ER %`** → **`Avg Prediction Error %`** → `Avg CTR %` → `Total Watch Hours` → `Total Saves` → `Content Score` → `Program ER Rank`

**Viral Share by Program donut config:**
- Visual: Donut chart (used instead of stacked column because space is tight)
- Legend: `'warehouse dim_program'[program_name]`
- Values: `[Viral Count]` only (filtered to viral content for clarity)
- Title: "Viral Share by Program"

**Reset button:**
- Bookmark: `Reset P3` (captures Page 3's "no selections" state — separate from Page 2's bookmark so reset only affects the current page)

### Folder structure for measures (Power BI Display folder)

Recommended Page 3 folder = `Page 3 - Programs` containing:
- `Avg CTR %`
- `Avg ER by Impressions %`
- `Content Score`
- `Program ER Rank`

All other measures used on Page 3 (`Total Impressions`, `Total Watch Hours`, `Total Saves`, `Avg ER by Reach %`, `Predicted ER %`, `Avg Prediction Error %`, `Viral Count`, etc.) stay in their existing Page 1/Page 2 folders — they're shared across pages.

---

## Page 4 — Audience & Hashtags _(TBD — pending screenshot)_

## Page 4 — Audience & Hashtags _(TBD — pending screenshot)_

## Page 5 — Timing Intelligence _(TBD — pending screenshot)_

## Page 6 — ML Insights _(TBD — pending screenshot)_

## Page 7 — Monitoring Intelligence _(TBD — pending screenshot)_
