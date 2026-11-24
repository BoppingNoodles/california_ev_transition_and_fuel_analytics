"""Tests for siting-model folds, metrics and models."""
import numpy as np
import pandas as pd
import pytest

from analysis.siting_model import (
    chance_metrics,
    county_folds,
    evaluate,
    evaluate_baselines,
    fold_balance,
    ranking_metrics,
)


@pytest.fixture
def frame():
    """600 tracts in 30 counties of uneven size, ~12% positives, one informative feature."""
    rng = np.random.default_rng(0)
    sizes = rng.integers(5, 40, 30)
    counties = np.repeat([f"06{k:03d}" for k in range(30)], sizes)[:600]
    counties = np.concatenate([counties, np.repeat("06999", 600 - len(counties))])
    signal = rng.normal(size=600)
    y = (signal + rng.normal(scale=1.2, size=600) > 1.6).astype(int)
    return pd.DataFrame({
        "county_fips": counties,
        "y": y,
        "signal": signal,
        "noise": rng.normal(size=600),
        "desert_score": rng.uniform(0, 100, 600),
    })


def test_county_folds_never_share_a_county(frame):
    folds = county_folds(frame)
    assert len(folds) == 5
    seen = []
    for train_idx, test_idx in folds:
        train_c = set(frame["county_fips"].iloc[train_idx])
        test_c = set(frame["county_fips"].iloc[test_idx])
        assert not train_c & test_c
        seen.extend(test_idx)
    assert sorted(seen) == list(range(len(frame)))  # every row tested exactly once


def test_fold_balance_reports_each_fold(frame):
    bal = fold_balance(frame, county_folds(frame))
    assert bal["tracts"].sum() == len(frame)
    assert bal["positives"].sum() == frame["y"].sum()
    assert bal["largest_county_share"].between(0, 1).all()


def test_ranking_metrics_perfect_and_reversed():
    y = np.array([1, 1, 0, 0, 0, 0, 0, 0, 0, 0])
    perfect = ranking_metrics(y, np.arange(10)[::-1], ks=(2,))
    assert perfect["roc_auc"] == 1.0 and perfect["precision@2"] == 1.0
    assert perfect["lift@2"] == pytest.approx(5.0)
    assert perfect["recall_top10pct"] == 0.5  # top 1 of 10 rows holds 1 of 2 positives
    reversed_ = ranking_metrics(y, np.arange(10), ks=(2,))
    assert reversed_["roc_auc"] == 0.0


def test_chance_metrics_match_base_rate(frame):
    m = chance_metrics(frame["y"])
    assert m["pr_auc"] == pytest.approx(frame["y"].mean())
    assert m["lift@100"] == 1.0


def test_evaluate_has_pooled_and_fold_rows(frame):
    folds = county_folds(frame)
    out = evaluate(frame["y"], frame["signal"], folds, model="signal")
    assert list(out["scope"]) == ["pooled"] + [f"fold_{k}" for k in range(5)]
    assert (out["model"] == "signal").all()
    assert out.loc[0, "roc_auc"] > 0.7  # informative feature ranks well
    assert "brier" not in out.columns


def test_baselines(frame):
    out = evaluate_baselines(frame, folds=county_folds(frame), snapshot="test")
    pooled = out[out["scope"] == "pooled"].set_index("model")
    assert set(pooled.index) == {"chance", "desert_score"}
    assert pooled.loc["chance", "roc_auc"] == 0.5
    assert (out["snapshot"] == "test").all()


FEATS = ["signal", "noise"]


def test_oof_predict_covers_every_row(frame):
    from analysis.siting_model import feature_matrix, make_logreg, oof_predict

    folds = county_folds(frame)
    pred = oof_predict(make_logreg, feature_matrix(frame, FEATS), frame["y"], folds)
    assert not np.isnan(pred).any()
    assert ranking_metrics(frame["y"], pred)["roc_auc"] > 0.7


def test_lightgbm_is_deterministic(frame):
    from analysis.siting_model import feature_matrix, make_lgbm, oof_predict

    folds = county_folds(frame)
    X = feature_matrix(frame, FEATS)
    a = oof_predict(lambda: make_lgbm(n_estimators=50, num_leaves=7), X, frame["y"], folds)
    b = oof_predict(lambda: make_lgbm(n_estimators=50, num_leaves=7), X, frame["y"], folds)
    np.testing.assert_array_equal(a, b)


def test_county_folds_are_deterministic(frame):
    a = [t.tolist() for _, t in county_folds(frame)]
    b = [t.tolist() for _, t in county_folds(frame)]
    assert a == b


def test_tune_returns_a_grid_point(frame):
    from analysis.siting_model import tune

    grid = [{"C": 0.01}, {"C": 1.0}]
    best, results = tune("logreg", frame, FEATS, grid=grid)
    assert best in grid
    assert len(results) == 2 and results["pr_auc"].is_monotonic_decreasing


def test_logreg_handles_missing_values(frame):
    from analysis.siting_model import fit_model

    df = frame.copy()
    df.loc[::7, "signal"] = np.nan
    model = fit_model("logreg", {"C": 1.0}, df, FEATS)
    assert np.isfinite(model.predict_proba(df[FEATS])[:, 1]).all()


def test_add_flags_definitions():
    from analysis.siting_model import add_flags

    pred = pd.DataFrame({
        "y": [0, 1] + [0] * 18,
        "oof_lightgbm": np.linspace(1, 0, 20),  # rows 0-1 are the top decile
        "desert_score": np.linspace(0, 100, 20),  # rows 18-19 are the top decile
    })
    out = add_flags(pred)
    assert out["operator_pattern_gap"].tolist() == [True] + [False] * 19  # top decile, no new DCFC
    assert out["equity_gap"].tolist() == [False] * 18 + [True, True]     # underserved, low probability


def test_shap_values_binary_shape(frame):
    from analysis.siting_model import feature_matrix, fit_model, shap_values_binary

    model = fit_model("lightgbm", {"n_estimators": 30, "num_leaves": 4}, frame, FEATS)
    X = feature_matrix(frame, FEATS)
    sv = shap_values_binary(model, X)
    assert sv.shape == X.shape
    # The informative feature matters more than noise
    assert np.abs(sv[:, 0]).mean() > np.abs(sv[:, 1]).mean()
