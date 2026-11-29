# California EV Transition & Fuel Station Analytics

An analytics and machine learning project that identifies gaps in California's EV fast-charging network, ranks existing gas stations as potential EV conversion sites, and predicts where private charging operators actually build.

## Business Impact

EV charging rollouts face a core tension: private operators build where traffic, retail, and existing chargers already cluster, leaving high-need neighborhoods behind. This project separates **community need** from **commercial operator behavior** across California's ~9,100 populated census tracts and 9,591 gas stations:

- **Public funding targets (`equity_gap`):** Identifies **662 underserved tracts** where private operators are unlikely to build on their own. Only **3.5%** of these tracts gained a new fast charger after 2022 (concentrated in Los Angeles with 338 tracts, San Francisco with 102, and Alameda with 59). These are the highest-leverage locations for state grants and utility incentives.
- **Commercial conversion targets (`operator_pattern_gap`):** Flags **586 tracts** that match the commercial profile of places operators build, yet still had no new fast charger added (led by Los Angeles with 119, Orange with 38, Riverside with 35, and San Diego with 32). These represent missed commercial opportunities for gas-to-EV site conversions.
- **Station-level prioritization:** Scores **9,591 California gas stations** on local charging need, highway access, and competition so planners and site hosts can screen top candidates quickly.

## Methodology

The pipeline combines spatial scoring with a leakage-safe machine learning model:

1. **Charging Desert Score (0 to 100, tract level):** Combines four equally ranked components across populated California tracts: gas station access, population density, EV port gap, and distance to the nearest open DC fast charger (DCFC). Unpopulated and water-only tracts are excluded (`not_scored`).
2. **Gas-to-EV Conversion Score (0 to 100, station level):** Scores each gas station using its tract's desert score (30 points), distance to the nearest open DCFC (25 points), population density and highway proximity (20 points), and a baseline site placeholder (15 points), while subtracting up to 10 points each for nearby competing gas stations and planned DCFCs within 5 km.
3. **Sensitivity Testing:** Re-runs the full scoring pipeline across multiple weighting, radius, and normalization scenarios to flag gas stations that stay consistently ranked in the top 20 across at least half of all scenarios (or top 50 across all).
4. **Siting Prediction Model (ML, Phase 6):** Using only station and Census data available by the end of 2022, predicts which populated tracts gained at least one new DCFC station from 2023 onward (`1,057` of `9,080` tracts, or `11.6%`).
   - **No future data leakage:** Features only count stations opened on or before the cutoff date and use historical Census vintages matching that period.
   - **Geographic holdout testing:** Evaluates models by holding out entire counties so results measure how well patterns generalize to unseen regions, plus a forward time test (trained on 2020 data to predict 2021-2022 openings).
   - **Models compared:** Compares Logistic Regression and LightGBM against both random chance and the 2022 Charging Desert Score baseline.

## Key Results & Metrics

### Network Coverage & Scoring
- **Tract breakdown (2024 baseline):** 385 severe charging deserts, 3,954 moderate deserts, 4,742 adequate tracts, and 48 unpopulated/unscored tracts.
- **Conversion candidates:** 9,591 gas stations scored (scores up to `70.4`, median `41.9`).

### Siting Model Performance (2022 Snapshot, Unseen-County Evaluation)

| Model | ROC-AUC | PR-AUC | Top-100 Hit Rate | Lift vs. Chance |
|---|---|---|---|---|
| Random chance | 0.50 | 0.116 | 11.6% | 1.0x |
| Charging desert score (2022) | 0.36 | 0.086 | 5.0% | 0.4x |
| Logistic regression | 0.74 | 0.327 | 67.0% | 5.8x |
| LightGBM | 0.73 | 0.320 | 68.0% | 5.8x |

- **Operators do not build in charging deserts:** The Charging Desert Score performs **worse than random chance** (`0.36` ROC-AUC, `5%` hit rate in the top 100), confirming that market-driven rollouts avoid underserved tracts.
- **Gas stations are the strongest predictor:** In feature-importance analysis, existing gas station count in a tract is more than **3x stronger** than the next predictors (existing port density, tract land area, and highway proximity). This empirically supports gas-to-EV conversion as a natural match for where fast charging tends to locate.
- **Consistent across checks:** Results hold up in the 2020-to-2022 forward backtest (`0.30` to `0.32` PR-AUC) and across robustness checks (filtering out likely station rebuilds within 50 m, using a shorter 2-year window, predicting first-ever chargers, or changing Census vintages).

## Tradeoffs & Limitations

- **Need vs. market behavior (two scores by design):** The ML model predicts where companies *actually* build, not where chargers are *most needed*. Replacing the desert score with the ML model would steer attention toward already-busy corridors and away from underserved communities. Keeping both side by side is what reveals the `equity_gap` and `operator_pattern_gap`.
- **Simplicity vs. complexity:** Linear logistic regression matched LightGBM (`0.735` vs `0.733` ROC-AUC), and adding map coordinates did not improve accuracy. Straightforward local features (gas stations, existing ports, area, and highway access) explain almost all of the signal.
- **Static gas station inventory:** California Energy Commission (CEC) gas station data is from ~2018, so closed stations may still appear and newer stations are missing. Top sites should be verified against current imagery.
- **EV station history limits:** NREL AFDC data only lists stations that still exist today and attaches current port counts to a single open date, so later station expansions slightly inflate historical port counts.
- **Straight-line distances and missing site constraints:** Distances are straight-line rather than driving routes, and scores do not account for electrical grid capacity, permitting/zoning, or land ownership.
- **Forward forecast interpretation:** Because California's fast-charger count more than doubled between 2022 and 2026 (`1,309` to `2,912` stations), `forecast_rank` on today's data should be treated as a priority ranking rather than a literal probability.

## Quick Start

**Requirements:** Python 3.11+

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows (or: source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
copy .env.example .env        # Add NREL_API_KEY and CENSUS_API_KEY
```

Run the full pipeline, view the interactive dashboard, or run tests:

```bash
python run_pipeline.py --skip-fetch    # Reuse downloaded raw data (omit flag to fetch fresh data)
streamlit run app/streamlit_app.py     # Launch interactive candidate explorer
python -m pytest                       # Run unit test suite (synthetic data, no API keys needed)
```

## Project Structure & Key Outputs

- `src/ingest/` & `src/transform/`: API data pulls (NREL AFDC, CEC gas stations, Census ACS & TIGER roads) and cleaning.
- `src/analysis/`: Coverage metrics, desert detection, gas station conversion scoring, siting ML (`siting_features.py`, `siting_model.py`), and sensitivity analysis.
- `notebooks/`: Walkthrough notebooks `01` through `06` covering data prep, scoring, sensitivity, and the siting model.
- `tests/`: Automated `pytest` suite covering data loading, scoring, sensitivity, no-leakage checks, and model determinism.
- **Key outputs:**
  - `outputs/tables/conversion_candidates.csv`: Ranked gas stations with score breakdowns.
  - `outputs/tables/siting_predictions.csv` & `outputs/tables/siting_model_metrics.csv`: Tract-level siting probabilities, `equity_gap` / `operator_pattern_gap` flags, `forecast_rank`, and evaluation metrics.
  - `outputs/figures/siting_*.png` & `outputs/models/siting_model.joblib`: Model performance curves, feature-importance plots, and saved LightGBM model.
  - `outputs/maps/charging_deserts.html` & `outputs/geojson/charging_deserts.geojson`: Interactive map and simplified tract layer (use `data/processed/charging_deserts.parquet` for full-resolution spatial joins).

*All rankings are analytical prioritization signals, not engineering or site-feasibility determinations.*
