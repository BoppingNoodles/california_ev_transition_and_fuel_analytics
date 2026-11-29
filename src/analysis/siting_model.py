"""
DC fast charger siting model: evaluation helpers, baselines, models and outputs.

Validation is grouped by county (StratifiedGroupKFold) so a model is never
scored on a county it was trained on. Headline metrics are computed on the
pooled out-of-fold predictions; per-fold values show the spread.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold

sys.path.append(str(Path(__file__).resolve().parents[1]))

SEED = 42
N_SPLITS = 5
TOP_KS = (100, 500)


# ---------------------------------------------------------------------------
# Folds
# ---------------------------------------------------------------------------
def county_folds(frame: pd.DataFrame, label: str = "y", n_splits: int = N_SPLITS, seed: int = SEED,
                 group_col: str = "county_fips") -> list[tuple[np.ndarray, np.ndarray]]:
    """County-grouped folds, stratified on the label so positive rates stay similar across folds."""
    splitter = StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=seed)
    return list(splitter.split(frame, frame[label], groups=frame[group_col]))


def fold_balance(frame: pd.DataFrame, folds, label: str = "y", group_col: str = "county_fips") -> pd.DataFrame:
    """Per-fold size, county count, positive rate and largest county share of the test fold."""
    rows = []
    for k, (_, test_idx) in enumerate(folds):
        test = frame.iloc[test_idx]
        sizes = test[group_col].value_counts()
        rows.append({
            "fold": k,
            "tracts": len(test),
            "counties": test[group_col].nunique(),
            "positives": int(test[label].sum()),
            "positive_rate": test[label].mean(),
            "largest_county": sizes.index[0],
            "largest_county_share": sizes.iloc[0] / len(test),
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def ranking_metrics(y, score, ks=TOP_KS) -> dict:
    """
    Threshold-free ranking quality. Higher `score` = more likely positive.

    - roc_auc, pr_auc (average precision)
    - precision@k and lift@k (precision@k / base rate) for each k
    - recall_top10pct: share of all positives captured in the top 10% of tracts
    """
    y = np.asarray(y).astype(int)
    score = np.asarray(score, dtype=float)
    ok = ~np.isnan(score)
    y, score = y[ok], score[ok]
    base = y.mean()
    order = np.argsort(-score, kind="mergesort")
    out = {"n": len(y), "positives": int(y.sum()), "base_rate": base,
           "roc_auc": roc_auc_score(y, score) if 0 < y.sum() < len(y) else np.nan,
           "pr_auc": average_precision_score(y, score) if y.sum() > 0 else np.nan}
    for k in ks:
        if k <= len(y):
            p = y[order[:k]].mean()
            out[f"precision@{k}"] = p
            out[f"lift@{k}"] = p / base if base > 0 else np.nan
    top = max(1, int(round(0.10 * len(y))))
    out["recall_top10pct"] = y[order[:top]].sum() / y.sum() if y.sum() > 0 else np.nan
    return out


def chance_metrics(y, ks=TOP_KS) -> dict:
    """Expected metrics of a random ranking (the no-skill baseline)."""
    y = np.asarray(y).astype(int)
    base = y.mean()
    out = {"n": len(y), "positives": int(y.sum()), "base_rate": base, "roc_auc": 0.5, "pr_auc": base}
    for k in ks:
        if k <= len(y):
            out[f"precision@{k}"] = base
            out[f"lift@{k}"] = 1.0
    out["recall_top10pct"] = 0.10
    return out


def _brier(y: np.ndarray, score: np.ndarray) -> float:
    ok = ~np.isnan(score)
    return float(brier_score_loss(y[ok], score[ok])) if ok.any() else np.nan


def evaluate(y, score, folds=None, is_probability: bool = False, **tags) -> pd.DataFrame:
    """
    Metrics for one score vector: a 'pooled' row plus one row per fold (if
    folds given). Brier score is added only for calibrated probabilities.
    `tags` (e.g. model=, snapshot=, target=) are copied onto every row.
    """
    y = np.asarray(y).astype(int)
    score = np.asarray(score, dtype=float)
    rows = [{"scope": "pooled", **ranking_metrics(y, score)}]
    if is_probability:
        rows[0]["brier"] = _brier(y, score)
    for k, (_, test_idx) in enumerate(folds or []):
        row = {"scope": f"fold_{k}", **ranking_metrics(y[test_idx], score[test_idx], ks=(100,))}
        if is_probability:
            row["brier"] = _brier(y[test_idx], score[test_idx])
        rows.append(row)
    return pd.DataFrame([{**tags, **r} for r in rows])


def evaluate_baselines(frame: pd.DataFrame, label: str = "y", folds=None, **tags) -> pd.DataFrame:
    """Chance and as-of desert-score baselines. The raw desert score is used as
    the ranking (higher = more underserved), so its AUC may fall below 0.5."""
    chance = pd.DataFrame([{**tags, "model": "chance", "scope": "pooled", **chance_metrics(frame[label])}])
    desert = evaluate(frame[label], frame["desert_score"], folds, model="desert_score", **tags)
    return pd.concat([chance, desert], ignore_index=True)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
# Skewed non-negative features, log1p-transformed for logistic regression only
# (trees are insensitive to monotonic transforms).
LOG_FEATURES = [
    "total_population", "total_households", "level2_ports", "dcfc_ports", "ports_per_sq_km",
    "nearest_dcfc_km", "dcfc_stations_within_5km", "dcfc_stations_within_10km",
    "gas_station_count", "gas_access_count_2km", "nearest_highway_km", "tract_area_sq_km",
]

# Grids extend toward strong regularization: on the 2020 snapshot (485
# positives) the simplest settings won at the edge of a narrower grid.
LOGREG_GRID = [{"C": c} for c in (0.0003, 0.001, 0.003, 0.01, 0.1, 1.0)]
LGBM_GRID = [
    {"num_leaves": nl, "learning_rate": 0.03, "n_estimators": ne, "min_child_samples": mcs}
    for nl in (4, 7, 15)
    for ne in (100, 200, 400)
    for mcs in (20, 50, 100)
]


def feature_matrix(frame: pd.DataFrame, features: list[str]) -> pd.DataFrame:
    return frame[features].apply(pd.to_numeric, errors="coerce").astype(float)


def _log1p_skewed(X: pd.DataFrame) -> pd.DataFrame:
    X = X.copy()
    cols = [c for c in LOG_FEATURES if c in X.columns]
    X[cols] = np.log1p(X[cols].clip(lower=0))
    return X


def make_logreg(C: float = 1.0):
    """Log-transform skewed features, impute medians, standardize, then an
    unweighted logistic regression (no class weighting, so probabilities
    stay calibrated)."""
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import FunctionTransformer, StandardScaler

    return Pipeline([
        ("log", FunctionTransformer(_log1p_skewed)),
        ("impute", SimpleImputer(strategy="median")),
        ("scale", StandardScaler()),
        ("clf", LogisticRegression(C=C, max_iter=5000)),
    ])


def make_lgbm(**params):
    """LightGBM with deterministic, row-wise training and a fixed thread count
    so results are reproducible. No class reweighting."""
    from lightgbm import LGBMClassifier

    defaults = {
        "objective": "binary",
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.8,
        "random_state": SEED,
        "deterministic": True,
        "force_row_wise": True,
        "n_jobs": 4,
        "verbose": -1,
    }
    return LGBMClassifier(**{**defaults, **params})


MODEL_FACTORIES = {"logreg": make_logreg, "lightgbm": make_lgbm}
MODEL_GRIDS = {"logreg": LOGREG_GRID, "lightgbm": LGBM_GRID}


def oof_predict(factory, X: pd.DataFrame, y, folds) -> np.ndarray:
    """Out-of-fold predicted probabilities: each row is predicted by a model
    that never saw its county."""
    y = np.asarray(y).astype(int)
    pred = np.full(len(y), np.nan)
    for train_idx, test_idx in folds:
        model = factory()
        model.fit(X.iloc[train_idx], y[train_idx])
        pred[test_idx] = model.predict_proba(X.iloc[test_idx])[:, 1]
    return pred


def tune(model: str, frame: pd.DataFrame, features: list[str], label: str = "y",
         grid: list[dict] | None = None) -> tuple[dict, pd.DataFrame]:
    """
    Picks hyperparameters by pooled out-of-fold PR-AUC with county-grouped CV
    on `frame`. Call this on the 2020 backtest snapshot only, then freeze the
    winner, so the reported 2022 metrics are not optimistically biased.
    """
    grid = grid if grid is not None else MODEL_GRIDS[model]
    factory = MODEL_FACTORIES[model]
    X, y = feature_matrix(frame, features), frame[label].to_numpy()
    folds = county_folds(frame, label=label)
    rows = []
    for i, params in enumerate(grid):
        pred = oof_predict(lambda: factory(**params), X, y, folds)
        rows.append({"grid_index": i, **params,
                     "pr_auc": average_precision_score(y, pred), "roc_auc": roc_auc_score(y, pred)})
    results = pd.DataFrame(rows).sort_values("pr_auc", ascending=False, kind="mergesort").reset_index(drop=True)
    best = dict(grid[int(results.loc[0, "grid_index"])])
    return best, results


def fit_model(model: str, params: dict, frame: pd.DataFrame, features: list[str], label: str = "y"):
    est = MODEL_FACTORIES[model](**params)
    est.fit(feature_matrix(frame, features), frame[label].to_numpy().astype(int))
    return est


# ---------------------------------------------------------------------------
# Experiment, explanation and outputs
# ---------------------------------------------------------------------------
MAIN_CUTOFF = "2022-12-31"
SHORT_LABEL_END = "2024-12-31"  # equal-length (2-year) comparison window
BACKTEST_CUTOFF, BACKTEST_LABEL_END = "2020-12-31", "2022-12-31"
FINAL_MODEL = "lightgbm"


def add_flags(pred: pd.DataFrame, proba_col: str = "oof_lightgbm") -> pd.DataFrame:
    """
    - operator_pattern_gap: out-of-fold probability in the top decile but no
      new DCFC (looks like where operators build, yet they didn't). Not an
      equity measure.
    - equity_gap: as-of desert score in the top decile (underserved) and
      out-of-fold probability in the bottom half (operators unlikely to come).
    """
    pred = pred.copy()
    p = pred[proba_col]
    pred["operator_pattern_gap"] = (p >= p.quantile(0.9)) & (pred["y"] == 0)
    pred["equity_gap"] = (pred["desert_score"] >= pred["desert_score"].quantile(0.9)) & (p <= p.median())
    return pred


def shap_values_binary(model, X: pd.DataFrame) -> np.ndarray:
    """SHAP values for the positive class, handling the list-of-arrays,
    3-D and 2-D output formats that different shap versions return."""
    import warnings

    import shap

    with warnings.catch_warnings():
        # shap >= 0.45 warns that LightGBM binary output format changed; handled below
        warnings.filterwarnings("ignore", message="LightGBM binary classifier with TreeExplainer")
        values = shap.TreeExplainer(model).shap_values(X)
    if isinstance(values, list):
        values = values[-1]
    values = np.asarray(values)
    if values.ndim == 3:
        values = values[..., -1]
    return values


def save_figures(s22: pd.DataFrame, oof: dict, final_model, features: list[str], figures_dir: Path):
    """PR curves, calibration curve and SHAP plots for the main snapshot.
    Returns (paths, shap importance table)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import shap
    from sklearn.calibration import calibration_curve
    from sklearn.metrics import precision_recall_curve

    figures_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    y = s22["y"].to_numpy()

    fig, ax = plt.subplots(figsize=(6, 5))
    curves = {"desert score (baseline)": s22["desert_score"].to_numpy(),
              **{f"{m} (out-of-fold)": p for m, p in oof.items()}}
    for name, score in curves.items():
        prec, rec, _ = precision_recall_curve(y, score)
        ax.plot(rec, prec, label=f"{name}  AP={average_precision_score(y, score):.3f}")
    ax.axhline(y.mean(), color="grey", ls="--", lw=1, label=f"chance  AP={y.mean():.3f}")
    ax.set(xlabel="Recall", ylabel="Precision", title="New DCFC station after 2022 (county-grouped CV)")
    ax.legend(fontsize=8)
    paths["pr_curve"] = figures_dir / "siting_pr_curve.png"
    fig.tight_layout()
    fig.savefig(paths["pr_curve"], dpi=150)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(5, 5))
    for m, p in oof.items():
        frac, mean_pred = calibration_curve(y, p, n_bins=10, strategy="quantile")
        ax.plot(mean_pred, frac, marker="o", label=m)
    ax.plot([0, 1], [0, 1], color="grey", ls="--", lw=1)
    ax.set(xlabel="Predicted probability", ylabel="Observed rate", title="Calibration (out-of-fold, 2022 snapshot)")
    ax.legend()
    paths["calibration"] = figures_dir / "siting_calibration.png"
    fig.tight_layout()
    fig.savefig(paths["calibration"], dpi=150)
    plt.close(fig)

    X = feature_matrix(s22, features)
    sv = shap_values_binary(final_model, X)
    shap.summary_plot(sv, X, show=False, max_display=len(features))
    paths["shap_summary"] = figures_dir / "siting_shap_summary.png"
    plt.savefig(paths["shap_summary"], dpi=150, bbox_inches="tight")
    plt.close("all")

    importance = (pd.DataFrame({"feature": features, "mean_abs_shap": np.abs(sv).mean(axis=0)})
                  .sort_values("mean_abs_shap", ascending=False, kind="mergesort").reset_index(drop=True))
    for feat in importance["feature"].head(3):
        shap.dependence_plot(feat, sv, X, show=False, interaction_index=None)
        paths[f"shap_dependence_{feat}"] = figures_dir / f"siting_shap_dependence_{feat}.png"
        plt.savefig(paths[f"shap_dependence_{feat}"], dpi=150, bbox_inches="tight")
        plt.close("all")
    return paths, importance


