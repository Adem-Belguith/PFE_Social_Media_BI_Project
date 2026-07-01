# ML Pipeline — Code Walkthrough

Package: [etl/ml/](../etl/ml/). Entry point `etl/ml/runner.py:run()` (re-exported by the thin shim [etl/ml_predictions.py](../etl/ml_predictions.py) so `run_pipeline.py` and the Airflow DAG call it unchanged).

```
nlp features → load fact data → time-based split → fit feature pipeline
   → feature-store snapshot → train 6 models → evaluate on holdout
   → score full dataset → counterfactual backtest → write warehouse + MLflow
```

The **substance** of this package is *honest validation*: time-based holdout (no shuffled k-fold), train metrics kept separate from holdout metrics, distribution-free conformal intervals, and a matched-cohort backtest. Every excerpt below is real source.

---

## 0 — The orchestrator — [etl/ml/runner.py](../etl/ml/runner.py)

```python
model_version = _make_version()                 # v20260701_...  (append-with-version writes)

# NLP is best-effort: a model-download failure must NOT kill the pipeline
try:
    n_nlp = nlp.score_nlp_features(conn); conn.commit()
except Exception as e:
    log.warning(f"[nlp] failed — continuing without NLP: {e}"); conn.rollback()

df_full = load_fact_data(conn)                  # 49k rows, carries is_real flag
if len(df_full) < MIN_ROWS_TO_TRAIN:            # <50 rows → early return, not failure
    return

train_full, test_full = time_based_split(df_full, holdout_days=30)   # honest holdout
feat_pipe = FeaturePipeline().fit(train_full)   # one-hot + PCA fit on TRAIN ONLY

# Active algorithm comes from the weekly bake-off (config/active_algorithm.yaml)
eng_algo = active_algos.get("engagement_algorithm", "lightgbm")

# Train → evaluate → score, per model
eng_model, eng_base_lgbm, eng_train_m = engagement.train(train_full, feat_pipe, algorithm=eng_algo)
eng_holdout_m = engagement.evaluate(test_full, feat_pipe, eng_model)
eng_preds     = engagement.score_full(df_full, feat_pipe, eng_model, eng_base_lgbm, train_ids, model_version)
```

**Role:** every model follows the exact same `train() → evaluate() → score_full()` contract, records a row in `warehouse.ml_model_runs` (train + holdout metrics as JSONB), and mirrors the run to MLflow best-effort. Predictions are **upserted on `(post_id, model_version)`**, so old generations accumulate for backtesting.

---

## 1 — Honest split — [etl/ml/splits.py](../etl/ml/splits.py)

The single most important methodological choice. **No shuffled k-fold** — for temporal data that trains on the future to predict the past.

```python
def time_based_split(df, holdout_days=30, date_col="published_date"):
    dates    = pd.to_datetime(df[date_col])
    cutoff   = dates.max() - pd.Timedelta(days=holdout_days)
    train_df = df.loc[dates <  cutoff].copy()   # history
    test_df  = df.loc[dates >= cutoff].copy()   # last 30 days = the future
    if len(train_df) < 10 or len(test_df) < 10:
        raise ValueError("Holdout split too small ...")
    return train_df, test_df
```

**Role:** mirrors deployment (train on history, predict the future). `time_series_cv_folds()` provides rolling-origin CV for hyperparameter work — never `KFold`.

---

## 2 — Feature pipeline — [etl/ml/features.py](../etl/ml/features.py)

`FeaturePipeline` = OneHotEncoder (categoricals) + PCA(5) over the 384-dim NLP embeddings. Fitted **once on `train_full`** so the PCA projection never sees holdout data (no leakage). Shared across regression and classification so the feature space is identical at scoring time.

---

## 3 — Engagement model (flagship) — [etl/ml/models/engagement.py](../etl/ml/models/engagement.py)

LightGBM + **MAPIE Split-Conformal** + **TreeSHAP**.

### 3a. Pluggable algorithm factory (the bake-off hook)

```python
def _make_estimator(algorithm, n_estimators=400, learning_rate=0.05, num_leaves=31, ...):
    if algorithm == "lightgbm":
        return LGBMRegressor(objective="regression_l1", ...)   # L1 = robust to outliers
    if algorithm == "xgboost":
        return XGBRegressor(objective="reg:absoluteerror", ...)
    if algorithm == "histgb":
        return HistGradientBoostingRegressor(loss="absolute_error", ...)
```

### 3b. Train = fit base, then conformalize on a held-back calibration slice

```python
actual_train, calib = _split_train_calib(train_df)   # 75% fit / last 25% calibrate (chronological)

base = _make_estimator(algorithm, ...)
base.fit(X_at, y_at, sample_weight=sw_at)            # real posts weighted ×20, synthetic ×1

sc_model = SplitConformalRegressor(
    estimator=base, confidence_level=1 - CONFORMAL_ALPHA,   # 0.8 → 80% intervals
    conformity_score="absolute", prefit=True,
)
sc_model.conformalize(X_cal, y_cal)
```

