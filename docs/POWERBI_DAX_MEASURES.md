# Power BI — DAX Measures & Setup

Working notes for the Power BI report (the `.pbix` file itself is not in this repository because it embeds client data) — refresh for Phase 3a/3b ML outputs.

Table naming convention (Power BI import-mode default): `'warehouse <table_name>'`.
If your model uses a different prefix, Find & Replace once at the top of each section.

Connection: PostgreSQL · `localhost:5433` · database `newsroom` · schema `warehouse`.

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
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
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
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    warehouse_ml_anomaly_flags = Source{[Schema="warehouse",Item="ml_anomaly_flags"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_anomaly_flags, each [model_version] = List.Max(warehouse_ml_anomaly_flags[model_version]))
in
    #"Latest Only"
```

**ml_engagement_predictions**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    warehouse_ml_engagement_predictions = Source{[Schema="warehouse",Item="ml_engagement_predictions"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_engagement_predictions, each [model_version] = List.Max(warehouse_ml_engagement_predictions[model_version]))
in
    #"Latest Only"
```

**ml_performance_labels**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    warehouse_ml_performance_labels = Source{[Schema="warehouse",Item="ml_performance_labels"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_performance_labels, each [model_version] = List.Max(warehouse_ml_performance_labels[model_version]))
in
    #"Latest Only"
```

**ml_calibration**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    warehouse_ml_calibration = Source{[Schema="warehouse",Item="ml_calibration"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_calibration, each [model_version] = List.Max(warehouse_ml_calibration[model_version]))
in
    #"Latest Only"
```

**ml_trend_forecast**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    warehouse_ml_trend_forecast = Source{[Schema="warehouse",Item="ml_trend_forecast"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_trend_forecast, each [model_version] = List.Max(warehouse_ml_trend_forecast[model_version]))
in
    #"Latest Only"
```

**ml_hashtag_performance**

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    warehouse_ml_hashtag_performance = Source{[Schema="warehouse",Item="ml_hashtag_performance"]}[Data],
    #"Latest Only" = Table.SelectRows(warehouse_ml_hashtag_performance, each [model_version] = List.Max(warehouse_ml_hashtag_performance[model_version]))
in
    #"Latest Only"
```

**features_post** (note: `feature_set_version`, not `model_version`)

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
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
| 1 | brand logo + "Social Intelligence" title + `[Report Subtitle]` |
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
| 1 | Header (brand logo + "Platform Intelligence" + Report Subtitle) |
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
- Colors: Viral = yellow (brand), Underperformed = red/orange, Data Quality = dark grey
- Title: "Anomaly Distribution by Platform"
- Y-axis title: OFF (legend already explains)

**Clear Filters button:**
- Insert → Button → Reset
- Action type: Bookmark
- Bookmark: `Clear Filters` (created with all slicers cleared, Data + Display + Current page all enabled in bookmark properties)

### Share-of-total utility measure (used by the Share of Impressions donut)

```DAX
-- A slice's % of total impressions. Adapts to whatever dimension slices it
-- (platform, city, program). Use ALL for absolute share of the whole dataset;
-- swap to ALLSELECTED if you want the share to respect page/slicer filters.
Impressions Share % =
DIVIDE (
    SUM ( 'warehouse fact_post_metrics'[impressions] ),
    CALCULATE (
        SUM ( 'warehouse fact_post_metrics'[impressions] ),
        ALL ( 'warehouse fact_post_metrics' )
    )
) * 100
```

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
| 1 | Header (brand logo + "Programs & Content" + Report Subtitle) |
| 2 | Filters: `All ▼` dropdown · 6 program buttons (Market Watch, Morning Brief, Finance Weekly, Guest of the Day, Startup Stories, Tech Pulse) · Date slicer (`PostDate` Between, copied from Page 2) · Clear Filters reset button (bookmark: `Reset P3`) |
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

## Page 4 — Audience & Hashtags

### Existing hashtag measures (reviewed, fixed where needed)

```DAX
-- Aggregate ER for hashtags (engagement / reach)
Hashtag Avg ER by Reach % =
DIVIDE (
    SUM ( 'warehouse fact_hashtag_performance'[engagement_total] ),
    SUM ( 'warehouse fact_hashtag_performance'[reach] ),
    0
) * 100

Hashtag Avg Impressions per Post =
DIVIDE (
    SUM ( 'warehouse fact_hashtag_performance'[impressions] ),
    SUM ( 'warehouse fact_hashtag_performance'[post_count] ),
    0
)

Hashtag Avg CTR % =
DIVIDE (
    SUM ( 'warehouse fact_hashtag_performance'[clicks] ),
    SUM ( 'warehouse fact_hashtag_performance'[impressions] ),
    0
) * 100

-- Composite: avg impressions per post × weighted ER
Hashtag Efficiency Score =
VAR avgImpPerPost =
    DIVIDE (
        SUM ( 'warehouse fact_hashtag_performance'[impressions] ),
        SUM ( 'warehouse fact_hashtag_performance'[post_count] ),
        0
    )
VAR weightedER =
    DIVIDE (
        SUM ( 'warehouse fact_hashtag_performance'[engagement_total] ),
        SUM ( 'warehouse fact_hashtag_performance'[reach] ),
        0
    ) * 100
RETURN
    avgImpPerPost * weightedER

Total Impressions hashtag =
SUM ( 'warehouse fact_hashtag_performance'[impressions] )

-- FIXED: was COUNTROWS(fact_hashtag_performance) which counts aggregation rows
-- (hashtag × platform × program × date), NOT posts. Now SUM(post_count). Also
-- renamed from "Total Posts" to avoid collision with the Page 1 measure.
Total Posts (Hashtag) =
SUM ( 'warehouse fact_hashtag_performance'[post_count] )
```

### New graph-feature measures (Phase 3a step 7 — hashtag co-occurrence network)

```DAX
-- Influence in the co-occurrence graph (#tunisie = 0.11, the highest)
Hashtag PageRank =
AVERAGE ( 'warehouse ml_hashtag_performance'[pagerank] )

-- How much the hashtag bridges topic communities
-- (#tunisie = 0.90, the sole bridge; everything else = 0.00)
Hashtag Betweenness =
AVERAGE ( 'warehouse ml_hashtag_performance'[betweenness_centrality] )

-- Which auto-discovered Louvain community the hashtag belongs to
Hashtag Community =
SELECTEDVALUE ( 'warehouse ml_hashtag_performance'[community_label] )

Hashtag Community Size =
SELECTEDVALUE ( 'warehouse ml_hashtag_performance'[community_size] )

-- For the Communities treemap: count of hashtags per community
Community Hashtag Count =
DISTINCTCOUNT ( 'warehouse ml_hashtag_performance'[hashtag] )
```

### Page 4 layout (city block on top, hashtag block below)

| Row | Content |
|---|---|
| 1 | Header (brand logo + "Audience & Hashtags" + Report Subtitle) |
| 2 | `All ▼` dropdown · 8 city buttons (Unknown removed via "is not" filter) · Date slicer (`PostDate`) · Reset button |
| 3 | Impressions by City (bar) · City Performance Summary (table) |
| 4 | Top 15 Hashtags by Impressions (bar) · Hashtag Efficiency — Reach vs Engagement (scatter) · **Hashtag Communities (treemap, NEW)** |
| 5 | Hashtag Performance Detail (table — enriched with graph metrics) |

**Hashtag Performance Detail columns:**
`hashtag` → `Total Posts (Hashtag)` → `Total Impressions hashtag` → `Hashtag Efficiency Score` → `Hashtag Avg ER by Reach %` → `Hashtag Avg CTR %` → **`Hashtag Community` → `Hashtag Community Size` → `Hashtag PageRank` → `Hashtag Betweenness`**. Sort by `Hashtag PageRank` descending.

**Hashtag Communities treemap config:**
- Visual: Treemap
- Category/Group: `'warehouse ml_hashtag_performance'[community_label]`
- Values: `[Community Hashtag Count]`
- Title: "Hashtag Communities (Auto-Discovered)"
- Shows: #tunisie (16), #businesstn (9), #techtn (6), #media (4)

**Removed:** "Posts Distribution by City" donut — redundant with the Impressions by City bar + City Performance table (city data shown 3 ways).

**"Unknown" city removed:** visual-level (or page-level) filter `city_name` "is not" `Unknown` on the city slicer. Represents posts with no `top_city` in the source export.

### Folder for measures (`Page 4 - Audience & Hashtags`)

- `Hashtag Avg ER by Reach %`, `Hashtag Avg Impressions per Post`, `Hashtag Avg CTR %`, `Hashtag Efficiency Score`, `Total Impressions hashtag`, `Total Posts (Hashtag)`, `Hashtag PageRank`, `Hashtag Betweenness`, `Hashtag Community`, `Hashtag Community Size`, `Community Hashtag Count`

---

## Page 5 — Timing Intelligence

Purely **descriptive** page (when posts did well historically). The prescriptive ML — the counterfactual backtest recommender — lives on Page 6, where its 95% CI and sample-size caveats can be shown honestly. Keeping action (Page 5) separate from model-validation (Page 6).

### Card measures (all use the same robust TOPN pattern)

```DAX
Best Day =
VAR _dayER =
    ADDCOLUMNS (
        VALUES ( 'warehouse dim_date'[day_of_week] ),
        "ER", [Avg ER by Reach %]
    )
RETURN
    MAXX ( TOPN ( 1, _dayER, [ER], DESC ), 'warehouse dim_date'[day_of_week] )

Best Hour =
VAR _hourER =
    ADDCOLUMNS (
        VALUES ( 'warehouse fact_post_metrics'[published_hour] ),
        "ER", [Avg ER by Reach %]
    )
RETURN
    MAXX ( TOPN ( 1, _hourER, [ER], DESC ), 'warehouse fact_post_metrics'[published_hour] )

-- FIXED the broken "Best Month" card (was referencing a renamed field)
Best Month =
VAR _monthER =
    ADDCOLUMNS (
        VALUES ( 'warehouse dim_date'[month_name] ),
        "ER", [Avg ER by Reach %]
    )
RETURN
    MAXX ( TOPN ( 1, _monthER, [ER], DESC ), 'warehouse dim_date'[month_name] )

-- Highest ER across all 168 day×hour slots (matches the heatmap peak)
Peak ER % =
MAXX (
    SUMMARIZE (
        'warehouse fact_post_metrics',
        'warehouse dim_date'[day_of_week],
        'warehouse fact_post_metrics'[published_hour]
    ),
    [Avg ER by Reach %]
)
```

### Calculated columns on dim_date

```DAX
-- Sort key for day_of_week. MUST derive from full_date (not from day_of_week via
-- SWITCH) — a SWITCH on day_of_week creates a circular dependency when you then
-- "Sort by column" day_of_week → day_num. WEEKDAY(date, 2) gives Mon=1 … Sun=7.
day_num = WEEKDAY ( 'warehouse dim_date'[full_date], 2 )

-- Readable axis labels for the Weekend vs Weekday chart (replaces True/False)
Weekend Label =
IF ( 'warehouse dim_date'[is_weekend], "Weekend", "Weekday" )
```

After creating `day_num`: select `day_of_week` column → Column tools → **Sort by column** → `day_num`. Every visual using `day_of_week` then orders Monday → Sunday.

### Page 5 layout

| Row | Content |
|---|---|
| 1 | Header (brand logo + "Timing Intelligence" + Report Subtitle) |
| 2 | 4 cards: `Best Day` · `Best Hour` · `Peak ER %` · `Best Month` · Date slicer |
| 3 | Best Time to Post heatmap — Day × Hour matrix (`[Avg ER by Reach %]`, rows `day_of_week`, columns `published_hour`) |
| 4 | Engagement Rate by Day (column, `day_of_week`) · Engagement Rate by Hour (line, `published_hour`) · Weekend vs Weekday ER (bar, `Weekend Label`) |
| 5 | Posts Published per Month (column, `[Total Posts]` over `full_date`) · Monthly ER Trend (line, `[Avg ER by Reach %]` over `full_date`) |

### Folder for measures (`Page 5 - Timing`)

- `Best Day`, `Best Hour`, `Best Month`, `Peak ER %`
- (`day_num` and `Weekend Label` are columns on dim_date, not measures)

### Decision log — no backtest cards here

The counterfactual backtest (`ml_backtest_summary`) median lift is +1.1pp but its 95% CI (−2.8 to +3.0pp) crosses zero — not significant at n=94 holdout / 11 matched cohorts. Showing a lone "+1.1pp lift" card on this action-oriented page would overclaim. The full backtest treatment (lift + CI + sample size + selection-bias caveat) goes on Page 6.

---

## Page 6 — ML Insights

The deep-dive page — showcases the full Phase 3a/3b methodology. Rebuilt from scratch (the old version had 5 broken pre-Phase-3a cards referencing deleted fields).

### Model-quality card measures (computed directly from prediction tables — no JSON parsing)

```DAX
-- Average absolute error on the holdout, in pp (~2.67). Computed on the
-- full split="holdout" set (1,588 rows), so it differs slightly from the
-- ml_model_runs JSON which logged the engagement model's internal 94-post validation.
Holdout MAE pp =
AVERAGEX (
    FILTER ( 'warehouse ml_engagement_predictions', 'warehouse ml_engagement_predictions'[split] = "holdout" ),
    ABS ( 'warehouse ml_engagement_predictions'[prediction_error] )
) * 100

-- % of holdout posts whose actual ER falls inside the conformal 80% band (~80%, right on target)
Conformal Coverage % =
VAR _holdout =
    FILTER ( 'warehouse ml_engagement_predictions', 'warehouse ml_engagement_predictions'[split] = "holdout" )
VAR _total = COUNTROWS ( _holdout )
VAR _covered =
    COUNTROWS (
        FILTER (
            _holdout,
            'warehouse ml_engagement_predictions'[actual_engagement_rate] >= 'warehouse ml_engagement_predictions'[predicted_lower]
            && 'warehouse ml_engagement_predictions'[actual_engagement_rate] <= 'warehouse ml_engagement_predictions'[predicted_upper]
        )
    )
RETURN
    DIVIDE ( _covered, _total ) * 100

-- Average conformal interval width on holdout, in pp (~8.5) — model uncertainty
Avg Interval Width pp =
AVERAGEX (
    FILTER ( 'warehouse ml_engagement_predictions', 'warehouse ml_engagement_predictions'[split] = "holdout" ),
    ( 'warehouse ml_engagement_predictions'[predicted_upper] - 'warehouse ml_engagement_predictions'[predicted_lower] )
) * 100

-- Counterfactual backtest lift + CI (from ml_backtest_summary, latest run by scored_at)
Recommended Lift pp =
VAR _latest = CALCULATE ( MAX ( 'warehouse ml_backtest_summary'[scored_at] ), ALL ( 'warehouse ml_backtest_summary' ) )
RETURN
    CALCULATE ( MAX ( 'warehouse ml_backtest_summary'[lift_pp_median] ), 'warehouse ml_backtest_summary'[scored_at] = _latest )

Recommended Lift CI =
VAR _latest = CALCULATE ( MAX ( 'warehouse ml_backtest_summary'[scored_at] ), ALL ( 'warehouse ml_backtest_summary' ) )
VAR _lo = CALCULATE ( MAX ( 'warehouse ml_backtest_summary'[lift_pp_p025] ), 'warehouse ml_backtest_summary'[scored_at] = _latest )
VAR _hi = CALCULATE ( MAX ( 'warehouse ml_backtest_summary'[lift_pp_p975] ), 'warehouse ml_backtest_summary'[scored_at] = _latest )
RETURN
    FORMAT ( _lo, "+0.0;-0.0" ) & " to " & FORMAT ( _hi, "+0.0;-0.0" ) & " pp"
```

Card labels: "Avg Error Margin (pp)", "Prediction Coverage", "Avg Interval Width (pp)", "Best-Time Lift (pp)", "Lift Range".

### Calibration reliability diagram measures

A line chart can't have both a Legend (method) AND multiple Y-measures — so split raw/isotonic into explicit measures and plot all 3 (raw, isotonic, diagonal) with no legend.

```DAX
Raw Freq =
CALCULATE ( AVERAGE ( 'warehouse ml_calibration'[bin_empirical_freq] ), 'warehouse ml_calibration'[method] = "raw" )

Isotonic Freq =
CALCULATE ( AVERAGE ( 'warehouse ml_calibration'[bin_empirical_freq] ), 'warehouse ml_calibration'[method] = "isotonic" )

-- The y=x perfect-calibration diagonal (returns the predicted value itself)
Perfect Calibration =
AVERAGE ( 'warehouse ml_calibration'[bin_mean_predicted] )
```

Visual: line chart. X-axis `bin_mean_predicted`. Y-axis: `Raw Freq`, `Isotonic Freq`, `Perfect Calibration` (3 lines, NO legend). Visual filters: `class_label = "HIGH"` + `bin_n >= 20` (the bin_n filter is REQUIRED — without it low-sample bins make the curve zigzag). Y-axis aggregation must be **Average**, not Sum. Isotonic line hugs the diagonal closer than raw → ECE 0.068 → 0.021.

### SHAP feature importance

The `shap_top_features` JSONB column parsed into a flat table via Power Query (new query `SHAP Features`):

```m
let
    Source = PostgreSQL.Database("localhost:5433", "newsroom"),
    tbl = Source{[Schema="warehouse",Item="ml_engagement_predictions"]}[Data],
    #"Latest Only" = Table.SelectRows(tbl, each [model_version] = List.Max(tbl[model_version])),
    #"Kept Cols" = Table.SelectColumns(#"Latest Only", {"post_id", "shap_top_features"}),
    #"No Nulls" = Table.SelectRows(#"Kept Cols", each [shap_top_features] <> null),
    #"Parse JSON" = Table.AddColumn(#"No Nulls", "json", each Json.Document([shap_top_features])),
    #"Get Features" = Table.AddColumn(#"Parse JSON", "features", each [json][top_features]),
    #"Expand List" = Table.ExpandListColumn(#"Get Features", "features"),
    #"Expand Record" = Table.ExpandRecordColumn(#"Expand List", "features", {"name", "shap"}, {"feature_name", "shap_value"}),
    #"Abs Shap" = Table.AddColumn(#"Expand Record", "abs_shap", each Number.Abs([shap_value]), type number),
    #"Final" = Table.SelectColumns(#"Abs Shap", {"post_id", "feature_name", "shap_value", "abs_shap"})
in
    #"Final"
```

```DAX
Avg Feature Importance =
AVERAGE ( 'SHAP Features'[abs_shap] )
```

Visual: clustered bar chart. Y-axis `feature_name`, X-axis `[Avg Feature Importance]`. Top N filter = top 10 by importance, sorted descending. Title "What Drives Predictions (SHAP)". **Build it as a FRESH chart** — reusing the calibration visual inherits its locked 0-1 axis range (SHAP values are 0-0.03, so bars vanish) and stale titles.

### Page 6 layout

| Row | Content |
|---|---|
| 1 | Header |
| 2 | 5 model-quality cards (Avg Error Margin · Prediction Coverage · Avg Interval Width · Best-Time Lift · Lift Range) |
| 3 | Calibration Reliability Diagram · Actual vs Predicted ER scatter · Post Performance Distribution donut (or SHAP) |
| 4 | Performance Labels by Program · 30-Day Impression Forecast (Prophet, Sum of predicted_impressions per program) · Anomaly flag table |

**Actual vs Predicted scatter:** X `predicted_engagement_rate` (Avg), Y `actual_engagement_rate` (Avg), Values `post_id` (one dot per post — required or it collapses), Legend `platform`, visual filter `split = "holdout"`. Format both rate columns as Percentage. Reveals the conservative-bias finding (model under-predicts viral outliers → why the anomaly detector exists).

**Edit interactions:** set the 5 summary cards to "None" from all clickable visuals so clicking a scatter dot doesn't recompute them to single-post values (coverage goes Blank on n=1).

---

## Page 7 — Monitoring Intelligence — REMOVED

Dropped from the dashboard. Operational monitoring (drift, pipeline health, API/serving metrics, data-quality audit) belongs in the **purpose-built observability tools the project already runs** — Grafana + Prometheus (live API metrics), MLflow (model tracking + registry), Airflow UI + `pipeline_runs` (pipeline health), and the `notify_success` drift block. Power BI is the **analytical/editorial layer** (content performance + ML predictions for the editorial team); cramming PSI/KS drift scores into it duplicates Grafana and muddies the audience. Clean separation of concerns reads stronger in the defense than a half-baked monitoring page. Final dashboard = **6 pages**.
