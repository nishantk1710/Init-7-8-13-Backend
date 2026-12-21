# I07 OAR to Min-Max: switchable ROP and Max sizing (logic specification)

**Status: Phase 0, for sign-off. No code has been changed.** Branch `feat/kp/oar-sizing-methods`.
Source request: business review Observation 9 of 19 ("the recommendation draws on other similar materials; limit
recommendations to the material's own usage history").

All service levels and z values in the worked examples are **illustrative only**. No percentage in this document is a
business decision. The service-level matrix is unsigned (see section 11).

## 1. What changes, in one paragraph

Today an OAR material that qualifies for Min-Max gets its proposed reorder point (ROP) and max stock from up to five
similar "donor" materials (`oar/` package, a similarity-weighted median). The change adds a switch,
`I7_OAR_SIZING_METHOD`, with three values: `similarity` (today's logic, untouched), `oar_statistic` (derived from the
material's own 24-month usage) and `oar_model` (SES, SBA or LightGBM on the material's own usage). Eligibility
(`recommendations/conversion.py::evaluate`), the approval chain, protection of in-flight rows and adoption tracking do not change.
**Safety stock is not recommended by any method**: `recommended_safety_stock = 0`, and the ROP itself carries the
demand-variability cover.

## 2. Phase 0 findings (what the code holds today)

| Question | Answer | Where |
| --- | --- | --- |
| Does staging hold 24 months of MSEG quantities? | **Monthly net quantity: yes. Per-transaction detail: no.** `i7_staged_consumption` has one row per material-plant-month: net `quantity`, `issue_count`, `reversal_count`, `movement_count`. Zero months are not stored. The 24-month window and its completeness checks already exist (`ConsumptionWindowPolicy.window_months = 24`). | `models/i7_staging.py`, `adapters/extract.py::aggregate_consumption`, `features/consumption_window.py` |
| Are single issue sizes available anywhere? | **Only on demand.** `recommendations/repository.py::load_issue_lines` reads `n_mseg` lines (material, plant, posting date, quantity, movement type, reservation) and `oar/blend.py::net_issue_sizes` nets reversals using the reservation number. Used by the optional blend only. | `recommendations/blend_path.py::_issue_sizes` |
| Where does lead time come from? | `planned_delivery_time_days` (MARC PLIFZ) is staged and read by every stage. `inventory/lead_time.py::analyse` uses PLIFZ **unconditionally**, `sigma_LT = 0.3 x planned` (`LeadTimePolicy.planned_delivery_variability_factor`), month = 30.44 days. PO lead times are staged (`i7_staged_purchase_order`: created_on, goods_receipt_date) and counted, but they do not drive the figure. OAR rows read `lead_time_days` from the feature row (`builder._oar_lead_time`). When PLIFZ is missing or 0 the row has no lead time. | `inventory/lead_time.py`, `features/lead_time_provider.py` |
| How do `history_status` and `demand_class` work? | `history_status` (`features/classification.py::assess_history`): NO_HISTORY (no consumption rows), COLD_START (fewer than 5 non-zero months **or** fewer than 6 months), SUFFICIENT, MISSING_DATA (window unusable). Stored over the 24-month history window when `ConsumptionWindowPolicy.history_over_window` is on (the `features/builder.py` docstring still says whole extract for OAR; the code at the `stored_history` assignment is the later rule). **`demand_class` is set only when the gate passes**: COLD_START and NO_HISTORY rows are UNCLASSIFIED. For an OAR row the stored statistics (`total_periods`, means, standard deviations) are over the whole extract; only ADI, CV-squared and the class follow the window. `demand_class` (`classify_demand`): Syntetos-Boylan on ADI and CV-squared, cutoffs 1.32 and 0.49, compared with `<=`; UNCLASSIFIED if either is missing. | `policy/thresholds.py::HistoryGatePolicy`, `ClassificationPolicy` |
| Does SES, SBA, LightGBM or ROP / SS code exist to reuse? | **Yes, all of it.** SES (`forecasting/ses.py`, grid 0.05 to 0.95), SBA (`forecasting/sba.py`, grid 0.05 to 0.20), TSB, Auto-ARIMA, LightGBM pooled quantile model (`forecasting/lightgbm_model.py`), rolling-origin backtest and champion/challenger selection, ROP (`inventory/rop.py`), normal and compound-Poisson safety stock (`inventory/safety_stock.py`), Monte Carlo for LUMPY (`inventory/monte_carlo.py`), service level and z (`inventory/service_level.py`). **Gap:** SES and SBA return only a final rate. Section C0 needs one-step-ahead in-sample forecasts, so small helper functions over the same recurrences are needed. | `forecasting/`, `inventory/` |
| Are `lightgbm` and `shap` installed? | `lightgbm==4.7.0` is pinned in `requirements.txt`. It is a pip package but needs the OS OpenMP runtime (`libgomp1` on Linux, `libomp` on macOS), which pip cannot install: see the deployment note in section 24. `shap` is not installed or pinned and **will not be added**: per-row contributions use LightGBM's `pred_contrib=True`. | `requirements.txt` |

Other findings that affect the design:

- **An own-usage OAR path already exists, off by default.** `oar/blend.py` and `recommendations/blend_path.py`
  (`I7_OAR_BLEND_ENABLED=false`) size an OAR material from its own bootstrapped lead-time demand at an 85% percentile and
  blend it with scaled peer policies. It uses its own percentile, not the service-level matrix. **Decision: it is deprecated.**
  Its code and flag (`I7_OAR_BLEND_ENABLED`) stay exactly as they are, so `similarity` behaves identically; it is not folded into the
  new switch and is not a fourth method. Deletion is decided after the Phase 7 backtest.
- **MARA.ERSDA** is already mapped in the SAP normaliser (`shared/sap_normalise.py`, `mara`: `created_on`), but it is not
  staged: `i7_staged_material` has no creation-date column.
- **Service level.** `inventory/service_level.py::resolve` returns `NOT_EVALUABLE_SERVICE_LEVEL_UNSET` when the matrix is
  unsigned. The only matrix in the repo is a development mock (`config/dev/i7_service_level_matrix.yaml`, switched on by
  `I7_DEV_MOCK_SERVICE_LEVEL=true` in the local `.env`). Its CRITICAL value of 0.98 is the source of the 98% / z = 2.05 in
  the review example, and it is not a signed decision.
- **Safety stock is already deactivated for OAR** (`I7_OAR_SAFETY_STOCK_ENABLED=false`): the similarity path's Max floor is
  the ROP alone (`oar/estimate.py::apply_max_floor`).
- **The list and counts hide OAR rows by history.** `api/i7/recommendations.py::history_visible` and `_not_cold_start`
  hide COLD_START OAR rows that nobody has acted on, and `_actionable()` only counts ELIGIBLE rows that have a value.
  These predicates must be revisited in Phase 5 for the new tiers.

## 3. Where the request differs from the code (sign-off items)

These are listed as items to confirm, not as changes already made. "Use" is what this specification proposes.

| # | Request | Code today | Use in this specification |
| --- | --- | --- | --- |
| 1 | Per-issue sizes: mean, p75, max | Not staged; on-demand reader exists | Stage issue lines in Phase 1 (section 5.2). Until then: mean issue size = monthly net qty / `issue_count`, `issue_size_source = MONTHLY_AVERAGE`. |
| 2 | Material age from first movement or creation | No creation date staged | MARA.ERSDA if it can be staged, else first movement in the extract, else assumed at least window-old. `age_source` recorded. |
| 3 | Lead time: PLIFZ + WEBAZ, then PO median, then default | PLIFZ only, no fallback | Drop WEBAZ. `inventory/lead_time.py` untouched. OAR-only fallback when PLIFZ is missing or 0: median PO lead time, then policy default, else NOT_EVALUABLE. `sigma_LT = 0.3 x planned` kept. |
| 4 | Month = 30.4 days | 30.44 (`LeadTimePolicy.days_per_month`, `DAYS_PER_MONTH`) | 30.44. |
| 5 | Service level 98%, z = 2.05 | No default; blocked until signed | Read from the existing policy. SERVICE_LEVEL_UNSET / NOT_EVALUABLE when unset outside dev. |
| 6 | History tiers RICH needs 12 months and 6 demand months | `history_status` needs 5 non-zero months and 6 months | Existing thresholds (section 5.3). |
| 7 | SES alpha 0.05 to 0.50 by MSE; initial level = mean of first 6 months | Grid 0.05 to 0.95; chosen by one-step **absolute** error; initial level = first observation | Existing grid, criterion and initialisation. |
| 8 | SBA alpha and beta separately, 0.05 to 0.30, by MSE | One alpha for size and interval, grid 0.05 to 0.20; chosen by the gap between the final rate and mean demand; interval initialised from the gap to the first event | Existing grid, criterion and initialisation. |
| 9 | Poisson k x issue size for slow movers | Compound-Poisson (`safety_stock.compound_poisson`), Monte Carlo for LUMPY | Compound-Poisson, Monte Carlo for LUMPY (section 6). |
| 10 | Safety stock inside the ROP and a Max floor of ROP + SS | SS deactivated; Max floor is ROP | SS = 0. The cover is stored as `variability_cover`. Max floor = ROP. |
| 11 | SHAP for explanations | Not installed | LightGBM `pred_contrib=True`. |
| 12 | New LightGBM training pipeline | `forecasting/lightgbm_model.py` exists (demand-only features, `FEATURE_VERSION = "demand-only-1"`, quantile from the service level) | Reuse and extend; no second pipeline. |
| 13 | SES needs 12 effective months | SES needs 2 observations | Keep 12 as the OAR data rule for choosing SES (a policy value). |
| 14 | (silent) a ROP for a very rare mover | Every other path rounds a positive number up, so a material with demand never gets ROP 0 | **ROP floor of 1 whenever there is demand.** The exact tail can give 0 (5 units once a year at 85%: P(no event in the lead time) = 0.92); it is floored to 1 and the trace records `rop_floor_applied`. **Sign-off item.** |
| 15 | F = 0 with demand in the last 12 months falls to the statistic | (spec covers only that case) | A forecast of 0 with **no** recent demand also falls to `oar_statistic` (`FORECAST_ZERO`). **Sign-off item.** |
| 16 | (silent) SBA for few expected events | SBA's error-based cover is a normal approximation | SBA is used only when at least `exact_tail_below_events` (1.0, placeholder) demand events are expected in the lead time; otherwise `oar_statistic`. Calibrated in Phase 7. **Sign-off item.** |

## 4. Settings

All are policy values in `PolicyDocument` (new `OarSizingPolicy`), read from `Settings` and env. None is a literal in code.

| Setting | Values | Default | Notes |
| --- | --- | --- | --- |
| `I7_OAR_SIZING_METHOD` | `similarity`, `oar_statistic`, `oar_model` | **`similarity`** | The code default, so merging changes nothing until the business signs off on another method (`.env.example` shows `oar_statistic` as a commented example only). `similarity` keeps today's behaviour exactly, including its history gate. |
| `I7_OAR_MODEL_TYPE` | `auto`, `ses`, `sba`, `lightgbm` | `auto` | Used only for `oar_model`. |
| `I7_OAR_SIZING_SHADOW` | `true`, `false` | `true` | Also computes the other methods into the trace only. A shadow failure never fails the row. |
| `I7_OAR_LIGHTGBM_ENABLED` | `true`, `false` | `false` **[NEEDS SIGN-OFF]** | Also blocked on the service-level matrix. |
| `I7_OAR_LIGHTGBM_MODEL_VERSION` | artifact version or blank | blank | Pins one `i7_oar_lightgbm_model` artifact. Blank: the latest whose saved gate passed. A pinned artifact whose gate failed is not used (never a silent substitute). |
| `lightgbm_min_effective_months` | integer | 12 | The C3 data rule at scoring. |
| `lightgbm_coverage_tolerance` | fraction | 0.02 **[NEEDS SIGN-OFF]** | Gate: coverage within this of the service-level target ("2 points"). |
| `lightgbm_min_validation_rows` | integer | 200 **[NEEDS SIGN-OFF]** | Gate: a demand pattern needs this many held-out rows to pass. |
| `I7_OAR_DONOR_FALLBACK_ENABLED` | `true`, `false` | `false` | Donor values only as a labelled reference on CRITICALITY_REVIEW rows. |
| `I7_OAR_SAFETY_STOCK_ENABLED` | existing | `false` | Unchanged. Every OAR method sets `recommended_safety_stock = 0`. |
| `own_history_months` | integer | 24 | Equals `ConsumptionWindowPolicy.window_months`. |
| `exact_tail_below_events` | number | 1.0 **[NEEDS SIGN-OFF]** | A slow mover expected to have fewer than this many demand events in its lead time gets the exact compound-Poisson quantile (section 6, B2) and SBA is not used for it (section 7, C1). |
| `issue_line_history_months` | integer | 30 | Months of issue lines staged: the 24-month window plus 6 months of slack (section 5.2). |
| `ersda_shared_date_threshold` | integer | 100 **[NEEDS SIGN-OFF]** | A MARA creation date shared by this many materials or more is a mass migration and is not used as an age (section 5.1). Calibrate on the real extract. |
| `order_cycle_months` | integer | 3 **[NEEDS SIGN-OFF]** | Used in the Max rule. |
| `insurance_min_rop`, `insurance_min_max` | integers | 0 and 1 **[NEEDS SIGN-OFF]** | A reviewer choice, never pre-selected. |
| `lead_time_default_days` | days or unset | unset | Used only by the OAR lead-time fallback; unset means NOT_EVALUABLE. |
| `model_diverge_ratio` | number | 3 | Review flag when the model ROP is above 3x or below 1/3 of the statistic ROP. |
| `ses_min_effective_months` | integer | 12 | Data rule for SES. |
| `sba_min_demand_months` | integer | 2 | Existing `MINIMUM_DEMAND_EVENTS`. |
| `min_error_points` | integer | 6 | Needed to estimate the forecast error. |
| SES and SBA alpha grids | existing | SES 0.05 to 0.95, SBA 0.05 to 0.20 | Existing constants move into policy. |

## 5. Section A: shared inputs (built once per material-plant)

### 5.1 Window and monthly series

- Window: the trailing 24 calendar months ending at the latest verified complete month (existing
  `consumption_window.py` rules; a month inside the window that fails the completeness check makes the window MISSING_DATA).
- Monthly net quantity = units issued (201, 261) minus units reversed (202, 262), floored at 0 per month, zero months included.
- Eligibility keeps its own 12-month **transaction** count (`consumption_count_12m`). Sizing uses **quantities**.
- **Effective window** = months since the material-plant came into existence, capped at 24. Months before it existed are not zeros.
  The start is taken in this order, and recorded as `age_source`:
  1. `ERSDA`: MARA.ERSDA, if staged (Phase 1 adds the column).
  2. `FIRST_MOVEMENT`: the first goods movement in the extract, used only when it is **after** the extract's first staged month.
  3. `ASSUMED`: the first movement is at the extract start, or neither source exists. The material is treated as at least
     window-old and the window is not shortened.

  **Mass-migration dates.** A creation date shared by at least `ersda_shared_date_threshold` different materials (default 100) is a batch load, not the day each material was created. The feature build counts
  materials per ERSDA date once per run, logs the dates it distrusts, and ignores such a date as if the material had none; the next source is then tried (first movement, then `ASSUMED`). A date
  that is not shared is used as before. The threshold is a placeholder to calibrate on the real extract.
- Statistics: `demand_months`, `issue_events` (net issue transactions, existing definition), `total_qty`, `mean_monthly_qty`
  and `std_monthly_qty` (sample, zero months included, matching `variability.analyse`), `mean_nonzero_qty`,
  `std_nonzero_qty`, and the issue-size set below.

### 5.2 Issue sizes (proposal for Phase 1)

Two options were considered.

| Option | Holds | Gives p75? | Cost |
| --- | --- | --- | --- |
| A. Table `i7_staged_issue_line` | Material, plant, posting date, net quantity per issue (reversals netted by the existing `net_issue_sizes` rule) | **Yes** | Rows for OAR-scope material-plants within the window only; far fewer than the ~848k scoped movement rows. |
| B. Per-month columns `issue_qty_sum`, `issue_qty_max` on `i7_staged_consumption` | Monthly sum and maximum | **No.** A percentile of issues cannot be rebuilt from per-month summaries. | Small, but incomplete. |

**Decision: Option A**, restricted to OAR-scope material-plants and the 24-month window. The netting moves out of `oar/blend.py` into one shared function
(`app/initiatives/i7/issue_lines.py`: `net_issues`, and `net_issue_sizes` built on it; same matching rule), used by `blend_path`, `oar/blend.py` (which re-exports it) and the staging step, so there is one definition of "a single issue". It sits outside the `oar/` package because importing that package pulls in the whole similarity engine, which staging must not.
Indexes: `(sap_material_number, sap_plant_code, posting_date)` for the per-material read and `(staging_run_id)` for run-scoped rebuilds.
Window: `OarSizingPolicy.issue_line_history_months` = 30 months ending at the extract's latest staged month. The extra 6 months are slack for **trailing incomplete months**, not for the
Phase 7 backtest: the demand window ends at the latest *complete* month, which can be earlier than the latest staged one, and its 24 months must still be covered. The feature build reads only the
months of each material's own window. (The backtest fits months 1 to 12 and simulates 13 to 24 of the same 24-month window, so it needs nothing older.)
Expected size: the extract holds about 848,000 movement rows for the two scoped plants across all materials, of which issue and reversal movements for OAR-scope material-plants
inside 30 months are a small fraction. This is an estimate, not a measurement: no staging run has been made against the real extract from this branch, and the figure is to be
read from `i7_staging_run.issue_lines_staged` after the first one and recorded here. Until it exists, or when a
material-plant has no lines: `mean_issue_size = monthly net qty / issue_count`, `p75_issue_size` and `max_issue_size`
are not available, and `issue_size_source = MONTHLY_AVERAGE` (otherwise `ISSUE_LINES`). Methods that need p75 use the mean
and say so in the trace.

### 5.3 History tier

Existing `history_status` thresholds are kept (at least 5 non-zero months and at least 6 months of history for SUFFICIENT). The tier
is a view of them plus the effective window:

| Tier | Rule | Maps from `history_status` |
| --- | --- | --- |
| RICH | `SUFFICIENT` | SUFFICIENT |
| SPARSE | At least 1 net issue in the effective window, not SUFFICIENT, effective window at least 6 months | COLD_START |
| NONE | 0 net issues in the effective window | NO_HISTORY, or COLD_START with consumption that nets to 0 |
| TOO_NEW | Effective window under 6 months (`HistoryGatePolicy.minimum_history_months`) | COLD_START |
| MISSING_DATA | Window unusable | MISSING_DATA (NOT_EVALUABLE, fail closed) |

### 5.4 Demand pattern

Reuse `features/classification.py::classify_demand` (ADI and CV-squared, cutoffs 1.32 and 0.49, `<=`, UNCLASSIFIED when
either is missing). SMOOTH and ERRATIC are frequent; INTERMITTENT and LUMPY are slow. **The stored `demand_class` cannot be read as is:** it is
UNCLASSIFIED for every COLD_START and NO_HISTORY row, which is exactly the SPARSE and NONE population, and the stored OAR
statistics are over the whole extract. Phase 1 therefore computes the window statistics (section 5.1) and the pattern for OAR rows itself, with
`classify_demand`, and stores them as new columns; the existing columns keep their meaning. A SPARSE material-plant uses the slow-mover
path whatever its class.

### 5.5 Lead time and service level

- Lead time `L` (days) and `sigma_L = 0.3 x L` come from `inventory/lead_time.py` as it is. For OAR **only**, when PLIFZ is
  missing or 0: the median observed PO lead time (goods receipt date minus PO created date, valid POs only), then
  `lead_time_default_days`, else NOT_EVALUABLE (`NOT_EVALUABLE_LEAD_TIME`). `lead_time_source` is one of `PLIFZ`,
  `PO_MEDIAN`, `POLICY_DEFAULT`. `Lm = L / 30.44`, `sigma_Lm = sigma_L / 30.44`.
- Service level and z come from `service_level.resolve` by the row's criticality. Unsigned outside dev: SERVICE_LEVEL_UNSET,
  NOT_EVALUABLE, no value. Nothing defaults.

### 5.6 Shared output rules

- Whole units, rounded up once at the end. `recommended_safety_stock = 0` (shown as "not recommended", never as a value to approve).
- `variability_cover` (the term that would have been safety stock) is stored in the trace and is **inside** the ROP.
- `Max = ROP + max( ceil(monthly_estimate x order_cycle_months), ceil(issue_size) )`, with `issue_size` = mean issue size.
  The monthly estimate is the mean for `oar_statistic` and the forecast F for `oar_model`. Floor: `Max >= ROP`.
- Max above 12 months of own usage sets the review flag `MAX_ABOVE_12M_USAGE`. It is a flag, not a cap.

## 6. Section B: `oar_statistic`

All paths: `ROP = ceil( E[LTD] + variability_cover )`.

**B1. SMOOTH and ERRATIC, normal approximation** (`safety_stock.normal` as it is):

```text
D = mean monthly qty,  sigma = std of monthly qty (zero months included)
variability_cover = z x sqrt( Lm x sigma^2 + D^2 x sigma_Lm^2 )
E[LTD] = D x Lm
ROP = ceil( E[LTD] + variability_cover )
```

**B2. INTERMITTENT, SPARSE (and LUMPY without a usable simulation): compound-Poisson** (`safety_stock.compound_poisson` as it is):

```text
p = effective months / demand_months        (mean interval between demand months)
lambda = Lm / p
mu_nz, sigma_nz = mean and std of the non-zero monthly quantities
variability_cover = z x sqrt( lambda x ( sigma_nz^2 + mu_nz^2 ) )
E[LTD] = lambda x mu_nz
ROP = ceil( E[LTD] + variability_cover )
```

A demand **event** is a non-zero month here, exactly as in the existing Path B. This is the one reading that needs no new data.

**B2, few expected events (exact tail).** The normal cover is not valid when little demand is expected in the lead time, and rounding it up can overshoot by a whole unit. For the
pump liner (0.17 events expected, 1 unit each, 98%) the raw ROP is 1.016, which rounds to 2, although P(0 events) = 0.844 and P(at most 1 event) = 0.987: one unit already covers 98.7% of
lead times and two cover 99.93%. So when `lambda = Lm / p` is below `exact_tail_below_events` (1.0) the ROP is the smallest whole `q` with `P(D <= q) >= service level`, where
`D` is the sum of `N ~ Poisson(lambda)` sizes of mean `mu_nz` and standard deviation `sigma_nz` (the sum of `n` sizes taken as normal; exact for steady sizes). `ROP >= 1` whenever there is any demand, as in every other
path. The trace keeps the normal approximation beside it (`normal_approximation_rop_raw`, `normal_approximation_rop`) and `variability_cover` is `ROP - E[LTD]`. Code: `oar/sizing/tail.py`.
Counting single issues as events is a possible refinement once issue lines exist (open question, section 12).

**B3. LUMPY: Monte Carlo** (`monte_carlo.simulate`, 10,000 draws, seed derived from material, plant and formula version, sizes sampled only from observed non-zero
months, at least 2 of them). Its result is the simulated quantile minus the simulated mean. `ROP = ceil( simulated mean + that value )`, and that value is stored as `variability_cover`.
If it cannot run, B2 is used and the reason recorded.

**B4. Max** follows 5.6. Every intermediate value goes in the trace.

## 7. Section C: `oar_model`

### C0. From a forecast to ROP and Max (SES and SBA)

1. One-step-ahead in-sample forecasts over the effective window. Error `e_t = actual_t - forecast_t`.
2. `sigma_e` = RMSE of the errors, at least `min_error_points` (6) points; otherwise fall back (section 9).
3. `variability_cover = z x sqrt( Lm x sigma_e^2 + F^2 x sigma_Lm^2 )`. The `sigma_Lm` term is present because `sigma_L = 0.3 x L` is always positive under the PLIFZ rule.
4. `ROP = ceil( F x Lm + variability_cover )`. Max per 5.6 with F.

### C1. `auto` selection

SBA is used only when at least `exact_tail_below_events` demand events are expected in the lead time (`Lm x demand months / window months`). Below that its normal cover on the forecast error is not valid, so
`oar_statistic` (exact tail) answers and `FEW_EXPECTED_EVENTS_IN_LEAD_TIME` is recorded. SES is not subject to this: it serves frequent demand.

| Pattern and tier | Model |
| --- | --- |
| SMOOTH or ERRATIC, RICH, at least 12 effective months | SES |
| INTERMITTENT or LUMPY, RICH | SBA |
| SPARSE with at least 2 demand months | SBA |
| SPARSE with fewer than 2 demand months | `oar_statistic` (B2) |
| Any of the above when `I7_OAR_LIGHTGBM_ENABLED`, the C3 data rule is met, and LightGBM beat SES / SBA for that pattern in the latest backtest | LightGBM |
| NONE, TOO_NEW | Section 8 |

If `I7_OAR_MODEL_TYPE` names one model, it is used where its data rule is met, otherwise the fallback chain applies.

### C2a. SES

Existing `forecasting/ses.py`: `level_t = alpha x y_t + (1 - alpha) x level_(t-1)`, initialised at the first observation, alpha from the 0.05 to 0.95 grid
by lowest one-step absolute error (ties to the smaller alpha). F = final level. Data rule: at least 12 effective months. The chosen alpha is stored.

### C2b. SBA

Existing `forecasting/sba.py`: after each demand, `interval <- alpha x q + (1 - alpha) x interval` and `size <- alpha x d + (1 - alpha) x size`,
initialised from the first event; `F = (1 - alpha/2) x size / interval`; alpha from 0.05, 0.10, 0.15, 0.20 by the existing criterion. Data rule:
at least 2 demand months. Errors for `sigma_e` use all months from the first month the state has two events, zero months included.
The in-sample forecast helpers return the one-step forecasts from the same recurrence code the existing functions use (the existing `forecast`
functions are rewritten on top of it), with a regression test that their final rates are unchanged (Phase 3).

### C3. LightGBM

**Decisions approved for Phase 4** (built; section 24):

1. **Extend `forecasting/lightgbm_model.py`, do not alter it.** It trains next-month demand at the highest signed service level on demand-only features (`demand-only-1`) and feeds stock-item forecasting. C3 needs a different target (lead-time demand over `H = ceil(Lm)` months), a quantile per service level, a Tweedie point model and more features, so a second feature version `lead-time-demand-1` is added (it calls the existing `build_features` for its demand group and appends the rest), with a separate trainer and scorer. A regression test pins that the `demand-only-1` features and outputs do not change.
2. **Artifacts live in a new table `i7_oar_lightgbm_model`** (nothing is saved today): version, training window, feature list, metrics, seed, gate result, model count, and the model text (`booster.model_to_string()`). Training is a separate entry point, not part of a pipeline run. An optional setting `I7_OAR_LIGHTGBM_MODEL_VERSION` pins a version; the default is the latest artifact whose gate passed.
3. **One quantile model per distinct signed service level, plus one Tweedie model.** The count is reported with the metrics.
4. **An approved artifact is one whose saved gate passed AND `I7_OAR_LIGHTGBM_ENABLED=true`** (the human switch). With no artifact, or a failing gate, `auto` falls back along the chain and records it (`LIGHTGBM_NOT_AVAILABLE` until Phase 4 exists).
5. Fewer than `exact_tail_below_events` expected events in the lead time: the exact statistic ROP, recorded in `fallback_reason`, for LightGBM too.

Reuse `forecasting/lightgbm_model.py` (global pooled model, one training step, quantile from the service level, training refuses
with `NOT_EVALUABLE_SERVICE_LEVEL_UNSET` when it is unsigned). Planned extensions, all behind `I7_OAR_LIGHTGBM_ENABLED=false`:

- Target: demand over the next `ceil(Lm)` months; a quantile model at the service level gives the lead-time demand covered, which is the ROP
  directly (`variability_cover = ROP - E[LTD]`, trace only). A point model on next-month demand gives F for Max.
- Features: the existing demand features, plus lead time and its source, criticality, plant, material group and price band, added only if they are
  available at training time. `FEATURE_VERSION` changes when they are.
- Validation: time-based, rolling-origin, never shuffled; pinball loss, coverage against target, MAE and bias of F, compared with SES and SBA on the same splits.
- Gate: a pattern segment uses LightGBM only if it beats SES / SBA on pinball loss and coverage is within 2 points of the target.
- Per-row contributions: `pred_contrib=True`, top 5 in the trace. No `shap`.
- Reproducibility: fixed seed, saved artifact with version, training window, feature list and metrics; the model version is stamped on every row that uses it.
  If no approved artifact exists: fall back to SBA / SES and record why.
- Data rule at scoring: at least 12 effective months.
- Local note: LightGBM needs `libomp` on macOS; an environment issue, not a code change (section 24).

### C4. Guards

- A negative or NaN forecast is treated as 0 and recorded. If F = 0 but the material had demand in the last 12 months, fall back to `oar_statistic` (B2).
- If the model ROP is above `model_diverge_ratio` times, or below 1/ratio of, the `oar_statistic` ROP (from shadow mode), add `MODEL_DIVERGES_FROM_STATISTIC`. The value is not overridden.

## 8. Section D: no or too little own history (both new methods)

| Criticality | History tier | Result |
| --- | --- | --- |
| NORMAL, DORMANT, CAPITAL and other non-qualifying tiers | NONE or TOO_NEW | **No value, NOT_EVALUABLE**, blocking reason `INSUFFICIENT_HISTORY`: "insufficient history, re-evaluated automatically once the window reaches 6 months". The conversion verdict stays as computed (for example ELIGIBLE on 5 issues in 3 months). |
| NORMAL, DORMANT, CAPITAL and other non-qualifying tiers | RICH, SPARSE | Sized by the method or its fallback. |
| CRITICAL, IMPACT, INSURANCE | NONE or TOO_NEW | **No ROP or Max.** Action `CRITICALITY_REVIEW`: "No usage in the last N months. Confirm whether this part is a production stopper. If not, change its criticality to Normal and it stays on OAR. If it is, approve an insurance minimum." Insurance minimum (`insurance_min_rop`, `insurance_min_max`) offered as an explicit reviewer choice, not pre-selected. |
| CRITICAL, IMPACT, INSURANCE | SPARSE | Sized normally (method or fallback) **and** flagged `CRITICALITY_REVIEW`. |
| OBSOLETE | any | Never eligible, unchanged. |

With `I7_OAR_DONOR_FALLBACK_ENABLED=true`, donor values appear only on `CRITICALITY_REVIEW` rows as "From similar materials, not this material's usage", and never become the recommended values.
When the method is `similarity`, today's behaviour (including the history gate) is kept exactly.

## 9. Fallback chain and decision table

Chain (every step recorded in `fallback_reason`):

```text
LightGBM --> SBA or SES (by pattern) --> oar_statistic --> no-history handling (section 8)
```

`similarity` is never an automatic fallback for either new method. It runs only when selected (or as the labelled donor reference in section 8).

| Selected method | Tier | Pattern | Criticality | Model used | Action |
| --- | --- | --- | --- | --- | --- |
| `similarity` | any | any | any | Existing donor logic | Existing history gate and behaviour |
| `oar_statistic` | RICH | SMOOTH, ERRATIC | any | B1 normal | Size |
| `oar_statistic` | RICH | INTERMITTENT | any | B2 compound-Poisson | Size |
| `oar_statistic` | RICH | LUMPY | any | B3 Monte Carlo (else B2) | Size |
| `oar_statistic` | SPARSE | any | non-qualifying | B2 | Size |
| `oar_statistic` | SPARSE | any | CRITICAL / IMPACT / INSURANCE | B2 | Size + `CRITICALITY_REVIEW` flag |
| `oar_statistic` or `oar_model` | NONE, TOO_NEW | any | CRITICAL / IMPACT / INSURANCE | none | `CRITICALITY_REVIEW`, no value |
| `oar_statistic` or `oar_model` | NONE, TOO_NEW | any | non-qualifying | none | No value; stays OAR |
| `oar_statistic` or `oar_model` | MISSING_DATA | any | any | none | NOT_EVALUABLE |
| `oar_model` (auto) | RICH, 12+ months | SMOOTH, ERRATIC | any | SES | Size |
| `oar_model` (auto) | RICH | INTERMITTENT, LUMPY | any | SBA | Size |
| `oar_model` (auto) | SPARSE, 2+ demand months | any | any | SBA | Size |
| `oar_model` (auto) | SPARSE, under 2 demand months | any | any | B2 | Size |
| `oar_model` | any | any | any | Any model whose data rule fails | Fallback chain |

Any row where the service level or lead time is unavailable is NOT_EVALUABLE (`SERVICE_LEVEL_UNSET`, `NOT_EVALUABLE_LEAD_TIME`) whatever the method. That is a blocker, not a fallback: no reason is added to `fallback_reason`.

**Fallback reasons** (each step down the chain is recorded, in order, `;`-separated):

| `fallback_reason` | When | Falls to |
| --- | --- | --- |
| `LIGHTGBM_NOT_AVAILABLE` | LightGBM asked for (`I7_OAR_MODEL_TYPE=lightgbm`, or `auto` with `I7_OAR_LIGHTGBM_ENABLED`) and no approved artifact is loaded (none trained, no gate passed, or the switch is off) | the model `auto` would pick |
| `LIGHTGBM_NEEDS_12_MONTHS` | fewer effective months than `lightgbm_min_effective_months` | the model `auto` would pick |
| `LIGHTGBM_NOT_VALIDATED_FOR_<pattern>` | the artifact's gate did not pass for this demand pattern | the model `auto` would pick |
| `LIGHTGBM_NO_MODEL_FOR_SERVICE_LEVEL` | the signed matrix gives this material a level the artifact has no quantile model for (the matrix changed since training) | the model `auto` would pick |
| `LIGHTGBM_SCORE_FAILED` | scoring raised (recorded, never propagated) | `oar_statistic` |
| `PATTERN_UNCLASSIFIED` | RICH material with no demand pattern | `oar_statistic` |
| `SES_NEEDS_12_MONTHS` | fewer effective months than `ses_min_effective_months` | `oar_statistic` |
| `SPARSE_UNDER_2_DEMAND_MONTHS`, `SBA_NEEDS_2_DEMAND_MONTHS` | fewer demand months than `sba_min_demand_months` | `oar_statistic` |
| `FEW_EXPECTED_EVENTS_IN_LEAD_TIME` | SBA or LightGBM, and fewer than `exact_tail_below_events` events expected in the lead time | `oar_statistic` (exact tail) |
| `NO_MONTHLY_SERIES`, `SERIES_LENGTH_MISMATCH` | the series is not on the context, or is not the effective window | `oar_statistic` |
| `TOO_FEW_ERROR_POINTS_n_OF_6` | fewer than `min_error_points` in-sample forecasts | `oar_statistic` |
| `FORECAST_ZERO_WITH_RECENT_DEMAND` | the forecast is 0 (or negative or not finite, clamped to 0 and recorded) and the last 12 months had demand | `oar_statistic` |
| `FORECAST_ZERO` | the forecast is 0 and the last 12 months had no demand | `oar_statistic` |
| (Section D) | tier NONE, TOO_NEW or MISSING_DATA | decided before any model is tried, so it is not a fallback |

## 10. Row identity, shadow mode and outputs

- `SizingResult`: `rop`, `max_stock`, `safety_stock` (always 0), `variability_cover`, `method_requested`, `method_used`, `model_type`, `fallback_reason`, `confidence`,
  `history_tier`, `demand_pattern`, `lead_time_source`, `age_source`, `issue_size_source`, `review_flags`, `trace`.
- `method_requested` and `method_used` are stored on every row. The requested method is part of the row identity through a `formula_version` suffix
  (same mechanism as `+oar-no-ss` and `+oar-hist-gate`), and `RECOMMENDATION_FORMULA_VERSION` is bumped, so switching methods writes new rows and
  never changes a row already in review. Protected rows (`PROTECTED_STATUSES`) are untouched, as now.
- Shadow mode writes the other methods' ROP and Max into the trace only.
- Confidence: for the new methods it reflects history tier and error points, not neighbour count and similarity. The grading rule is a Phase 5 sign-off item.

## 11. Business blockers

1. **The service-level matrix is unsigned.** `oar_statistic` and `oar_model` both need a service level per criticality. Outside dev they return
   `SERVICE_LEVEL_UNSET` and no value until Vedanta signs it. LightGBM is additionally blocked because its quantile is the service level.
2. Everything marked **[NEEDS SIGN-OFF]** in section 4.

## 12. Open questions for the business

1. **Service-level matrix:** who signs it, and when? Until then these methods only produce values in dev.
2. **Insurance minimum:** is ROP 0 and Max 1 right for a CRITICAL, IMPACT or INSURANCE part with no usage?
3. **`order_cycle_months`:** is 3 right for Max?
4. **Switching `I7_OAR_SIZING_METHOD`:** the default is `similarity`. Which method should it move to, and only after the Phase 7 backtest?
5. ~~The existing blend~~: decided, deprecated and left as is (section 2). Delete after the Phase 7 backtest?
6. **High-usage new materials:** a new material with 5 issues in 3 months is ELIGIBLE (usage above 4) but has an effective window under 6 months, so for non-qualifying
   criticality it gets no value until the window reaches 6 months (section 8). Should such materials instead be sized from a short window (for example at least 3 months and at least 5 issues)?
7. **Demand event basis for compound-Poisson:** non-zero months (proposed, no new data) or single issues (needs the Phase 1 table).
8. **List visibility:** should SPARSE material-plants with a value be listed under the new methods, given today's rule hides COLD_START OAR rows?
9c. **LightGBM gate values and the switch** (a business and data-science decision): `lightgbm_coverage_tolerance` (0.02) and `lightgbm_min_validation_rows` (200) are placeholders for the gate that decides which demand patterns may use LightGBM. Whether to turn `I7_OAR_LIGHTGBM_ENABLED` on at all is decided only after a `train --dry-run` on the real extract shows a pattern passing (section 24).
9b. **Who may decide a criticality review** (a business question): the setting `I7_OAR_CRITICALITY_REVIEW_ROLES` / `OarSizingPolicy.criticality_review_roles` defaults to Inventory Controller and Engineering Head. The caller must hold the role they claim, and it must be on this list (403 `ROLE_NOT_ALLOWED` otherwise).
9a. **Exact-tail threshold and SBA:** `exact_tail_below_events` = 1 is a placeholder. It decides which slow movers use the exact quantile and which may use SBA at all (section 16). Calibrate it on the real extract and the Phase 7 backtest.
9. **Manual conversion requests:** a NOT_ELIGIBLE row without a ROP and Max cannot be requested, as today. Is that right for NONE and TOO_NEW rows? (Separately, approved manual requests are not adoption-tracked today.)

## 13. Worked examples

Illustrative inputs. Service levels are illustrative only. Month = 30.44 days, `sigma_L = 0.3 x L`, safety stock 0.

### 13.1 `oar_statistic`, SMOOTH (B1)

D = 10 units/month, sigma = 3, L = 45 days, illustrative 95% (z = 1.645).
`Lm = 1.478`, `sigma_Lm = 0.443`. `variability_cover = 1.645 x sqrt(1.478 x 9 + 100 x 0.1967) = 9.45`. `E[LTD] = 14.78`.
**ROP = ceil(24.23) = 25.** Max = 25 + max(ceil(10 x 3), ceil(10)) = **55**. Safety stock 0.

### 13.2 `oar_statistic`, the LINER HS/CS suction side shell pump (B2)

CRITICAL, 2 issues in 12 months, L = 31 days, price R 3,344. Assumed for the example: two non-zero months of 1 unit each in a 12-month effective window; illustrative 98% (z = 2.053749).
History tier SPARSE (existing status COLD_START; the stored `demand_class` would be UNCLASSIFIED, so the pattern is computed in Phase 1: ADI 6, so slow-moving).

| Step | Value |
| --- | --- |
| Net issues, window | 2 issues in 12 months (2 demand months) |
| Lead time | 31 days: `Lm` = 1.0184 months, `sigma_Lm` = 0.3055 |
| Interval, events expected in the lead time | `p` = 12 / 2 = 6; `lambda` = 0.1697 (under 1, so the exact tail is used) |
| Issue size | `mu_nz` = 1, `sigma_nz` = 0 (mean issue size 1, from the monthly average) |
| Service level, z | 98% (illustrative), z = 2.053749 |
| Events needed, `k` | P(N=0) = 0.8439, P(N<=1) = 0.9871 >= 0.98, so `k` = 1 |
| Normal approximation (for comparison) | cover 0.8461, `ROP_raw` = 0.1697 + 0.8461 = 1.0158, rounded up = 2 |
| **ROP** | smallest `q` with P(D <= q) >= 0.98: `q` = 1 (covers 98.71%); raw 1, final **1** |
| Max components | cycle term ceil(2/12 x 3) = 1, issue-size term ceil(1) = 1; Max = 1 + max(1, 1) = **2**; floor ROP not needed |
| Safety stock | 0 (`variability_cover` = ROP - E[LTD] = 0.830, inside the ROP) |
| Flags | `CRITICALITY_REVIEW` (CRITICAL with SPARSE history). `MAX_ABOVE_12M_USAGE` does not fire: Max 2 is not above the 2 units used in a year |

An earlier version of this method gave ROP 2 and Max 3 here (and the usage flag): the normal approximation applied outside its range. The result is based only on this material's own usage; no donor
values are involved. (Today's similarity result for this part was ROP 0 to 2, Max 0 to 2, 58% from five similar materials.)

### 13.3 `oar_model`, SES (C0, C2a)

Monthly series: 4, 6, 5, 7, 6, 8, 7, 9, 8, 10, 9, 11 (12 months). Fixed alpha 0.3 for the example (the real run chooses it from the grid).
Final level F = 9.23. One-step errors (11 points) give `sigma_e` (RMSE) = 1.81. L = 30.44 days (`Lm = 1`), `sigma_Lm = 0.3`, illustrative 95% (z = 1.645).
`variability_cover = 1.645 x sqrt(1 x 1.81^2 + 9.23^2 x 0.09) = 5.44`. **ROP = ceil(9.23 + 5.44) = 15.** Max = 15 + max(ceil(27.7), ceil(F)) = **43**.

### 13.4 `oar_model`, SBA (C0, C2b)

Monthly series: 0, 3, 0, 0, 4, 0, 0, 0, 2, 0, 5, 0 (4 demand months). Fixed alpha 0.1. Final size 3.191, interval 2.261, `F = 0.95 x 3.191 / 2.261 = 1.3408` per month.
In-sample one-step forecasts exist from month 6 (after the second event) to month 12: 7 error points (at least 6), `sigma_e` = 1.8411.
Lead time 120 days (`Lm` = 3.942, `sigma_Lm` = 1.183): `lambda` = 3.942 x 4 / 12 = 1.31 events expected, so SBA applies. Illustrative 95% (z = 1.644854).
`variability_cover = 1.644854 x sqrt(3.942 x 1.8411^2 + 1.3408^2 x 1.183^2) = 6.554`; `E[LTD]` = 5.286; **ROP = ceil(11.840) = 12.** Mean issue size 3.5: Max = 12 + max(ceil(4.02) = 5, ceil(3.5) = 4) = **17**.
With the 30.44 day lead time used elsewhere, only 0.33 events would be expected, SBA would not be used, and `oar_statistic` would answer (`FEW_EXPECTED_EVENTS_IN_LEAD_TIME`).

### 13.5 `oar_model`, LightGBM

No numeric example: it needs a trained artifact whose gate passed on the real extract. The tests check the arithmetic around the model, not learned numbers. The reason text will name the top contributions (for example "usage in the last 6 months, months since last issue, lead time"), taken from `pred_contrib=True`.

## 14. Phase 1 as built (shared inputs and settings, no sizer)

| Area | What exists |
| --- | --- |
| Settings | `I7_OAR_SIZING_METHOD`, `I7_OAR_MODEL_TYPE`, `I7_OAR_SIZING_SHADOW`, `I7_OAR_LIGHTGBM_ENABLED`, `I7_OAR_DONOR_FALLBACK_ENABLED`, `I7_OAR_ORDER_CYCLE_MONTHS`, `I7_OAR_INSURANCE_MIN_ROP`, `I7_OAR_INSURANCE_MIN_MAX`, `I7_OAR_LEAD_TIME_DEFAULT_DAYS` in `core/config.py` and `.env.example`; every other value of section 4 is a default of `OarSizingPolicy` (`policy/thresholds.py`), held as `PolicyDocument.oar_sizing`. `dev_fixtures.oar_sizing_policy()` builds it from the settings. **No code reads `method` yet**, so no recommendation changes. |
| Staging | New step `issue lines` (`adapters/extract.py::_stage_issue_lines`, last in `_STEPS`) fills `i7_staged_issue_line`; `i7_staged_material.created_on` takes MARA.ERSDA when `raw_mara` carries it (NULL otherwise); `i7_staging_run.issue_lines_staged` is the step's saved count. |
| Features | `features/oar_window.py` (pure) and `builder._oar_own_usage` fill the `oar_*` columns of `i7_material_feature` for OAR-scope material-plants (section 5). `demand_class`, `adi`, `history_status` and every existing column are unchanged. |
| Migration | `alembic/versions/c9e4b27a6d51_i7_oar_sizing_inputs.py`, additive; the downgrade drops it all. |
| Shared code | Issue netting moved to `i7/issue_lines.py`; `oar/blend.py` and `blend_path` use it. Behaviour and the blend's flag are unchanged. |

Not done in Phase 1, on purpose: the SES and SBA in-sample helpers (Phase 3), any sizer, the `method` in row identity (Phase 5).

## 15. Phase 2 as built (interface, similarity wrapper, `oar_statistic`)

All in `app/initiatives/i7/oar/sizing/`. Nothing in the pipeline calls it yet (Phase 5).

| File | What it holds |
| --- | --- |
| `base.py` | `MaterialContext` (built from a feature row with `from_feature`), `SizingResult`, `SizingStatus` (`SIZED`, `NOT_EVALUABLE`, `CRITICALITY_REVIEW`) and the `OarSizer` interface: `size(context, policy) -> SizingResult`. |
| `registry.py` | `register`, `sizer_for(method)`, `sizer_for_policy(policy)`. A method with no sizer (`oar_model` until Phase 3) raises `SizerNotAvailable`; it is never answered by another method. |
| `similarity.py` | `SimilaritySizer`: calls `oar.service.summarise_neighbours` and `recommendations.builder.history_gate_reason`, the code that runs today. Checked against a saved fixture (`tests/i7/fixtures/oar_similarity_sizing.json`, 16 cases) and against the live functions. |
| `statistic.py` | `StatisticSizer`: Section B and Section D. B1 uses `safety_stock.normal`, B2 uses `safety_stock.compound_poisson`; the variability cover is stored in the trace and is inside the ROP; safety stock is 0. |

`SizingResult` carries the spec's fields plus `status`, `action`, `blocking_reason`, `detail`, `review_flags`, `age_source` and `issue_size_source`. Not in Phase 2:
the LUMPY Monte Carlo path (B3; it needs the monthly series on the context, so LUMPY takes B2 and the trace says `lumpy_path = COMPOUND_POISSON (Monte Carlo is not wired yet)`),
confidence grading for the own-usage methods (`confidence` is `None`), the fallback chain and the model sizers (Phase 3), shadow mode and the pipeline wiring (Phase 5).

Decisions taken where the spec was silent, to confirm:

- A material with one demand month has no spread, so `sigma_nz` is taken as 0 and the trace records `sigma_nz_source = ASSUMED_ZERO_SINGLE_DEMAND_MONTH`.
- A missing lead-time spread falls back to the policy factor (0.3 x lead time) and says so; a missing lead time is `NOT_EVALUABLE_LEAD_TIME`.
- RICH material with a frequent pattern but no standard deviation takes B2, not a guess.
- "Critical" for Section D is the conversion policy's own tier set (`criticality_trigger_tiers`: CRITICAL, IMPACT, INSURANCE).
- `SERVICE_LEVEL_UNSET` covers an unsigned matrix, a matrix silent on the tier, and an absent or unrecognised tier. Nothing is defaulted.

## 16. Phase 3 as built (`oar_model`: SES and SBA)

| Area | What exists |
| --- | --- |
| Recurrence | `forecasting/ses.py` and `sba.py` are written on one recurrence each (`levels` / `states`); `fit_level`, `smooth`, `select_alpha` and `forecast` use it, and the new `one_step_forecasts` helpers return the fitted series from the same code. A regression test compares every old output with a verbatim copy of the old modules over about 600 seeded series (`tests/i7/test_forecasters_shared_recurrence.py`, `tests/i7/reference/`). |
| Series | `MaterialContext.monthly_qty` is the effective window's monthly series; `features.oar_window.monthly_series(rows, window)` builds it from the staged rows (zeros included, each month floored at 0). The pipeline loads it in Phase 5. |
| Sizer | `oar/sizing/model.py::ModelSizer` (registered as `oar_model`): C0, C1, the fallback chain and the C4 guards. Shared with `oar_statistic` through `oar/sizing/common.py` (Section D, service level and lead time, Max and flags). |
| Selection | As C1, using the existing alpha grids from the policy and the existing alpha criteria (SES: one-step absolute error; SBA: final rate against mean demand). `I7_OAR_MODEL_TYPE=ses` or `sba` forces a model where its data rule is met. |
| LightGBM | Built in Phase 4 (section 24): answers first when asked for or enabled, from an APPROVED artifact only. Without one the chain records `LIGHTGBM_NOT_AVAILABLE` (or the more specific reason) and carries on with the model `auto` would pick. It never raises. |
| Chain | SES or SBA, then `oar_statistic`, then Section D. Each step down is recorded, in order, in `fallback_reason` (for example `LIGHTGBM_NOT_AVAILABLE;SPARSE_UNDER_2_DEMAND_MONTHS`). A missing service level or lead time is a blocker, not a fallback. |
| Guards | A negative or non-finite forecast is treated as 0 and recorded. A forecast of 0 falls to `oar_statistic` (`FORECAST_ZERO_WITH_RECENT_DEMAND`, or `FORECAST_ZERO` without demand in the last 12 months). A model ROP more than 3x, or under a third of, the statistic ROP (computed inside) is flagged `MODEL_DIVERGES_FROM_STATISTIC`, never overridden. |
| Fallback reasons | `NO_MONTHLY_SERIES`, `SERIES_LENGTH_MISMATCH`, `SES_NEEDS_12_MONTHS`, `SBA_NEEDS_2_DEMAND_MONTHS`, `SPARSE_UNDER_2_DEMAND_MONTHS`, `PATTERN_UNCLASSIFIED`, `TOO_FEW_ERROR_POINTS_n_OF_6`, `FEW_EXPECTED_EVENTS_IN_LEAD_TIME`, `FORECAST_ZERO*`, `LIGHTGBM_NOT_AVAILABLE`. |

Decisions taken where the spec was silent, to confirm:

- The cover is `z x sqrt(Lm x sigma_e^2 + F^2 x sigma_Lm^2)`, as C0 says; the plain `z x sigma_e x sqrt(Lm)` is kept in the trace as `demand_error_cover`.
- A forecast of exactly 0 with no recent demand also falls to the statistic (`FORECAST_ZERO`; the spec covers only the case with recent demand). Sign-off item 15 in section 3.
- A ROP is at least 1 whenever there is demand (sign-off item 14 in section 3).
- **SBA is limited to materials expecting at least one demand event in the lead time** (`exact_tail_below_events`). The effect is that for many real slow movers, whose lead time is shorter than their interval between demands, `oar_model` will answer through `oar_statistic`. The Phase 7 report should show how often. Without the limit the pump liner got ROP 2 / Max 4 from SBA when its two issues fell early in the year, and ROP 1 / Max 2 from the statistic when they fell late.

## 17. Phase 5 as built (the methods in the pipeline)

The default is still `similarity`, and a saved-fixture test (`tests/i7/test_oar_sizing_pipeline_similarity.py`, 48 rows captured before this phase) proves a similarity row is column-for-column what it was, formula version included.

| Area | What exists |
| --- | --- |
| Generation | `recommendations/service.py::generate_recommendations` branches on `oar_sizing.method`. `similarity`: the donor path, untouched. Otherwise every OAR material-plant of the feature store (`repository.load_own_usage_inputs`, a LEFT JOIN to the donor result) goes through `builder.build_own_usage_recommendation`, which calls `sizer_for_policy(policy)` and maps the `SizingResult` onto a row. A material the similarity run did not cover is still sized. For `oar_model` the effective-window series is loaded in one grouped read (`load_effective_series`). Held rows (in approval, awaiting SAP) are skipped before anything is built, exactly as on the similarity path. |
| History | `history_gate_reason` is unchanged and used only by `similarity`. The own-usage methods use Section D: no value and `CRITICALITY_REVIEW` for a critical material with NONE or TOO_NEW history, `INSUFFICIENT_HISTORY` otherwise. |
| Row identity | **The method and a hash of all of `oar_sizing` are in the formula version**: `+oar-size:<method>:<8 hex>` (`types.sizing_identity`), so switching a method, or any of its settings, writes new rows and never reuses an old one. `similarity` has no suffix: its rows keep today's identity. **`RECOMMENDATION_FORMULA_VERSION` is deliberately not bumped** (see below). |
| Columns | `i7_recommendation.sizing_method_requested`, `_used`, `_model_type`, `_model_version`, `_fallback_reason`, `_history_tier`, `_demand_pattern`, `_lead_time_source`, `_review_flags`, `_action`; `insurance_min_rop`, `insurance_min_max`; `criticality_review_choice`, `_by`, `_at`. All nullable; NULL means a row stored before the methods (made by `similarity`). Similarity rows now say `similarity` in the first two. Migration `d1a5c7e3b902`. |
| Safety stock | An own-usage row stores `recommended_safety_stock = 0`; the expected-impact figures show no safety-stock change. |
| Shadow | `I7_OAR_SIZING_SHADOW`: when an own-usage method is selected, the other methods' status, ROP and Max go into the trace (`shadow_<method>_*`), and the stored similarity result (`shadow_similarity_*`, with its OAR run id) when a donor run covered the material. A shadow that raises is recorded as `ERROR:<type>` and never fails the row. **Under `similarity` shadow adds nothing**, so a default row is untouched. |
| OAR stage | `sizing.similarity_run_needed(policy)`: the donor search runs when the method is `similarity`, or shadow, or the donor reference is on. With none of the three the pipeline skips the `oar` stage (the slowest) and logs it. |
| Donor reference | `I7_OAR_DONOR_FALLBACK_ENABLED`: on a CRITICALITY_REVIEW row only, `donor_reference_rop` / `_max` and a label in the trace. Never a recommended value. |
| Criticality review | A review row is NOT_EVALUABLE with `sizing_action = CRITICALITY_REVIEW`, no ROP or Max, and the insurance minimum on offer. `ledger.submit_for_approval` refuses it with a clear message until `ledger.choose_criticality_review` has recorded a choice: `NORMAL` (not a production stopper: its criticality is to be changed to Normal by the usual process and it stays on OAR; the row ends in `DOWNGRADE_RECOMMENDED`, see section 18) or `INSURANCE_MINIMUM` (the offered ROP and Max become the recommended values, safety stock 0, the row is READY_FOR_REVIEW and goes into the OAR chain like any other). Nothing is pre-selected. Ledger action `CRIT_REVIEW`. A sized SPARSE critical row carries the flag but is not held back. **Changed in Phase 6 (section 18): Normal is no longer REJECTED, the decision is kept, and a comment is required.** |
| Lists | `history_visible` and `_not_cold_start` decide an own-usage row by its tier, not by `history_status` (which would hide every SPARSE material, all COLD_START): sized, MISSING_DATA and review rows are listed; a NONE or TOO_NEW row that is NOT_ELIGIBLE and not a review is not (it returns by itself as history grows); **every ELIGIBLE row is listed (Phase 6)**. Rows with no method keep the old rule. |
| Similar materials | Removing or restoring a similar material is refused for an own-usage row (`NOT_AN_OAR_RECOMMENDATION`), and `sync_recommendations` never rebuilds one from a donor target. |

Decisions taken where the spec was silent, to confirm:

- **`RECOMMENDATION_FORMULA_VERSION` is not bumped** (approved). The spec says to bump it, but a bump re-keys every row (stock items too), so the next run would rewrite and re-explain through the AI every similarity and stock row for no change in them; the in-code design already avoids that with per-category suffixes (`+oar-no-ss`, `+stock-no-ss`). The method suffix gives own-usage rows a new identity, and similarity rows keep theirs. One line in `types.py` bumps it if you want it anyway.
- **Shadow is off under `similarity`** even when `I7_OAR_SIZING_SHADOW` is true (its default), because the default row must stay identical to today's.
- **Own-usage rows have `oar_run_id = NULL`** (not derived from a similarity run), so a new similarity run does not give an unchanged own-usage row a new identity.
- A reviewer choosing `NORMAL` was first closed as REJECTED; Phase 6 replaced that with its own status, `DOWNGRADE_RECOMMENDED` (section 18). The criticality change itself happens outside I07.

## 18. Phase 6 as built (decisions, API and app)

### The "Normal" outcome and the persisted decision

- **`DOWNGRADE_RECOMMENDED`** (display status **Closed**) is the outcome of choosing Normal. It is not a rejection: it is outside `REJECTED` and `SENT_BACK` in every count, `status_group=Rejected` does not return it, and the working-capital rule leaves an ELIGIBLE row in this status out (`why_not_counted`: "criticality downgrade recommended instead of a conversion"). `status` is 32 characters wide, so the name is short.
- **The decision is kept in `i7_criticality_review_decision`** (material-plant, choice, who, when, comment, the criticality and history tier it was made on, the insurance values). Every pipeline run writes new rows, so a decision on a recommendation row alone would be lost. One active decision per material-plant; a new one supersedes the old.
- **While the facts hold, the review is not raised again.** If the material's criticality (ZMM065) and its history tier are what they were, a run that would have raised CRITICALITY_REVIEW instead writes a `DOWNGRADE_RECOMMENDED` row (Normal) or a READY_FOR_REVIEW row carrying the chosen insurance values. If the criticality changes (including the intended change to Normal) or the tier changes, the decision is superseded (`CRITICALITY_CHANGED` or `HISTORY_TIER_CHANGED`) and, if the material still needs a review, it is raised again.
- **The inventory team's list** (`GET /recommendations/criticality-downgrades`, and `/export` as Excel) is the active Normal decisions: material, plant, description, current criticality, recommended Normal, who and when, the comment, tier, months read and issues. A row leaves it when the next pipeline run sees the criticality has changed. **It says what it is as of**: `as_of` on the list, an "As of (last pipeline run)" column on every row of the sheet and an "About this list" sheet, all the date of the last pipeline run (`last_rebuilt_at`), with the note that it is what that run saw, not live SAP. Between runs it can still show a material whose criticality was just changed in SAP.
- **A comment is required** for either choice. **The insurance minimum is recorded as not sized**: the ledger entry says "Values from the insurance-minimum choice, not sized", the row's `values_source` is `INSURANCE_MINIMUM` (`SIZED` for a sized row), and so does every later regenerated row, so approvers see it on the card.

### Visibility and switching

- **Every ELIGIBLE own-usage row is listed**, even one that cannot be sized (TOO_NEW, NONE, insufficient history): it shows as NOT_EVALUABLE with its reason. Only a NOT_ELIGIBLE row with NONE or TOO_NEW history stays hidden.
- **Switching `oar_statistic` to `similarity` and back** with the same upstream runs reuses the older row (the idempotency rule), which would leave the other method's row on top (the app shows the highest id per material-plant). Generation now steps the row on top aside by **marking it `SUPERSEDED`**, only when it is derived data nobody has touched (NOT_EVALUABLE or READY_FOR_REVIEW, version 1, never in the chain, no decision). **Nothing is deleted**: the row keeps its data, its previous status (`status_before_supersede`) and the id of the row that replaced it (`superseded_by_id`), and is made current again, with that status restored, if the method is switched back. If a row on top has been acted on, nothing changes and the run reports `not_resurfaced`. The reused row keeps its original `generated_at`, so it never presents as new. A row in the approval chain or awaiting SAP is protected as before: no method builds over it. A new feature run always writes new rows. A test runs six switches in a row and asserts every id ever written is still there.

### API

| Endpoint | What it does |
| --- | --- |
| `POST /recommendations/{id}/criticality-review` | Body `{actor_role, choice, comment}`. The caller must hold the role they claim (403 `ROLE_NOT_HELD`) and it must be one of the allowed review roles (403 `ROLE_NOT_ALLOWED`). 409 `INVALID_CRITICALITY_REVIEW` when the row is not waiting for a review; 422 for a missing comment or choice. |
| `GET /recommendations/{id}` | New `sizing` block (OAR rows): method requested and used, model, fallback chain, tier, pattern, lead-time source, flags, action, values source, insurance values, the reviewer's decision, the reason in plain words by method, key trace values, shadow results, the donor reference, and `show_donors` (true for similarity only). Also `sizing_method_used`, `sizing_review_flags`, `sizing_action`, `criticality_review_choice`, `values_source` on the list items and the detail. |
| `GET /sizing-method` | Admin only: the method and its switches in force. |
| `GET /recommendations/criticality-downgrades` and `/export` | The pending changes above. |
| `GET /recommendations/export` | The OAR layout (`OAR_COLUMNS`) adds ten columns after the existing ones: Sizing Method, Sizing Method Requested, Sizing Model, Sizing Fallback, History Tier, Demand Pattern, Lead Time Source, Review Flags, Criticality Review, Values Source. The Stock item layout, and the Min-Max to OAR export (which shares `CONVERSION_COLUMNS`), are unchanged. |
| ledger | A new action string `CRIT_REVIEW`, shown in the history as "Criticality review". |

### App (`Frontend/Init-7-8-13-Frontend`, `src/features/initiative-7`)

The review panel gains a "How this was sized" card (method and model, the backend's reason for non-similarity rows, the fallback chain, flag badges with their plain meaning, key values, the shadow comparison, a labelled donor reference); the similar-materials list shows only when `sizing.show_donors`. A pending review shows a "Review criticality" badge and a dialog with two explicit choices (nothing pre-selected, the insurance minimum's ROP and Max shown) and a required comment; "Convert OAR into Min-Max" is off with an explanation while a review is pending. Insurance rows carry an "Insurance minimum (not sized)" badge; a Closed row says "Criticality downgrade recommended" with who, when and why. Admins see a read-only "Sizing method" line. The OAR view has an "Export criticality changes (Excel)" button next to Export Excel. The stale comments about a 6-month window and an AND rule are corrected. The helpers are pure functions under `utils/` with tests; there are no component rendering tests in the repo, so the dialog and card are covered by those helpers, type-checking and lint only.

### To confirm

- **Who may answer a review is a policy setting** (`criticality_review_roles`, default Inventory Controller and Engineering Head), no longer "any role in the route". The detail sends the allowed roles (`sizing.review_roles`) and the app claims the first one the person holds. Open question 9b.
- Removing the unacted row on top (above) is the only deletion this work does; it is derived data nobody touched.
- The pending-changes list is refreshed by the pipeline, not live.

## 20. Superseded rows: what reads `i7_recommendation`

`SUPERSEDED` is a status. A status-based reader (anything that counts or filters by a named status) leaves it out without being touched; a reader that picks "the newest row of a material-plant" by highest id would see the superseded row on top, so each of those now adds `status <> 'SUPERSEDED'` (`not_superseded()` in `app/models/i7_recommendation.py`). **No table has a foreign key to `i7_recommendation`**: the ledger, versions, adoption and evidence tables link by the `recommendation_id` label, and `QuarterlyReportMaterial.recommendation_row_id` only records which row a saved value was copied from.

| Reader | How it picks rows | Superseded |
| --- | --- | --- |
| `api/i7/recommendations.py` `_latest_only`, `_latest_in_window`, the summary's `latest_per_material_plant` (the lists, counts, export, filters, Overview, quarterly material lists, adoption lists, adoption notices) | highest id per material-plant | **excluded** (test) |
| `api/i7/deps.py` `load_latest_recommendation` (every detail, workflow-state, submit, action, review and history route) | newest by `generated_at, id` for the label | **excluded** (test) |
| `recommendations/repository.py` `load_protected_material_plants`, `load_adoption_window_material_plants` | newest row's status | **excluded**; without it a superseded row on top would make an in-approval row look unprotected (test, every protected status) |
| `reporting/kpi_definitions.py` `_generated_in_period_ids`, `carried_forward_ids` (the quarterly population) | newest per material-plant in or before a period | **excluded** (tests) |
| `kpi_formulas/service.py` `current_base`, `kpi_formulas/example.py` | highest id | **excluded** (test) |
| `kpi_formulas/working_capital.py` | by status | **excluded** (test) |
| `manual_run.py` status counts (the confirmation dialog) | newest row per material-plant | **excluded** (test) |
| `reminders.py` `_is_latest` | newest for the label | **excluded** (test) |
| `reverse_conversion/repository.py` `fetch_alternatives`, `api/i7/reverse_conversion_excel.py` | newest stock-item row | **excluded** (test) |
| `api/i7/sizing.py` pending criticality changes | newest row of each decision | **excluded** (test) |
| `data_coverage.py`, `performance_trends.py`, `source_activity.py`, `runs.py` (`last_rebuilt_at`) | count or date of rows *generated* in a month | **included on purpose**: a superseded row was a real generation event |
| Ledger, versions, adoption, execution evidence | by `recommendation_id` label | not affected: a superseded row is never acted on |

Deleting is never done. The only place rows change is `_resurface` in `recommendations/service.py`.

## 21. What each phase touches (for planning)

| Phase | Backend files likely touched |
| --- | --- |
| 1 Shared features | `adapters/extract.py` (issue lines, ERSDA), `models/i7_staging.py`, `features/builder.py`, `policy/thresholds.py`, `policy/document.py`, `core/config.py`, one Alembic migration |
| 2 Interface, similarity wrapper, statistic | new `oar/sizing/` package; wraps `oar/estimate.py` and `oar/service.py` without changing them |
| 3 SES and SBA | `forecasting/ses.py`, `forecasting/sba.py` (in-sample helpers only), `oar/sizing/` |
| 4 LightGBM | `forecasting/lightgbm_model.py` (appended, existing functions untouched), new `oar_lightgbm/` package, `oar/sizing/model.py`, `i7_oar_lightgbm_model` table and migration (section 24) |
| 5 Integration | `recommendations/builder.py::history_gate_reason`, `recommendations/service.py`, `recommendations/types.py` (formula version), `api/i7/recommendations.py` (`history_visible`, `_actionable`), migration |
| 6 API and UI | `schemas/i7/recommendations.py`, the review panel and export (`live-decision-panel.tsx`, `recommendation-review-panel.tsx`), stale 6-month and AND-rule comments |
| 7 Backtest | new `app/initiatives/i7/oar_report/` package (section 22); no production file changed |

Nothing is written to SAP at any phase.

## 22. Phase 7: backtest, distribution and calibration reports

Tooling, not pipeline: `app/initiatives/i7/oar_report/`. **Read-only** (a test asserts no table changes), no network, run on a
non-production database. Nothing in the pipeline imports it.

```
python -m app.initiatives.i7.oar_report backtest     --out <folder>
python -m app.initiatives.i7.oar_report distribution --out <folder>
python -m app.initiatives.i7.oar_report calibrate    --out <folder>
python -m app.initiatives.i7.oar_report all          --out <folder> [--granularity weekly|daily] [--max-cases N]
                                                     [--tolerance 0.02] [--knee-gain 0.005] [--min-evidence 30]
```

It uses the same policy a pipeline run does (`default_policy()`): the signed service-level matrix, or on non-production only
`I7_DEV_MOCK_SERVICE_LEVEL=true` (illustrative levels; the report says so in its first lines, and says loudly when the matrix is
unsigned and nothing can be sized). It writes `oar_sizing_report.md` and CSV files for the business.

### Backtest

Every OAR material-plant with a full 24-month effective window. The `oar_*` statistics are rebuilt from **months 1-12** with the feature
build's own functions (`features/oar_window`), each method sizes from them, and **months 13-24** are replayed as a stock simulation
(`simulation.py`): SAP Min-Max (`VB`), reviewed at the end of every period, order `Max - position` when the position (on hand + on order) is at
or below the ROP, demand that cannot be served is lost, the lead time is the material's (rounded up to whole periods), the replay starts with Max
on hand. Daily or weekly. Actual issues are the staged single issue lines where there are some for that month, else the month's quantity spread
evenly.

Methods: `similarity`, `oar_statistic`, `ses`, `sba`, `auto` (`oar_model`, LightGBM off), and `lightgbm` **when a backtest-only artifact trained through month 12 exists** (section 24, `--train-until`). A production artifact is never used in the backtest: it saw months 13-24, so replaying them would be in-sample. The report says in its first lines whether LightGBM is in the run and, if not, the exact command that creates the artifact; `answered_by_method` counts the cases a method's own numbers were used for (LightGBM, like SBA, hands a material with few expected demand events to the statistic). With it, every method is compared on the same months 13-24.

Per method x demand pattern x criticality, on two bases (`sized`: whatever each method sized; `common`: only the material-plants every method sized, the fair
comparison): stockout events, cases with a stockout, fill rate, average stock (units), working capital (ZAR, average stock x price, ZAR/NAD prices above the
placeholder floor only), **cycle coverage** against the **target service level** (the share of replenishment cycles whose lead-time demand was covered, which
is what a ROP sized for a service level promises), and the gap. `backtest_cases.csv` has every material-plant and method.

What it cannot say (printed in the report): `similarity` is replayed from the stored donor result, whose donor values are today's SAP settings, so it is not
an as-of-month-12 test; the lead time and price are today's; an even spread flatters every method where no issue lines are staged; one year is a small sample for
a slow mover. The number of cases and cycles sits beside every rate.

### Distribution

The newest not-superseded OAR recommendation of each material-plant: rows by method requested / used / model; fallback reasons (first step and whole chain);
history tier x criticality x eligibility (with how many were sized); the criticality-review path (waiting, flagged beside a value, DOWNGRADE_RECOMMENDED,
insurance minimum); flag frequency among sized rows, overall and for slow movers (`MAX_ABOVE_12M_USAGE`, `MODEL_DIVERGES_FROM_STATISTIC`, `CRITICALITY_REVIEW`, and
`ROP_FLOOR_APPLIED` read from the trace); the SBA and SES share; and how many rows change against the other approach (`shadow_similarity_*`, or under `similarity`
the `shadow_oar_statistic_*` values). Needs `I7_OAR_SIZING_SHADOW=true` for the last. The trace is stored cut at 2,000 characters, so a row whose trace was cut has no
comparison and is counted as such.

### Calibration (suggestions, never changes)

Each suggestion is a stated rule on the evidence shown beside it; a candidate needs at least `--min-evidence` (30) measured cycles, else the report says "not enough
evidence".

| Setting | Rule |
| --- | --- |
| `exact_tail_below_events` | Re-run `oar_statistic` with 0.5, 1, 1.5, 2, 3 on the slow movers the threshold can affect: the smallest average stock among the candidates whose cycle coverage is within `--tolerance` of the best |
| `ersda_shared_date_threshold` | Materials per MARA creation date: Tukey far-out fence (Q3 + 3 x IQR) rounded up to 10, with the 15 busiest dates, what each candidate (25-500) would ignore, and the biggest drop among the busiest dates as a second opinion |
| `history_gate.minimum_history_months` | Fit on only the last 3, 6, 9, 12 months: the fewest whose cycle coverage is within `--tolerance` of the full fit |
| `history_gate.minimum_non_zero_periods` | Coverage of the materials with at least m demand months (m = 1..8): the fewest at which coverage is within `--tolerance` of the best |
| `order_cycle_months` | Re-run with 1-6: the first after which one more month adds less than `--knee-gain` to the fill rate |

### Checked here and only on non-prod

Checked here with synthetic data (no database server): the simulation by hand (two cases period by period), one whole material from the stated inputs
to the replayed stock (ROP 1, Max 31, stock 7,565 unit-days over 365 days), every aggregate and every calibration rule, both database reads against an in-memory
database, and the command end to end including that it writes nothing. **Only on non-prod:** the SQL Server read of real volumes and its run time (the backtest is one
simulation per material, method and candidate: use `--max-cases` first, and `weekly`); whether enough material-plants have 24 months for the minimum-evidence rule to
let a suggestion through; the real extract's ERSDA dates; and every number in the reports.

## 24. Phase 4 as built: LightGBM for `oar_model`

**What it is.** A second feature version, `lead-time-demand-1`, added to `forecasting/lightgbm_model.py` **without changing anything already there** (the file's
original part is byte-identical, and tests pin the `demand-only-1` features and trainer). Stock-item forecasting is unaffected. The features are `demand-only-1`'s eleven
(called as they are) plus `lead_time_months`, `horizon_months` (`H = ceil(Lm)`), a criticality code and `log10(price)`. A missing criticality or price is NaN, never imputed.
Plant and material group are not used.

**Models.** One quantile model per distinct signed service level, trained on the demand over the next `H` months (the quantile IS the service level, from the matrix), plus one
Tweedie model on next-month demand (the rate F that Max is built from). With the matrix unsigned, training refuses (`NOT_EVALUABLE_SERVICE_LEVEL_UNSET`).

**Scoring.** `ROP = max(ceil(quantile model output), 1)`: the model's lead-time demand covered at the service level, with a floor of 1 because there is demand. `variability_cover = ROP raw - F x Lm`
is trace only. Max is the shared rule with F. Top 5 contributions go in the trace from `pred_contrib=True` (no `shap`). The few-events rule applies as for SBA, and
the divergence guard against the statistic is unchanged. Safety stock is 0.

**Training and the gate (`python -m app.initiatives.i7.oar_lightgbm`).** Time-based, never shuffled: three expanding folds on the calendar axis; a fold trains on rows whose targets end before
its cutoff and validates on the origins after it. Each held-out row is scored at its own material's service level and compared, on the SAME rows, with SES (SMOOTH / ERRATIC) or SBA
(INTERMITTENT / LUMPY) turned into a quantile by the production rule. **A demand pattern may use LightGBM only if** it has at least `lightgbm_min_validation_rows` held-out rows,
LightGBM's pinball loss is lower than the baseline's, and its coverage is within `lightgbm_coverage_tolerance` of the target. Metrics (pinball, coverage, MAE and bias of F, for both) are saved with the artifact.

**Artifacts.** Table `i7_oar_lightgbm_model` (migrations `a4d7f1c82e35` and `b5e8a2d93f46`): version, feature version and list, training window and size, quantile levels, model count, seed, parameters and folds,

**Backtest-only artifacts (`--train-until YYYY-MM`).** `train --train-until 2025-06` cuts every series, and the validation, at that month and saves the artifact with `backtest_only = true` and `train_until` set (columns added by `b5e8a2d93f46`; existing rows become production artifacts). **The sizer never loads one**: `load_approved` leaves it out whatever its gate, the switch or a pinned version say. Its only use is the Phase 7 backtest: the report command looks for the newest backtest-only artifact trained through exactly month 12 of the backtest window (the window start plus 11 months) and, if it finds one, adds `lightgbm` to the methods, with the gate bypassed so it is measured, and prints the artifact's own saved gate verdict beside the results. Months 13-24 are out of sample for it as for every other method. With none, the report says so and prints the command. Run it as `python -m app.initiatives.i7.oar_lightgbm train --train-until <month 12>` (the report names the month), then `python -m app.initiatives.i7.oar_report backtest ...` again.
metrics, `segments_passed`, `gate_passed` and the models as text. A training is always a new row. **Approved = `gate_passed` AND `I7_OAR_LIGHTGBM_ENABLED=true`**, and only for the patterns in
`segments_passed`. `I7_OAR_LIGHTGBM_MODEL_VERSION` pins a version; blank takes the latest artifact whose gate passed.

**Identity.** A run loads the approved artifact once and pins its version into the run's policy, so a row's formula version (a hash of `oar_sizing`) names the exact artifact: a retrain is a
new identity and is never silently reused. The version is stamped on every row it sizes (`sizing_model_version`) and in the trace.

**Commands (non-production first).**

```
python -m app.initiatives.i7.oar_lightgbm train --dry-run   # validate, print the per-pattern gate, save nothing
python -m app.initiatives.i7.oar_lightgbm train             # validate, train on every row, save a new artifact
python -m app.initiatives.i7.oar_lightgbm list
# then, only if a pattern passed and the business agrees: I7_OAR_LIGHTGBM_ENABLED=true  (optionally I7_OAR_LIGHTGBM_MODEL_VERSION=<version>)
```

**What this environment can and cannot show.** Checked here, with synthetic data: the features by hand, the rows and their targets, determinism, the text round trip, the objective's coverage in-sample,
the additivity of `pred_contrib`, the gate arithmetic by hand, the sizer's use of an approved artifact against the model's own prediction, every fallback reason, the table and its migration, the loader's
approval rules, the generation wiring and the command. **Only on non-prod:** whether any real demand pattern passes the gate (on synthetic seasonal data the pooled quantile models under-covered in some
patterns and passed in one by a hair, which is exactly what the gate is for), how long training takes on the real corpus, and whether the real number of lead-time cycles is large enough for the gate's minimum rows.

**Local note.** On the development Mac, which has no Homebrew, LightGBM was made to import by placing an arm64 `libomp.dylib` in the virtualenv's `lightgbm/lib` and adding an `@loader_path` rpath to `lib_lightgbm.dylib` (re-signed ad hoc). That is a convenience for one developer's virtualenv: it is undone by reinstalling `lightgbm` and **must not be relied on anywhere else**. On a Mac with Homebrew, `brew install libomp` is the normal fix.
added to `lib_lightgbm.dylib` (re-signed ad hoc); this is undone by reinstalling `lightgbm`. A machine with Homebrew needs only `brew install libomp`. `requirements.txt` cannot install it: it is a system library, not a Python package.


### Deployment note

- **The server image needs the OS OpenMP runtime.** `lightgbm` is a pip package but its native library links to OpenMP, which `requirements.txt` cannot install: `libgomp1` on Debian/Ubuntu Linux (the App Service image, CI and any container), `libomp` on macOS (`brew install libomp`). Without it `import lightgbm` fails with `libgomp.so.1: cannot open shared object file` (Linux) or `libomp.dylib` not loaded (macOS). A missing library is recorded as `LIGHTGBM_NOT_AVAILABLE` by the sizer (loading never raises into a run), but `train` and the backtest's LightGBM need it.
- **What the repositories show.** The backend deploys to Azure App Service by zip deploy, built by Oryx (`startup.sh`, `azure-pipelines.yml`, `.github/workflows/deploy.yml`). There is **no Dockerfile or image definition**, and no step in either repository installs `libgomp1` (the only `apt-get` in the workflows installs the SQL Server ODBC driver on the GitHub runner). So the repositories neither install nor verify it on the App Service host. Check it once per environment from the SSH console: `python -c "import lightgbm; print(lightgbm.__version__)"` (and, to see the library: `ldconfig -p | grep libgomp`).
- **The local virtualenv patch is not part of the deployment** and is not to be relied on or copied.
- **Each environment trains and gates its own artifact.** An artifact is trained on that environment's own OAR usage, signed service levels and policy, and its gate is measured on that environment's held-out months. Do not copy an artifact row from non-production to production: train there (`train --dry-run`, then `train`), read the gate, and only then decide on `I7_OAR_LIGHTGBM_ENABLED`. Backtest-only artifacts are an evaluation tool for the environment that holds the history; they are never deployed.