def run_experiment(main_label_end: str, forecast_cutoff: str, inputs_by_year: dict,
                   features: list[str] | None = None) -> dict:
    """
    Runs the full siting experiment and returns tables (no file I/O).

    inputs_by_year maps ACS year -> build_snapshot inputs (see
    siting_features.load_snapshot_inputs); years 2020, 2021, 2022 and 2024
    are used.
    """
    try:
        from .siting_features import FEATURES, LOCATION_FEATURES, build_snapshot, make_labels
    except ImportError:
        from siting_features import FEATURES, LOCATION_FEATURES, build_snapshot, make_labels  # type: ignore[no-redef]
    features = features or FEATURES

    def snapshot(year, cutoff, label_end):
        return build_snapshot(**inputs_by_year[year], cutoff=cutoff, label_end=label_end)

    s20 = snapshot(2020, BACKTEST_CUTOFF, BACKTEST_LABEL_END)
    s22 = snapshot(2022, MAIN_CUTOFF, main_label_end)
    s22 = make_labels(s22, inputs_by_year[2022]["tracts"], inputs_by_year[2022]["stations"],
                      MAIN_CUTOFF, SHORT_LABEL_END, suffix="_2yr")
    s22_acs21 = snapshot(2021, MAIN_CUTOFF, main_label_end)
    s_now = snapshot(2024, forecast_cutoff, None)

    # 1. Tune on the 2020 snapshot only, then freeze
    params, tuning = {}, []
    for m in MODEL_FACTORIES:
        params[m], res = tune(m, s20, features)
        tuning.append(res.assign(model=m))
        print(f"Tuned {m} on the 2020 snapshot: {params[m]}")

    metrics = []
    folds = county_folds(s22, "y")
    balance = fold_balance(s22, folds)
    X22 = feature_matrix(s22, features)
    tag = dict(snapshot="2022", validation="county_cv")

    # 2. Main snapshot: baselines and models, pooled and per fold
    metrics.append(evaluate_baselines(s22, "y", folds, target="y", **tag))
    oof = {}
    for m in MODEL_FACTORIES:
        oof[m] = oof_predict(lambda: MODEL_FACTORIES[m](**params[m]), X22, s22["y"], folds)
        metrics.append(evaluate(s22["y"], oof[m], folds, is_probability=True, model=m, target="y", **tag))

    # 3. Target variants and sensitivity runs (LightGBM vs baselines, pooled)
    def lgbm():
        return make_lgbm(**params["lightgbm"])

    variants = {
        "y_dedup": (s22, "y_dedup", features),
        "y_2yr": (s22, "y_2yr", features),
        "y_first": (s22[s22["dcfc_ports"] == 0].reset_index(drop=True), "y_first", features),
        "y|with_latlon": (s22, "y", features + LOCATION_FEATURES),
        "y|acs2021": (s22_acs21, "y", features),
    }
    for name, (frame, label, feats) in variants.items():
        v_folds = county_folds(frame, label)
        pred = oof_predict(lgbm, feature_matrix(frame, feats), frame[label], v_folds)
        metrics.append(evaluate(frame[label], pred, None, is_probability=True, model="lightgbm", target=name, **tag))
        metrics.append(evaluate_baselines(frame, label, None, target=name, **tag).query("scope == 'pooled'"))

    # 4. Forward backtest: train on the 2020 snapshot, test on 2022 (both windows)
    bt = dict(snapshot="2020->2022", validation="forward_backtest")
    for m in MODEL_FACTORIES:
        pred = fit_model(m, params[m], s20, features).predict_proba(X22)[:, 1]
        for label in ("y", "y_2yr"):
            metrics.append(evaluate(s22[label], pred, None, model=m, target=label, **bt))
    for label in ("y", "y_2yr"):
        metrics.append(evaluate_baselines(s22, label, None, target=label, **bt).query("scope == 'pooled'"))

    # 5. Final model on all of the 2022 snapshot; forecast from the latest snapshot.
    # 2026 supply is far beyond the 2022 training range, so forecast_proba is
    # meant as a ranking, not a calibrated probability.
    final = fit_model(FINAL_MODEL, params[FINAL_MODEL], s22, features)
    s_now = s_now.assign(forecast_proba=final.predict_proba(feature_matrix(s_now, features))[:, 1])
    s_now["forecast_rank"] = s_now["forecast_proba"].rank(ascending=False, method="first").astype(int)

    keep = ["GEOID", "county", "county_fips", "total_population", "dcfc_ports", "desert_score",
            "y", "y_2yr", "y_dedup", "y_first", "new_dcfc_stations"]
    pred = s22[keep].rename(columns={"dcfc_ports": "dcfc_ports_2022", "desert_score": "desert_score_2022"})
    for m, p in oof.items():
        pred[f"oof_{m}"] = p
    pred = add_flags(pred.rename(columns={"desert_score_2022": "desert_score"}), "oof_lightgbm") \
        .rename(columns={"desert_score": "desert_score_2022"})
    now = s_now[["GEOID", "county", "forecast_proba", "forecast_rank", "dcfc_ports"]] \
        .rename(columns={"dcfc_ports": "dcfc_ports_now", "county": "county_now"})
    pred = pred.merge(now, on="GEOID", how="outer")
    pred["county"] = pred["county"].combine_first(pred.pop("county_now"))
    pred["county_fips"] = pred["county_fips"].fillna(pred["GEOID"].astype(str).str[:5])
    pred["forecast_rank"] = pred["forecast_rank"].astype("Int64")
    for flag in ("operator_pattern_gap", "equity_gap"):  # tracts only in the forecast snapshot
        pred[flag] = pred[flag].astype("boolean").fillna(False).astype(bool)
    pred = pred.sort_values("oof_lightgbm", ascending=False, kind="mergesort", na_position="last").reset_index(drop=True)

    return {
        "metrics": pd.concat(metrics, ignore_index=True),
        "fold_balance": balance,
        "tuning": pd.concat(tuning, ignore_index=True),
        "params": params,
        "predictions": pred,
        "final_model": final,
        "oof": oof,
        "s22": s22,
        "features": features,
    }


