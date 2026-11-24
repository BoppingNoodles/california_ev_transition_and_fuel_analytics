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
        rows[0]["brier"] = brier_score_loss(y, score)
    for k, (_, test_idx) in enumerate(folds or []):
        row = {"scope": f"fold_{k}", **ranking_metrics(y[test_idx], score[test_idx], ks=(100,))}
        if is_probability:
            row["brier"] = brier_score_loss(y[test_idx], score[test_idx])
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
