# Express FM — ML Predictions Power BI Integration Guide

## Overview
The ML Predictions pipeline writes 5 machine learning output tables to the warehouse schema. These are designed to integrate directly into Power BI dashboards.

---

## ML Output Tables

### 1. **warehouse.ml_engagement_predictions**
**Purpose:** Actual vs. predicted engagement rates per post

| Column | Type | Purpose |
|--------|------|---------|
| `post_id` | TEXT | Unique post identifier (PK) |
| `platform` | TEXT | Social platform (Facebook, Instagram, etc.) |
| `program` | TEXT | Program name |
| `published_date` | DATE | Publication date |
| `actual_engagement_rate` | DOUBLE | Observed engagement rate |
| `predicted_engagement_rate` | DOUBLE | Model prediction |
| `prediction_error` | DOUBLE | actual - predicted |
| `abs_error_pct` | DOUBLE | \|error\| / actual × 100 |
| `model_version` | TEXT | Model version (v20260422 format) |
| `scored_at` | TIMESTAMPTZ | Scoring timestamp |

**Power BI Usage:**
- **Scatterplot:** X = predicted, Y = actual (should be near y=x for good model)
- **Histogram:** `abs_error_pct` distribution (model accuracy)
- **Card:** Average `abs_error_pct` as KPI
- **Tooltip:** Show `prediction_error` for individual posts
- **Slicer:** Filter by `platform`, `program`, or `published_date`

---

### 2. **warehouse.ml_impression_forecast**
**Purpose:** Predicted impressions for each platform/program/day/hour combination (best time to post analysis)

| Column | Type | Purpose |
|--------|------|---------|
| `forecast_id` | SERIAL | Row ID (PK) |
| `platform` | TEXT | Social platform |
| `program` | TEXT | Program name |
| `day_of_week` | TEXT | Monday–Sunday |
| `published_hour` | INTEGER | 0–23 |
| `predicted_impressions` | BIGINT | Expected impressions |
| `lower_bound` | BIGINT | 10th percentile (confidence) |
| `upper_bound` | BIGINT | 90th percentile (confidence) |
| `model_version` | TEXT | Model version |
| `scored_at` | TIMESTAMPTZ | Scoring timestamp |

**Power BI Usage:**
- **Heatmap:** Rows = day_of_week, Columns = published_hour, Values = predicted_impressions
- **Combo Chart:** Line = predicted, ribbon = lower_bound to upper_bound (confidence interval)
- **Table:** Show all combinations sorted by `predicted_impressions` DESC for content strategy
- **Title Card:** "Best time to post: [highest predicted_impressions combo]"

---

### 3. **warehouse.ml_performance_labels**
**Purpose:** Post-level performance classification (LOW / MEDIUM / HIGH)

| Column | Type | Purpose |
|--------|------|---------|
| `post_id` | TEXT | Unique post identifier (PK) |
| `platform` | TEXT | Social platform |
| `program` | TEXT | Program name |
| `published_date` | DATE | Publication date |
| `impressions` | BIGINT | Observed impressions |
| `engagement_total` | BIGINT | Observed engagement |
| `performance_label` | TEXT | LOW / MEDIUM / HIGH |
| `confidence_score` | DOUBLE | 0.0–1.0 classifier confidence |
| `model_version` | TEXT | Model version |
| `scored_at` | TIMESTAMPTZ | Scoring timestamp |

**Power BI Usage:**
- **Pie/Donut:** Slice by `performance_label` (distribution across posts)
- **Column Chart:** Count of posts per `performance_label` over time
- **Clustered Column:** By platform and performance_label
- **Table:** Filter by `performance_label = "HIGH"` to highlight winners
- **KPI Card:** Show % of HIGH-performance posts as monthly KPI
- **Tooltip:** Display `confidence_score` (higher = more reliable)

---

### 4. **warehouse.ml_anomaly_flags**
**Purpose:** Statistical outliers worth manual review