def run_and_export() -> dict:
    """Loads real inputs, runs the experiment, and writes tables, figures and the model."""
    import geopandas as gpd
    import joblib

    from config import FIGURES_DIR, MODELS_DIR, PROCESSED_DIR, TABLES_DIR
    try:
        from .siting_features import load_snapshot_inputs
    except ImportError:
        from siting_features import load_snapshot_inputs  # type: ignore[no-redef]

    ev = gpd.read_parquet(PROCESSED_DIR / "ev_stations_history.parquet", columns=["source_snapshot_date", "geometry"])
    snapshot_date = str(ev["source_snapshot_date"].max())
    print(f"AFDC snapshot date: {snapshot_date}")

    inputs = {year: load_snapshot_inputs(year) for year in (2020, 2021, 2022, 2024)}
    result = run_experiment(snapshot_date, snapshot_date, inputs)

    TABLES_DIR.mkdir(parents=True, exist_ok=True)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    result["metrics"].to_csv(TABLES_DIR / "siting_model_metrics.csv", index=False)
    result["fold_balance"].to_csv(TABLES_DIR / "siting_fold_balance.csv", index=False)
    result["tuning"].to_csv(TABLES_DIR / "siting_tuning.csv", index=False)
    result["predictions"].to_csv(TABLES_DIR / "siting_predictions.csv", index=False)
    joblib.dump({"model": result["final_model"], "features": result["features"], "params": result["params"],
                 "trained_on": f"cutoff {MAIN_CUTOFF}, labels to {snapshot_date}"},
                MODELS_DIR / "siting_model.joblib")

    _, importance = save_figures(result["s22"], result["oof"], result["final_model"], result["features"], FIGURES_DIR)
    importance.to_csv(TABLES_DIR / "siting_shap_importance.csv", index=False)
    result["shap_importance"] = importance

    m = result["metrics"]
    cols = ["snapshot", "validation", "model", "roc_auc", "pr_auc", "precision@100", "lift@100", "recall_top10pct"]
    print("\nHeadline metrics (target: new DCFC station after the cutoff):")
    print(m[(m.scope == "pooled") & (m.target == "y")][cols].round(3).to_string(index=False))
    flags = result["predictions"]
    print(f"\nFlags: operator_pattern_gap={int(flags['operator_pattern_gap'].sum())}, "
          f"equity_gap={int(flags['equity_gap'].sum())}")
    print(f"Saved tables to {TABLES_DIR}, figures to {FIGURES_DIR}, model to {MODELS_DIR}")
    return result


if __name__ == "__main__":
    run_and_export()
