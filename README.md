# California EV Transition & Fuel Station Analytics

Geospatial data science project analyzing the spatial relationship between traditional gas stations and California's EV charging network. Goals include identifying **charging deserts** and ranking **gas-to-EV conversion** candidate sites.

See [detailed_phase_by_phase_technical_guide.md](detailed_phase_by_phase_technical_guide.md) for the full execution plan, methodology, and phased roadmap.

## Setup

**Requirements:** Python 3.11+

```bash
# Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS/Linux

# Install dependencies
pip install -r requirements.txt

# Configure API access
copy .env.example .env        # Windows
# cp .env.example .env        # macOS/Linux
```

Edit `.env` and add:

- `NREL_API_KEY`: [NREL developer key](https://developer.nlr.gov/signup/) for AFDC EV station data (falls back to the rate-limited `DEMO_KEY`).
- `CENSUS_API_KEY`: [Census API key](https://api.census.gov/data/key_signup.html) for ACS demographics (required).

## Running the pipeline

Regenerate every output from the same code and data snapshot:

```bash
python run_pipeline.py                 # fetch fresh data, then run every step
python run_pipeline.py --skip-fetch    # reuse the latest raw snapshots in data/raw
python run_pipeline.py --from scoring  # resume from a step
python run_pipeline.py --list          # list the steps
```

Steps: fetch EV / gas / Census / highways → clean stations → tract coverage metrics → desert scores → conversion scores → siting model → sensitivity tables → interactive map. Each module can also be run on its own (e.g. `python src/analysis/desert_detection.py`), and notebooks 01–06 walk through the same phases with EDA.

View the results:

```bash
streamlit run app/streamlit_app.py
```

Run the tests (synthetic data, no network needed):

```bash
python -m pytest
```

## Project structure

```
├── data/
│   ├── raw/           # Downloaded snapshots (gitignored)
│   ├── processed/     # Cleaned GeoParquet layers
│   └── external/      # Tract shapefiles, population-weighted centroids
├── notebooks/         # Analysis notebooks (Phases 1–5)
├── src/               # Reusable pipeline modules
├── tests/             # pytest suite
├── outputs/           # Maps, GeoJSON, CSV exports
├── app/               # Streamlit viewer (Phase 5)
└── run_pipeline.py    # End-to-end runner
```

## Data sources

| Layer | Source |
|-------|--------|
| EV charging stations | [NREL AFDC API](https://developer.nlr.gov/docs/transportation/alt-fuel-stations-v1/) |
| Gas stations | [CEC Gas Stations (ArcGIS)](https://services.arcgis.com/BLN4oKB0N1YSgvY8/arcgis/rest/services/CA_GasStations/FeatureServer/0) |
| Demographics | [Census ACS 2024 5-year](https://www.census.gov/data/developers/data-sets/acs-5year.html) |
| Tract boundaries, highways | [Census TIGER/Line 2024](https://www.census.gov/geographies/mapping-files/time-series/geo/tiger-line-file.html) (tracts, primary roads) |
| Population-weighted tract centroids | [Census 2020 centers of population](https://www.census.gov/geographies/reference-files/time-series/geo/centers-population.html) |

## Methodology notes

- **EV supply** counts only open (`status_code = E`), public AFDC stations. Planned stations (`P`) are kept separately and drive the planned-infrastructure penalty in conversion scoring.
- **Tract metrics** use land area (`ALAND`) for densities. Distances and buffers are measured from each tract's population-weighted centroid. All distances are straight-line (EPSG:3310), not drive distance.
- **Desert score** (0–100) is a weighted sum of four components: gas access, population density, EV gap, and DCFC distance. Each component is a percentile rank across populated tracts. Severity labels are `severe_desert` (≥ 75), `moderate_desert` (50–75) and `adequate` (< 50). Zero-population and water-only tracts are labelled `not_scored`.
- **Conversion score** (0–100) combines the tract desert score (30 points), distance to the nearest open DCFC (25), population-density percentile plus highway proximity (20), and a flat 15-point site-suitability placeholder. It subtracts up to 10 points for nearby competing gas stations and up to 10 for a planned DCFC within 5 km. The placeholder affects absolute scores but not rankings. The desert score already includes DCFC distance and density, so those factors are partly counted twice by design.
- **Sensitivity**: each scenario re-scores tracts and candidates from scratch, varying one weight at a time (raw weight ×0.5 to ×2, then renormalized; effective weights are in `sensitivity_scenarios.csv`), equal weights, gas-access buffer, redundancy radius, EV supply metric, and normalization method. A candidate is marked stable if it ranks in the top 20 in at least half the scenarios, or in the top 50 in all of them.

## Siting model: where do DC fast chargers get built?

A machine-learning extension (`src/analysis/siting_features.py`, `src/analysis/siting_model.py`, notebook 06). Using only what California looked like at the end of 2022, it predicts which census tracts gained a new DC fast charger (DCFC) station from 2023 onward. 1,057 of 9,080 populated tracts (11.6%) did.

**Design**
- **Leakage-safe snapshots:** features use only stations open by the cutoff, an ACS vintage whose data years end by the cutoff (ACS 2022 for 2022, ACS 2020 for 2020), and static layers. A test checks that stations opened after the cutoff never change a feature.
- **Validation:** county-grouped, stratified 5-fold CV (no county in both train and test), with metrics on pooled out-of-fold predictions. Hyperparameters are tuned on a 2020 snapshot only and then frozen. A forward backtest trains on 2020 and tests on 2022.
- **Models:** logistic regression and LightGBM (no class reweighting), explained with SHAP. The 2022 desert score is the baseline.

**Results (2022 snapshot, county-grouped out-of-fold)**

| Model | ROC-AUC | PR-AUC | Precision@100 | Lift@100 |
|---|---|---|---|---|
| Chance | 0.50 | 0.116 | 0.12 | 1.0× |
| Desert score (2022) | 0.36 | 0.086 | 0.05 | 0.4× |
| Logistic regression | 0.74 | 0.327 | 0.67 | 5.8× |
| LightGBM | 0.73 | 0.320 | 0.68 | 5.8× |

The forward backtest (train 2020, test 2022) gives similar results (PR-AUC 0.30–0.32). So do the robustness checks: the 50 m relisting dedup, a 2023–24 window, first-ever DCFC, ACS 2021, and adding lat/lon.

**Findings**
- **Operators don't build in charging deserts.** The desert score ranks tracts *worse* than chance: underserved tracts were less likely to get new fast chargers.
- **Gas stations are the strongest predictor** (SHAP). Tracts with more gas stations are far more likely to get a DCFC, which fits fast charging following existing fuel and retail sites, the premise of gas-to-EV conversion. Existing charging, land area and highway proximity follow.
- **`equity_gap` tracts** (top-decile desert score, bottom-half predicted probability): 662 tracts, concentrated in Los Angeles (338), San Francisco (102) and Alameda (59) counties. Only 3.5% got a new DCFC. The market alone is unlikely to serve them.

Outputs: `outputs/tables/siting_*.csv` (metrics, predictions with flags and forecast rank, fold balance, tuning, SHAP importance), `outputs/figures/siting_*.png`, `outputs/models/siting_model.joblib`. Limitations: AFDC lists only surviving stations, has one `open_date` per station with today's port counts, and spatial correlation crosses county lines (see notebook 06).

## Status

| Phase | Description | Status |
|-------|-------------|--------|
| 0 | Project scaffold | Complete |
| 1 | Data acquisition | Complete |
| 2 | EDA and cleaning | Complete |
| 3 | Charging desert analysis | Complete |
| 4 | Conversion candidate scoring | Complete |
| 5 | Sensitivity, viz, delivery | Complete |
| 6 | DC fast charger siting model (ML) | Complete |

## Outputs

| File | Contents |
|------|----------|
| `outputs/geojson/charging_deserts.geojson` | Tract desert scores, components and severity (outlines simplified ~50 m for the web) |
| `data/processed/charging_deserts.parquet` | Same layer at full resolution (EPSG:3310); use this for spatial joins |
| `outputs/tables/conversion_candidates.csv` | Ranked gas stations with score breakdown and rationale |
| `outputs/tables/candidate_stability.csv` | Per-scenario ranks and stability flags |
| `outputs/tables/severity_sensitivity.csv` | Severity counts per scenario |
| `outputs/tables/siting_predictions.csv` | Per-tract siting probabilities, labels, gap flags and forecast rank |
| `outputs/tables/siting_model_metrics.csv` | Siting model metrics (all models, targets and validation schemes) |
| `outputs/maps/charging_deserts.html` | Interactive map |

Rankings are model-based prioritization signals, not site-feasibility determinations.

## Limitations

- CEC gas station data is from around 2018. Stations that have since closed can still appear as candidates, and newer stations are missing. Check top-ranked sites against current imagery or listings.
- AFDC EV data changes frequently; all outputs should note the snapshot date.
- Distances are straight-line, which understates real access in mountainous and rural areas.
- Population-weighted centroids are from the 2020 Census; ACS demographics are 2020–2024 estimates.
- Spatial scores do not account for zoning, grid capacity, or land ownership.