| Column | Type | Purpose |
|--------|------|---------|
| `post_id` | TEXT | Unique post identifier (PK) |
| `platform` | TEXT | Social platform |
| `program` | TEXT | Program name |
| `published_date` | DATE | Publication date |
| `is_anomaly` | BOOLEAN | TRUE if flagged |
| `anomaly_score` | DOUBLE | Lower = more anomalous |
| `anomaly_reason` | TEXT | Human-readable reason(s) |
| `model_version` | TEXT | Model version |
| `scored_at` | TIMESTAMPTZ | Scoring timestamp |

**Power BI Usage:**
- **Card:** Count of anomalies (count where `is_anomaly = TRUE`)
- **Table:** List all anomalies, sorted by `anomaly_score` (lowest first)
- **Columns:**
  - Post ID (linked to original post_id for detail drill-through)
  - `platform`, `program`, `published_date`
  - `anomaly_reason` (for diagnosis)
  - `anomaly_score` (visual bar to show severity)
- **Slicer:** Filter by `anomaly_reason` (e.g., "spike:impressions", "zero_engagement_high_impressions")
- **Drill-through:** Click anomaly → open fact_post_metrics detail page

---

### 5. **warehouse.ml_trend_forecast**
**Purpose:** 30-day forward impressions forecast per platform/program

| Column | Type | Purpose |
|--------|------|---------|
| `forecast_id` | SERIAL | Row ID (PK) |
| `platform` | TEXT | Social platform |
| `program` | TEXT | Program name |
| `forecast_date` | DATE | Future date (next 30 days) |
| `predicted_impressions` | DOUBLE | Expected impressions |
| `trend_direction` | TEXT | GROWING / STABLE / DECLINING |
| `model_version` | TEXT | Model version |
| `scored_at` | TIMESTAMPTZ | Scoring timestamp |

**Power BI Usage:**
- **Line Chart:** X = forecast_date, Y = predicted_impressions (separate line per platform/program)
- **Area Chart:** Stacked by program to show portfolio trends
- **Card:** Show trend direction (GROWING / STABLE / DECLINING) per platform
- **Color-coded Background:** 
  - GROWING → green
  - STABLE → gray
  - DECLINING → orange/red
- **Table:** Show all 30-day forecasts with trend arrow (↑ ↓ →)

---

## Relationship Setup in Power BI

### Primary Keys & Foreign Keys
```
ml_engagement_predictions
  └─ post_id ──→ fact_post_metrics.post_id

ml_impression_forecast
  └─ (platform, program, day_of_week, published_hour) ──→ no direct FK
    (use to enrich fact_post_metrics with best-time-to-post)

ml_performance_labels
  └─ post_id ──→ fact_post_metrics.post_id
  └─ (platform, program, published_date) ──→ fact_post_metrics dims

ml_anomaly_flags
  └─ post_id ──→ fact_post_metrics.post_id

ml_trend_forecast
  └─ (platform, program) ──→ dim_platform, dim_program
```

### Recommended Relationships
1. **Engagement Predictions ← fact_post_metrics**
   - Type: Many-to-One
   - From: `ml_engagement_predictions[post_id]`
   - To: `fact_post_metrics[post_id]`

2. **Performance Labels ← fact_post_metrics**
   - Type: Many-to-One
   - From: `ml_performance_labels[post_id]`
   - To: `fact_post_metrics[post_id]`

3. **Anomaly Flags ← fact_post_metrics**
   - Type: Many-to-One
   - From: `ml_anomaly_flags[post_id]`
   - To: `fact_post_metrics[post_id]`

4. **Impression Forecast ← dim_platform**
   - Type: Many-to-One
   - From: `ml_impression_forecast[platform]`
   - To: `dim_platform[platform_name]`

5. **Trend Forecast ← dim_platform**
   - Type: Many-to-One
   - From: `ml_trend_forecast[platform]`
   - To: `dim_platform[platform_name]`

---

## Power BI Connection Steps

