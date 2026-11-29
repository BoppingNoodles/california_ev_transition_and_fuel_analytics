"""Tests for the as-of siting snapshots (synthetic EPSG:3310 data)."""
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import LineString, Point, box

from analysis.siting_features import FEATURES, build_snapshot, make_labels, stations_as_of

CRS = "EPSG:3310"
SIZE = 5_000
NO_CENTROIDS = Path("does-not-exist.csv")
CUTOFF = "2022-12-31"
LABEL_END = "2026-11-23"


@pytest.fixture
def siting_tracts():
    """6x6 grid of 5 km tracts across three counties (columns 0-1, 2-3, 4-5)."""
    rows = []
    for i in range(6):
        county = ["001", "013", "075"][i // 2]
        for j in range(6):
            rows.append({
                "GEOID": f"06{county}{i * 6 + j:06d}",
                "ALAND": SIZE ** 2,
                "geometry": box(i * SIZE, j * SIZE, (i + 1) * SIZE, (j + 1) * SIZE),
            })
    return gpd.GeoDataFrame(rows, crs=CRS)


@pytest.fixture
def siting_demographics(siting_tracts):
    rng = np.random.default_rng(7)
    n = len(siting_tracts)
    pop = rng.integers(800, 9000, n).astype(float)
    pop[-1] = 0  # one unpopulated tract
    households = (pop / 2.6).round()
    return pd.DataFrame({
        "GEOID": siting_tracts["GEOID"],
        "NAME": [f"Census Tract {k}, Alameda County, California" for k in range(n)],
        "total_population": pop,
        "median_income": rng.integers(30_000, 160_000, n).astype(float),
        "total_households": households,
        "no_vehicle_households": (households * rng.uniform(0, 0.2, n)).round(),
    })


def _station(sid, x, y, open_date, dcfc=0, l2=2):
    return {"station_id": sid, "open_date": open_date, "dcfc_ports": dcfc, "level1_ports": 0,
            "level2_ports": l2, "total_ev_ports": dcfc + l2, "geometry": Point(x, y)}


@pytest.fixture
def siting_stations():
    rows = [
        _station(1, 2_500, 2_500, "2019-05-01", dcfc=4),    # tract (0,0): DCFC before cutoff
        _station(2, 2_520, 2_500, "2024-03-01", dcfc=6),    # tract (0,0): 20 m from #1 -> relisting
        _station(3, 12_500, 12_500, "2023-06-01", dcfc=2),  # tract (2,2): first-ever DCFC
        _station(4, 27_500, 7_500, "2025-01-15", dcfc=1),   # tract (5,1): first-ever DCFC
        _station(5, 7_500, 22_500, "2021-02-01", dcfc=0),   # L2 only, before cutoff
        _station(6, 17_500, 2_500, "2024-07-01", dcfc=0),   # L2 only, after cutoff: never a label
        _station(7, 22_500, 17_500, "2027-01-01", dcfc=3),  # after label_end: ignored
    ]
    return gpd.GeoDataFrame(rows, crs=CRS)


@pytest.fixture
def siting_gas():
    rng = np.random.default_rng(3)
    xy = rng.uniform(0, 6 * SIZE, size=(60, 2))
    return gpd.GeoDataFrame({"station_id": np.arange(len(xy))},
                            geometry=[Point(x, y) for x, y in xy], crs=CRS)


@pytest.fixture
def siting_highways():
    return gpd.GeoDataFrame(geometry=[LineString([(0, 15_000), (30_000, 15_000)])], crs=CRS)


@pytest.fixture
def snapshot(siting_tracts, siting_demographics, siting_stations, siting_gas, siting_highways):
    return build_snapshot(siting_tracts, siting_demographics, siting_stations, siting_gas, siting_highways,
                          cutoff=CUTOFF, label_end=LABEL_END, centroids_path=NO_CENTROIDS)


def _row(frame, i, j):
    county = ["001", "013", "075"][i // 2]
    return frame.set_index("GEOID").loc[f"06{county}{i * 6 + j:06d}"]


def test_snapshot_has_features_and_excludes_unpopulated(snapshot, siting_tracts):
    for col in FEATURES + ["y", "y_dedup", "y_first", "desert_score", "county_fips"]:
        assert col in snapshot.columns, col
    assert len(snapshot) == len(siting_tracts) - 1
    assert snapshot["county_fips"].nunique() == 3


def test_labels(snapshot):
    assert _row(snapshot, 0, 0)["y"] == 1           # new DCFC (#2) ...
    assert _row(snapshot, 0, 0)["y_dedup"] == 0     # ... but it is within 50 m of #1
    assert _row(snapshot, 0, 0)["y_first"] == 0     # already had DCFC
    assert _row(snapshot, 2, 2)["y"] == 1 and _row(snapshot, 2, 2)["y_first"] == 1
    assert _row(snapshot, 5, 1)["y"] == 1
    assert _row(snapshot, 3, 0)["y"] == 0           # L2-only station after cutoff
    assert _row(snapshot, 4, 3)["y"] == 0           # DCFC after label_end
    assert snapshot["y"].sum() == 3


def test_features_are_as_of_cutoff(snapshot):
    assert _row(snapshot, 0, 0)["dcfc_ports"] == 4  # station #2 (2024) not counted
    assert _row(snapshot, 2, 2)["dcfc_ports"] == 0
    assert _row(snapshot, 1, 4)["level2_ports"] == 2
    # Only station #1 is a DCFC at the cutoff
    assert snapshot["dcfc_stations_within_10km"].max() >= 1
    assert snapshot["nearest_dcfc_km"].notna().all()


def test_no_leakage_from_post_cutoff_stations(siting_tracts, siting_demographics, siting_stations,
                                              siting_gas, siting_highways):
    """Adding stations after the cutoff may change labels but never any feature."""
    extra = gpd.GeoDataFrame([
        _station(100, 7_400, 7_600, "2023-02-01", dcfc=8),
        _station(101, 23_000, 26_000, "2025-09-09", dcfc=2, l2=10),
    ], crs=CRS)
    more = pd.concat([siting_stations, extra], ignore_index=True)
    args = (siting_tracts, siting_demographics)
    kw = dict(gas=siting_gas, highways=siting_highways, cutoff=CUTOFF, label_end=LABEL_END, centroids_path=NO_CENTROIDS)
    a = build_snapshot(*args, stations=siting_stations, **kw).set_index("GEOID")
    b = build_snapshot(*args, stations=more, **kw).set_index("GEOID")
    pd.testing.assert_frame_equal(a[FEATURES + ["desert_score"]], b[FEATURES + ["desert_score"]])
    assert b["y"].sum() > a["y"].sum()


def test_forecast_snapshot_has_no_labels(siting_tracts, siting_demographics, siting_stations, siting_gas, siting_highways):
    frame = build_snapshot(siting_tracts, siting_demographics, siting_stations, siting_gas, siting_highways,
                           cutoff=LABEL_END, centroids_path=NO_CENTROIDS)
    assert "y" not in frame.columns
    # By the later cutoff the 2023-2025 DCFC stations count as existing supply
    assert _row(frame, 2, 2)["dcfc_ports"] == 2


def test_make_labels_window_suffix(snapshot, siting_tracts, siting_stations):
    short = make_labels(snapshot, siting_tracts, siting_stations, CUTOFF, "2023-12-31", suffix="_2023")
    assert short["y_2023"].sum() == 1  # only station #3 opened in 2023
    assert (short["y_2023"] <= short["y"]).all()


def test_stations_as_of_is_inclusive(siting_stations):
    assert set(stations_as_of(siting_stations, "2021-02-01")["station_id"]) == {1, 5}


def test_income_is_percentile_within_snapshot(snapshot):
    assert snapshot["median_income_pctile"].between(0, 1).all()
    assert snapshot["zero_vehicle_share"].between(0, 1).all()


def test_make_labels_handles_int_geoid_and_duplicate_station_index(
    siting_tracts, siting_demographics, siting_stations, siting_gas, siting_highways
):
    int_tracts = siting_tracts.copy()
    int_tracts["GEOID"] = int_tracts["GEOID"].astype("int64")
    int_demo = siting_demographics.copy()
    int_demo["GEOID"] = int_demo["GEOID"].astype("int64")
    dup_stations = pd.concat([siting_stations, siting_stations.iloc[[2]]])  # duplicate index labels

    snap = build_snapshot(
        int_tracts, int_demo, dup_stations, siting_gas, siting_highways,
        cutoff=CUTOFF, label_end=LABEL_END, centroids_path=NO_CENTROIDS,
    )
    assert snap["y"].sum() == 3
    assert snap["new_dcfc_stations"].max() >= 1