### 3c. Evaluate = honest holdout MAE + **empirical coverage**

```python
y_pred, y_pis = sc_model.predict_interval(X)
covered  = (y_true >= y_lower) & (y_true <= y_upper)
coverage = float(covered.mean())            # "we built 80% intervals; they covered X%"
metrics["holdout_coverage_gap_pp"] = (coverage - (1 - CONFORMAL_ALPHA)) * 100
```

### 3d. Score = point + interval + per-prediction SHAP JSONB

```python
shap_json = compute_shap_top_features(base_lgbm, X, feat_pipe.all_features, top_k=5)
out["predicted_engagement_rate"] = y_pred
out["predicted_lower"], out["predicted_upper"] = y_lower, y_upper
out["shap_top_features"] = shap_json
out["split"] = out["post_id"].apply(lambda pid: "train" if pid in train_post_ids else "holdout")
```

**Role:** distribution-free 80% intervals with coverage validated each run, plus a top-5 feature attribution per post for Power BI drill-through. The `split` column keeps holdout residuals separate from training ones — **training error never contaminates `prediction_error`**.

---

## 4 — The other five models — [etl/ml/models/](../etl/ml/models/)

| File | Approach | Why |
|---|---|---|
| [performance.py](../etl/ml/models/performance.py) | RF + **isotonic calibration** (`FrozenEstimator`) | Raw `predict_proba` is poorly calibrated; isotonic reduces ECE ~15%; per-bin reliability → `ml_calibration` |
| [impressions.py](../etl/ml/models/impressions.py) | RF on **metadata only** | No volume-leakage features (can't use likes to predict impressions) |
| [anomaly.py](../etl/ml/models/anomaly.py) | **Residual-based**: reuse engagement model → `z = (actual − expected)/σ` | Each flag actionable: VIRAL / UNDERPERFORMED / DATA_QUALITY |
| [trend.py](../etl/ml/models/trend.py) | **Prophet** per (platform, program) + Tunisian holidays | Decomposable trend + weekly seasonality + 80% bands |
| [hashtag.py](../etl/ml/models/hashtag.py) | Rule-based aggregate + **graph features** | PageRank / betweenness / Louvain communities on co-occurrence graph |

Anomaly reuses the engagement model, so its σ is fit on the same training population — this is why it's chained after engagement in the runner.

---

## 5 — Counterfactual backtest (the analysis chapter) — [etl/ml/backtest.py](../etl/ml/backtest.py)

Answers: *"what posting slot would have maximised predicted ER, and what did similar historical posts at that slot actually achieve?"* — anchored to **observed** outcomes, not model-vs-model (which would be circular).

### 5a. Scan 168 candidate slots per holdout post (vectorised)

```python
for _, post in holdout_df.iterrows():
    for day in DAYS_OF_WEEK:          # 7
        for hour in HOURS:            # 24  → 168 candidates
            rec = post.copy(); rec["day_of_week"] = day; rec["published_hour"] = hour
            rows.append(rec)
cand_df = pd.DataFrame(rows)
y_pred, _ = eng_model.predict_interval(feat_pipe.transform(cand_df)[feat_pipe.all_features].values)
best = cand_df.sort_values("_pred_er", ascending=False).drop_duplicates("_post_id", keep="first")
```

### 5b. Anchor the "best slot" to a matched cohort of REAL posts

```python
def _find_matched_cohort_er(train_df, platform, program, day_of_week, hour):
    mask = ((train_df["platform"] == platform) & (train_df["program"] == program)
            & (train_df["day_of_week"] == day_of_week)
            & (train_df["published_hour"].between(hour - HOUR_BAND, hour + HOUR_BAND)))
    cohort = train_df.loc[mask, "engagement_rate"]
    return float(cohort.median()) if len(cohort) else float("nan"), int(len(cohort))
```

### 5c. Aggregate with a 95% bootstrap CI (honest uncertainty)

```python
def _bootstrap_ci(values, n_bootstraps=1000, alpha=0.05, rng=None):
    medians = np.array([np.median(rng.choice(values, size=len(values), replace=True))
                        for _ in range(n_bootstraps)])
    return float(np.median(values)), float(np.quantile(medians, alpha/2)), float(np.quantile(medians, 1-alpha/2))
```

**Role:** `lift = counterfactual_er − actual_er` (percentage points) per holdout post, aggregated with a 95% CI → `warehouse.ml_backtest_summary` + `ml_backtest_posts`. The matched-cohort design is what makes the "best time to post" claim defensible. Uses **real-only** data so synthetic sampled outcomes don't contaminate the lift.

---

## 6 — MLOps layer

### 6a. Feature store — [etl/ml/feature_store.py](../etl/ml/feature_store.py)
`persist_features()` writes a wide-schema snapshot of every feature for every post to `warehouse.features_post`, keyed by `(post_id, feature_set_version)`. Categoricals stored as **raw strings** (one-hot is a transform artifact); PCA embedding components stored so drift can be measured on them. Enables reproducibility + is the drift source.

### 6b. Drift — [etl/ml/drift.py](../etl/ml/drift.py)
Compares the current snapshot to a **FIXED baseline** (first version ever persisted — never moves). PSI + KS on numerics, chi-square on categoricals:

```python
def compute_psi(baseline, current, *, n_bins=10, epsilon=1e-6):
    edges = np.unique(np.quantile(baseline, np.linspace(0, 1, n_bins + 1)))  # baseline quantile bins
    edges[0], edges[-1] = -np.inf, np.inf
    b_pct = np.histogram(baseline, bins=edges)[0] / len(baseline)
    c_pct = np.histogram(current,  bins=edges)[0] / len(current)
    b_pct = np.where(b_pct == 0, epsilon, b_pct); c_pct = np.where(c_pct == 0, epsilon, c_pct)
    return float(np.sum((c_pct - b_pct) * np.log(c_pct / b_pct)))
# bands: <0.10 stable | 0.10–0.25 minor | >0.25 significant
```

**Warn-only by design** — significant drift surfaces in the DAG's `notify_success` but doesn't halt the pipeline. Drift is for *visibility*; quality gates hard-fail on integrity.

### 6c. Bake-off — [etl/ml/bakeoff.py](../etl/ml/bakeoff.py)
Trains every candidate algorithm × N repeats on the same holdout, then a multi-criteria rule chain picks a winner: **NoiseMargin → ShapNative → InferenceLatency**. Writes `config/active_algorithm.yaml`, which the daily DAG reads → a new winner takes effect with **zero code deploys**. Runs weekly (separate DAG) so choices don't thrash on noise.

### 6d. MLflow — [etl/ml/mlflow_setup.py](../etl/ml/mlflow_setup.py)
Every `train()` logs params + train/holdout metrics + the fit estimator; `promote_if_better()` moves the `production` alias when a new version wins. Falls back to a local `./mlruns/` file store if no server is reachable. The FastAPI serving layer loads `models:/expressfm_engagement@production` — so the bake-off promoting a new algorithm reaches production with no code change.

### 6e. History-preserving writes — [etl/ml/writers.py](../etl/ml/writers.py)
`ml_*` tables use composite `(post_id, model_version)` PKs and `INSERT … ON CONFLICT DO UPDATE`, so "what did last week's model predict for this post?" is answerable. Forecast grids (no natural PK) use `TRUNCATE+INSERT`.

---

## One-line summary of each critical ML file

| File | Role |
|---|---|
| [etl/ml/runner.py](../etl/ml/runner.py) | Orchestrator: nlp → load → split → train → evaluate → score → write |
| [etl/ml/data.py](../etl/ml/data.py) | `load_fact_data()` with LEFT JOIN on `staging.post_nlp_features` |
| [etl/ml/splits.py](../etl/ml/splits.py) | Time-based holdout (no shuffled k-fold) |
| [etl/ml/features.py](../etl/ml/features.py) | One-hot + PCA(5), fit on train only |
| [etl/ml/metrics.py](../etl/ml/metrics.py) | `train_`/`holdout_` prefixed metrics |
| [etl/ml/models/engagement.py](../etl/ml/models/engagement.py) | LightGBM + conformal intervals + SHAP |
| [etl/ml/models/performance.py](../etl/ml/models/performance.py) | RF + isotonic calibration |
| [etl/ml/models/impressions.py](../etl/ml/models/impressions.py) | RF on metadata (no leakage) |
| [etl/ml/models/anomaly.py](../etl/ml/models/anomaly.py) | Residual z-score → VIRAL/UNDERPERFORMED/DATA_QUALITY |
| [etl/ml/models/trend.py](../etl/ml/models/trend.py) | Prophet + Tunisian holidays |
| [etl/ml/models/hashtag.py](../etl/ml/models/hashtag.py) | Graph features (PageRank/betweenness/Louvain) |
| [etl/ml/nlp_features.py](../etl/ml/nlp_features.py) | Multilingual sentiment + embeddings cache |
| [etl/ml/graph_features.py](../etl/ml/graph_features.py) | Hashtag co-occurrence graph |
| [etl/ml/backtest.py](../etl/ml/backtest.py) | Matched-cohort counterfactual lift + bootstrap CI |
| [etl/ml/feature_store.py](../etl/ml/feature_store.py) | Wide feature snapshot per (post, version) |
| [etl/ml/drift.py](../etl/ml/drift.py) | PSI + KS + chi-square vs fixed baseline |
| [etl/ml/bakeoff.py](../etl/ml/bakeoff.py) | Multi-algorithm selection → active_algorithm.yaml |
| [etl/ml/mlflow_setup.py](../etl/ml/mlflow_setup.py) | Tracking + registry + alias promotion |
| [etl/ml/writers.py](../etl/ml/writers.py) | History-preserving upserts (composite PK) |
| [etl/ml/ddl.py](../etl/ml/ddl.py) | All `ml_*` DDL + migrations |
