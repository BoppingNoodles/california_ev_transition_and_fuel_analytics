"""
As-of tract snapshots for the DC fast charger siting model.

A snapshot describes every populated tract using only information available
at `cutoff`: EV stations whose open_date <= cutoff, the ACS vintage passed in,
and static layers (gas stations, highways, tract shapes, population-weighted
centroids). Optionally it adds labels: whether the tract gained a new DC fast
charger (DCFC) station after the cutoff, up to `label_end`.

build_snapshot() is pure (all inputs are passed in) so it can be tested on
synthetic data; load_snapshot_inputs() reads the real files.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

sys.path.append(str(Path(__file__).resolve().parents[1]))
from config import CRS_ANALYSIS, EXTERNAL_DIR, PROCESSED_DIR, RAW_DIR  # noqa: E402

try:
    from . import coverage_metrics as cm
    from .desert_detection import compute_desert_components, compute_desert_score, scorable_tracts
except ImportError:  # direct execution / tests importing as top-level `analysis`
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import coverage_metrics as cm  # type: ignore[no-redef]
    from desert_detection import compute_desert_components, compute_desert_score, scorable_tracts  # type: ignore[no-redef]

# Model features (all computed as of the snapshot cutoff)
FEATURES = [
    # demand
    "total_population",
    "log_population_density",
    "median_income_pctile",
    "total_households",
    "zero_vehicle_share",
    # existing supply
    "level2_ports",
    "dcfc_ports",
    "ports_per_sq_km",
    "nearest_dcfc_km",
    "dcfc_stations_within_5km",
    "dcfc_stations_within_10km",
    # fuel and roads
    "gas_station_count",
    "gas_access_count_2km",
    "nearest_highway_km",
    # geography
    "tract_area_sq_km",
]
# Only used in the lat/lon ablation run, never in the main model
LOCATION_FEATURES = ["ref_lon", "ref_lat"]

DEDUP_RADIUS_M = 50.0


def _to_date(value) -> pd.Timestamp:
    return pd.Timestamp(value).normalize()


def _station_dates(stations: gpd.GeoDataFrame) -> pd.Series:
    return pd.to_datetime(stations["open_date"], errors="coerce")


def _dcfc(stations: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    return stations[pd.to_numeric(stations["dcfc_ports"], errors="coerce").fillna(0) > 0]


def _coords(gdf: gpd.GeoDataFrame) -> np.ndarray:
    return np.column_stack([gdf.geometry.x.to_numpy(), gdf.geometry.y.to_numpy()])


def _count_within(ref_xy: np.ndarray, points: gpd.GeoDataFrame, radius_m: float) -> np.ndarray:
    if points.empty:
        return np.zeros(len(ref_xy), dtype=int)
    tree = cKDTree(_coords(points))
    return np.array([len(n) for n in tree.query_ball_point(ref_xy, r=radius_m)], dtype=int)


def _nearest_km(ref_xy: np.ndarray, points: gpd.GeoDataFrame) -> np.ndarray:
    if points.empty:
        return np.full(len(ref_xy), np.nan)
    dist, _ = cKDTree(_coords(points)).query(ref_xy)
    return dist / 1000.0


def _nearest_highway_km(ref_points: gpd.GeoDataFrame, highways: gpd.GeoDataFrame | None) -> np.ndarray:
    if highways is None or highways.empty:
        return np.full(len(ref_points), np.nan)
    nearest = gpd.sjoin_nearest(
        ref_points[["GEOID", "geometry"]],
        highways[["geometry"]].to_crs(ref_points.crs),
        how="left",
        distance_col="distance_m",
    ).drop_duplicates(subset=["GEOID"])
    return ref_points[["GEOID"]].merge(nearest[["GEOID", "distance_m"]], on="GEOID", how="left")["distance_m"].to_numpy() / 1000.0


def stations_as_of(stations: gpd.GeoDataFrame, cutoff) -> gpd.GeoDataFrame:
    """Stations open on or before `cutoff` (open_date <= cutoff)."""
    return stations[_station_dates(stations) <= _to_date(cutoff)].copy()


def make_labels(
    frame: gpd.GeoDataFrame,
    tracts: gpd.GeoDataFrame,
    stations: gpd.GeoDataFrame,
    cutoff,
    label_end,
    suffix: str = "",
    dedup_m: float = DEDUP_RADIUS_M,
) -> gpd.GeoDataFrame:
    """
    Adds labels for DCFC stations opened in (cutoff, label_end]:

    - ``y{suffix}``: tract gained at least one new DCFC station
    - ``y_dedup{suffix}``: same, ignoring new stations within `dedup_m` of a
      DCFC already open at the cutoff (likely relistings / rebuilds)
    - ``y_first{suffix}``: first-ever DCFC (tract had none at the cutoff)
    - ``new_dcfc_stations{suffix}``: count of new DCFC stations
    """
    frame = frame.copy()
    cutoff, label_end = _to_date(cutoff), _to_date(label_end)
    stations = stations.to_crs(frame.crs)
    dcfc = _dcfc(stations)
    dates = _station_dates(dcfc)
    new = dcfc[(dates > cutoff) & (dates <= label_end)]
    existing = dcfc[dates <= cutoff]

    if not new.empty and not existing.empty:
        dist, _ = cKDTree(_coords(existing)).query(_coords(new))
        new_dedup = new[dist > dedup_m]
    else:
        new_dedup = new

    tract_geoms = tracts.to_crs(frame.crs)[["GEOID", "geometry"]].copy()
    tract_geoms["GEOID"] = tract_geoms["GEOID"].astype(str)

    def counts(points: gpd.GeoDataFrame) -> pd.Series:
        if points.empty:
            return pd.Series(0, index=frame.index)
        joined = gpd.sjoin(points[["geometry"]], tract_geoms, predicate="within")
        per_tract = joined.groupby("GEOID").size()
        return frame["GEOID"].astype(str).map(per_tract).fillna(0).astype(int)

    n_new = counts(new)
    frame[f"new_dcfc_stations{suffix}"] = n_new
    frame[f"y{suffix}"] = (n_new > 0).astype(int)
    frame[f"y_dedup{suffix}"] = (counts(new_dedup) > 0).astype(int)
    frame[f"y_first{suffix}"] = ((n_new > 0) & (frame["dcfc_ports"] == 0)).astype(int)
    return frame


def build_snapshot(
    tracts: gpd.GeoDataFrame,
    demographics: pd.DataFrame,
    stations: gpd.GeoDataFrame,
    gas: gpd.GeoDataFrame,
    highways: gpd.GeoDataFrame | None,
    cutoff,
    label_end=None,
    centroids_path: Path | None = None,
) -> gpd.GeoDataFrame:
    """
    Builds the as-of feature frame for populated tracts at `cutoff`.

    `stations` must carry `open_date`, `dcfc_ports`, `level2_ports`,
    `level1_ports`, `total_ev_ports` and `station_id` (open + temporarily
    unavailable stations; see ev_stations_history.parquet). With `label_end`
    the frame also gets labels from make_labels(); without it (forward
    forecast) it has features only.
    """
    tracts = tracts.to_crs(CRS_ANALYSIS)
    stations = stations.to_crs(CRS_ANALYSIS)
    gas = gas.to_crs(CRS_ANALYSIS)
    as_of = stations_as_of(stations, cutoff)
    as_of_dcfc = _dcfc(as_of)

    base = cm.prepare_tract_base(tracts, demographics)
    base = cm.add_reference_points(base, centroids_path)
    base = cm.agg_ev(as_of, base)
    base = cm.agg_gas(gas, base)
    base = cm.gas_access(gas, base, buffer_m=2000)
    ref = cm.reference_points(base)
    ref_xy = _coords(ref)
    base["nearest_dcfc_km"] = _nearest_km(ref_xy, as_of_dcfc)
    base = cm.create_final_metrics(base)

    # Additional features
    density = pd.to_numeric(base["population_density"], errors="coerce")
    base["log_population_density"] = np.log1p(density)
    households = pd.to_numeric(base.get("total_households"), errors="coerce") if "total_households" in base else pd.Series(np.nan, index=base.index)
    no_vehicle = pd.to_numeric(base.get("no_vehicle_households"), errors="coerce") if "no_vehicle_households" in base else pd.Series(np.nan, index=base.index)
    base["total_households"] = households
    base["zero_vehicle_share"] = (no_vehicle / households).where(households > 0)
    base["dcfc_stations_within_5km"] = _count_within(ref_xy, as_of_dcfc, 5_000)
    base["dcfc_stations_within_10km"] = _count_within(ref_xy, as_of_dcfc, 10_000)
    base["nearest_highway_km"] = _nearest_highway_km(ref, highways)
    ref_ll = ref.to_crs("EPSG:4326")
    base["ref_lon"] = ref_ll.geometry.x.to_numpy()
    base["ref_lat"] = ref_ll.geometry.y.to_numpy()
    base["county_fips"] = base["GEOID"].astype(str).str[:5]

    # Model only populated tracts (vintage's own population)
    frame = base[scorable_tracts(base)].copy()
    # Nominal incomes differ across ACS vintages; rank within the snapshot
    frame["median_income_pctile"] = pd.to_numeric(frame["median_income"], errors="coerce").rank(pct=True)

    # Desert score as of the cutoff (baseline ranking, not a model feature)
    frame["desert_score"] = compute_desert_score(compute_desert_components(frame))["desert_score"]
    frame["cutoff"] = _to_date(cutoff).date().isoformat()

    if label_end is not None:
        frame = make_labels(frame, tracts, stations, cutoff, label_end)
    return frame.reset_index(drop=True)


def load_snapshot_inputs(acs_year: int) -> dict:
    """Reads the real inputs for build_snapshot (everything except cutoff/labels)."""
    if acs_year == 2024:
        demographics = cm.load_demographics()
    else:
        demographics = cm.load_demographics(path=RAW_DIR / "acs" / f"acs{acs_year}_census.csv")
    highways_path = PROCESSED_DIR / "highways.parquet"
    return {
        "tracts": cm.load_tracts(),
        "demographics": demographics,
        "stations": gpd.read_parquet(PROCESSED_DIR / "ev_stations_history.parquet"),
        "gas": gpd.read_parquet(PROCESSED_DIR / "gas_stations.parquet"),
        "highways": gpd.read_parquet(highways_path) if highways_path.exists() else None,
        "centroids_path": EXTERNAL_DIR / "cenpop2020_tract_centroids_06.csv",
    }
