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


def test_evaluate_handles_nan_probabilities(frame):
    folds = county_folds(frame)
    scores = np.where(np.arange(len(frame)) % 10 == 0, np.nan, 0.25)
    out = evaluate(frame["y"], scores, folds, is_probability=True, model="nan_test")
    assert out["brier"].notna().all()

    all_nan = np.full(len(frame), np.nan)
    out_nan = evaluate(frame["y"], all_nan, is_probability=True, model="all_nan")
    assert np.isnan(out_nan.loc[0, "brier"])


def test_run_experiment_outer_merge_backfills_county_fips_and_nullable_rank(monkeypatch):
    from pathlib import Path
    import geopandas as gpd
    from shapely.geometry import LineString, Point, box
    import analysis.siting_model as sm

    size = 5_000
    tracts = gpd.GeoDataFrame(
        [
            {
                "GEOID": f"06{c:03d}{k:06d}",
                "ALAND": size ** 2,
                "geometry": box(c * size, k * size, (c + 1) * size, (k + 1) * size),
            }
            for c in range(1, 11)
            for k in range(3)
        ],
        crs="EPSG:3310",
    )

    def make_demo(pop_overrides):
        pops = np.full(len(tracts), 2500.0)
        for idx, val in pop_overrides.items():
            pops[idx] = val
        return pd.DataFrame({
            "GEOID": tracts["GEOID"],
            "NAME": [f"Tract {i}, County{i // 3}, California" for i in range(len(tracts))],
            "total_population": pops,
            "median_income": np.linspace(40_000, 120_000, len(tracts)),
            "total_households": (pops / 2.5).round(),
            "no_vehicle_households": (pops / 25.0).round(),
        })

    # Place pre-cutoff, 2021-2022, 2023-2024, and 2025 DCFC stations across distinct counties
    stations = gpd.GeoDataFrame(
        [
            {"station_id": i + 1, "open_date": dt, "dcfc_ports": 4, "level1_ports": 0,
             "level2_ports": 2, "total_ev_ports": 6,
             "geometry": Point(c * size + 2500, 2500)}
            for i, (c, dt) in enumerate([
                (1, "2019-06-01"), (2, "2021-05-01"), (3, "2021-08-01"), (4, "2022-02-01"),
                (5, "2022-04-01"), (6, "2022-09-01"), (7, "2023-03-01"), (8, "2023-09-01"),
                (9, "2024-04-01"), (10, "2024-08-01"), (3, "2024-10-01"), (4, "2025-01-15"),
                (5, "2025-06-01"),
            ])
        ],
        crs="EPSG:3310",
    )
    gas = gpd.GeoDataFrame(
        {"station_id": [1, 2]},
        geometry=[Point(7500, 2500), Point(17500, 2500)],
        crs="EPSG:3310",
    )
    highways = gpd.GeoDataFrame(geometry=[LineString([(5_000, 2500), (55_000, 2500)])], crs="EPSG:3310")

    # Tract 0: 0 pop in 2022 -> populated in 2024 (s_now-only); Tract 1: populated in 2022 -> 0 pop in 2024
    demo_22 = make_demo({0: 0.0})
    demo_24 = make_demo({1: 0.0})
    base_inputs = {"tracts": tracts, "stations": stations, "gas": gas, "highways": highways,
                   "centroids_path": Path("does-not-exist.csv")}
    inputs = {
        2020: {**base_inputs, "demographics": make_demo({})},
        2021: {**base_inputs, "demographics": demo_22},
        2022: {**base_inputs, "demographics": demo_22},
        2024: {**base_inputs, "demographics": demo_24},
    }

    monkeypatch.setitem(sm.MODEL_GRIDS, "logreg", [{"C": 1.0}])
    monkeypatch.setitem(sm.MODEL_GRIDS, "lightgbm", [{"n_estimators": 10, "num_leaves": 4, "min_child_samples": 2}])
    res = sm.run_experiment("2026-01-01", "2026-01-01", inputs)
    pred = res["predictions"].set_index("GEOID")

    assert pred["county_fips"].notna().all()
    assert pred["forecast_rank"].dtype == pd.Int64Dtype()
    assert pd.isna(pred.loc[tracts.loc[1, "GEOID"], "forecast_rank"])
    assert pred.loc[tracts.loc[0, "GEOID"], "county_fips"] == tracts.loc[0, "GEOID"][:5]