### Step 1: Add Data Sources
1. Open Power BI Desktop
2. **Home** → **Get Data** → **PostgreSQL database**
3. **Server:** `localhost`
4. **Database:** `expressfm`
5. **Click OK**, enter credentials (`postgres` / `password`)

### Step 2: Import ML Tables
In the **Navigator** window:
- ☑ `warehouse.ml_engagement_predictions`
- ☑ `warehouse.ml_impression_forecast`
- ☑ `warehouse.ml_performance_labels`
- ☑ `warehouse.ml_anomaly_flags`
- ☑ `warehouse.ml_trend_forecast`
- ☑ `warehouse.fact_post_metrics` (if not already imported)
- ☑ `warehouse.dim_platform` (if not already imported)
- ☑ `warehouse.dim_program` (if not already imported)

Click **Load**

### Step 3: Set Up Relationships
1. **Home** → **Manage Relationships**
2. Create relationships as outlined above
3. Verify cardinality (should all be Many-to-One)

### Step 4: Create Measures (Optional)
```DAX
-- KPI: Model Accuracy (Engagement Predictions)
EngagementMAE = AVERAGE(ml_engagement_predictions[abs_error_pct])

-- KPI: Anomaly Count
AnomalyCount = COUNTIF(ml_anomaly_flags[is_anomaly], TRUE())

-- KPI: Best Day-Hour Combo (Impressions Forecast)
BestTimeToPost = MAXX(
    VALUES(ml_impression_forecast[day_of_week]),
    ml_impression_forecast[predicted_impressions]
)

-- KPI: % High-Performance Posts
HighPerformanceRate = 
    DIVIDE(
        COUNTIF(ml_performance_labels[performance_label], "HIGH"),
        COUNTA(ml_performance_labels[post_id])
    )

-- Trend Status
TrendStatus = VALUES(ml_trend_forecast[trend_direction])
```

### Step 5: Create Visualizations
Create separate pages:
1. **Model Dashboard**
   - Engagement prediction accuracy (scatterplot + metrics)
   - Model version & scoring timestamp

2. **Best Time to Post**
   - Heatmap of impressions by day/hour
   - Filters: platform, program

3. **Post Performance**
   - Distribution of LOW/MEDIUM/HIGH
   - Trend over time
   - Top performers table

4. **Content Anomalies**
   - Count of flagged posts
   - Anomaly reasons breakdown
   - List of outliers with drill-through

5. **30-Day Forecast**
   - Trend lines (actual vs. predicted)
   - Trend direction indicators
   - Program-level summaries

---

## Running the ML Pipeline

### Manual Execution
```bash
# Full run (trains + scores + writes to DB)
python -m etl.ml_predictions

# Dry run (trains + scores only, no DB writes)
python -m etl.ml_predictions --dry-run
```

### Scheduled Execution (Airflow DAG)
The pipeline runs daily after the ETL completes. Check **Airflow UI** → **Dags** → **ml_predictions_daily** for logs.

### Refresh Power BI
1. Open Power BI Desktop
2. **Home** → **Refresh** to pull latest ML results
3. Or, schedule automatic refreshes in Power BI Service

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| **Tables don't exist** | Run ETL with `--dry-run` first to create schema |
| **No data in tables** | Ensure `fact_post_metrics` has ≥50 rows; run ETL manually |
| **Connections break** | Verify PostgreSQL is running; check credentials in .env |
| **Model accuracy is poor** | Wait for more data (≥100 rows); check log for warnings |
| **Anomaly detection too noisy** | Adjust `contamination=0.05` in `train_anomaly_detector()` |

---

## Next Steps
1. ✅ Create [ml_predictions.py](../etl/ml_predictions.py)
2. ✅ Drop & recreate database with ML schema
3. ✅ Run ETL pipeline manually
4. ✅ Import ML tables into Power BI
5. ✅ Create dashboard with visualizations
6. 🔄 Schedule daily refreshes
