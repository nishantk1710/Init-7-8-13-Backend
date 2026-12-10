# I07 demand window: 24 calendar months, ending at the latest verified complete month

## What changed

Before, every I07 demand statistic was computed over the extract's own first-to-last month (155 months on the July
2026 extract), and its last month counted whether or not SAP had delivered it in full. On that extract June, July
and August hold 339, 13 and 1 movements against about 2,400 in May: each has rows, none is complete, and all three
were being read as months in which nothing was consumed.

Now the window is `window_months` (24) calendar months ending at the latest month whose SAP consumption is
**verified complete**. It applies to classification (ADI / CV-squared), forecasting and the stock figures for every
material-plant outside OAR scope. For an OAR material-plant it applies to the **demand pattern only** (ADI /
CV-squared, class, routing); everything else OAR reads is unchanged (see below).

## When a month is complete

`app/initiatives/i7/features/consumption_window.py` is the one place that decides. A month is **not** complete
because it has rows. Each month is judged against the median movement volume of the (up to 6) complete months
before it:

| Verdict | When | Effect |
| --- | --- | --- |
| `COMPLETE` | volume is at least 25% of the reference, or the operator validated it | counts; a material-plant with no movement in it consumed **zero** |
| `MISSING_DATA` | no rows, or under 25% of the reference | never zero, never the end of the window |

A flagged month's volume is not added to the reference, so one bad month cannot lower the bar for the next. The
window ends on the latest complete month; later staged months are recorded as `window_trailing_months` and are not
read. The first 3 months of a delivery have nothing before them and are accepted on holding movements.

All of it is `ConsumptionWindowPolicy` in the policy document: `window_months`, `completeness_reference_months`,
`completeness_min_reference_months`, `completeness_min_ratio`.

## What happens to MISSING_DATA

* **Months after the window's end** (the current situation: June to August 2026): excluded, listed on the run. The
  window stays usable, but the figures are only as current as the last complete month.
* **A month inside the window** (an interior gap): the window is `MISSING_DATA`. Every material-plant outside OAR
  scope gets `window_history_status = 'MISSING_DATA'` and `demand_class = UNCLASSIFIED`, so it is not forecast, its
  stock figures are `NOT_EVALUABLE`, and its recommendation is `NOT_EVALUABLE` with a `MISSING_DATA` blocking reason.
  The workflow only submits `READY_FOR_REVIEW`, so it cannot enter approval. Nothing is filled with zeros.
* **How to clear it:** reload the extract and re-run the pipeline, **or** check the month against SAP and list it in
  `I7_DEMAND_VALIDATED_MONTHS` (`YYYY-MM`, comma-separated), then re-run the features.

Because completeness is judged per month across the whole extract, one missing month blocks every stock item at once.
That is deliberate: the gap is in the data, not in a material.

## Where it is read

The feature builder resolves the window once per build and records it on `i7_feature_run` (`window_status`,
`window_start`, `window_end`, `window_missing_months`, `window_trailing_months`).

* **Features** (`features/builder.py::_build_one`): the demand statistics, ADI / CV-squared, class and routing of
  non-OAR rows are computed over the window; `window_history_status` stores the history gate over it.
* **Forecasting** (`adapters/repository.py::consumption_series_for`): reads the window back from the run. A
  `MISSING_DATA` window gives no series. A run recorded before this change falls back to the extract's own window.
* **Inventory**: reads the statistics the builder stored, so safety stock, ROP and max stock follow the same window.
* **Recommendations** (`recommendations/builder.py::build_normal_recommendation`): blocks on `MISSING_DATA`.

## The history window: `history_status` over the same 24 months, for every row

`history_status` and `data_sufficiency` are judged over the window -- the latest 24 complete months, ending at the run's
latest verified complete month -- for **every** material-plant, OAR and stock item, target and donor alike. One window and
one anchor per feature run, so a target and a donor are always read on the same months.

| Situation | `history_status` | `data_sufficiency` | Effect |
| --- | --- | --- | --- |
| No consumption rows at all | `NO_HISTORY` | `INSUFFICIENT` | No-history treatment |
| Window usable, 5+ months with demand and 6+ months | `SUFFICIENT` | `FULL` | Passes the history gate; may be a donor |
| Window usable, fewer than 5 months with demand | `COLD_START` | `FULL` | Fails the gate. Old rows but no recent demand is COLD_START, **not** NO_HISTORY |
| A month inside the window is missing or incomplete | `MISSING_DATA` | `INSUFFICIENT` | `NOT_EVALUABLE`, blocking reason `INCOMPLETE_HISTORY_WINDOW`, still listed |

* **No fallback.** An unusable window is `MISSING_DATA`. It is never answered from the whole extract, and never read as
  zero consumption: a material that would be SUFFICIENT over all time does not pass on a window nobody can vouch for.
* **Clearing it.** List the month in `I7_DEMAND_VALIDATED_MONTHS` (`YYYY-MM`, comma-separated) after checking SAP and
  finding it genuinely quiet, or reload the extract; then rebuild the features. A malformed entry is refused at start-up
  of the build, not skipped. Because completeness is judged per month for the whole extract, one missing month makes
  every row `MISSING_DATA` at once -- which is why those rows are listed, with the reason, and not hidden.
* **`data_sufficiency`** keeps its definition (FULL from 24 months of history, LIMITED from 12, else INSUFFICIENT),
  now over the window. A window is 24 months long, so every material with consumption rows reads FULL; it no longer tells
  a rich history from a thin one. Nothing reads it.
* **The setting.** `I7_HISTORY_WINDOW_MONTHS` (default **24**). A value from 1 to 5 is refused (the gate needs 6
  months). `0` is the earlier all-time verdict for OAR rows: an explicit configuration that needs approval, logged as a
  warning on every build, and never applied by itself. Each feature run records the length it used in
  `i7_feature_run.history_window_months` (24, 0, or NULL for a run built before the setting existed, whose status is the
  whole-extract one for an OAR row) -- read it before comparing statuses across runs.
* **The recommendation gate and visibility** read this status: only SUFFICIENT is given a recommended ROP / Max
  (a NO_HISTORY material that is eligible through its criticality is the one exception); COLD_START is hidden;
  NO_HISTORY and MISSING_DATA are listed as `NOT_EVALUABLE` with their reason.
* **Donors** are material-plants with `history_status = 'SUFFICIENT'` (plus SAP ROP and Max above 0, the same
  criticality tier, active, and the 12-month donor minimum). They are now judged on recent demand: on the July 2026
  extract that is 925 donors, not 2,097 (CRITICAL 88, IMPACT 75, INSURANCE 2, NORMAL 760, OBSOLETE 0).
* `window_history_status` (stock items) is kept. For a stock item it equals `history_status`; for an OAR row it is NULL.

## What is still over the whole extract (OAR rows)

Only the OAR rows keep whole-extract statistics, because the OAR demand check and the donor's history length read them:
`total_periods`, `non_zero_periods`, `total_demand`, the means and deviations, `history_months`, `first_period` /
`last_period`. A test fails if any other OAR column moves with the window (`OAR_PATTERN_COLUMNS` in
`tests/i7/test_consumption_window.py`: the demand pattern, its routing and the history verdict). A stock item's
statistics are over the window, as before.

* **Window-based:** `history_status`, `data_sufficiency`, the demand pattern (`adi`, `cv_squared`, `demand_class`,
  routing), and every statistic of a stock item.
* **All-time (OAR rows):** the metrics above. A row can therefore show 12 months with demand (all-time) and still be
  COLD_START (2 months in the window).
* **Ends at the extract's last staged month, not the window anchor:** `consumption_count_12m` (the conversion trigger).
  The conversion rule is unchanged.
* The demand pattern's UNCLASSIFIED class is not `COLD_START`. The recommendations table labels it "Unclassified".
* The I07 report counts by `history_status` and by `demand_class` over every feature row, so its splits move when rows
  are rebuilt with this change.

## Rollout

1. Apply migration `e6a3c91d5b28` (`alembic upgrade head`): adds the run columns and
   `i7_material_feature.window_history_status`. All nullable; before it is applied, readers fall back to the old window.
   Then apply `b7c9e2f4a1d3` (adds the nullable `i7_feature_run.history_window_months`), which records the history window
   length a run used. Nothing existing is rewritten.
2. Re-run the pipeline: features, **OAR similarity** (its donors changed), forecasting, inventory, recommendations. Do it in
   non-prod first and compare the status counts, the donor pool per criticality tier and the recommendation coverage with
   the previous run before anything else.
3. Audit it, read-only:

```bash
python -m scripts.i7_window_audit window                 # before vs after eligibility, without a rebuild
python -m scripts.i7_window_audit runs                   # the latest two inventory runs, side by side
```

## Limits worth knowing

* Completeness is inferred from volume, not proven by SAP. It catches a collapse (June at 14% of May); it cannot
  catch a month that is short by a little, and it cannot tell a shutdown from a gap, which is what
  `I7_DEMAND_VALIDATED_MONTHS` is for. A control total from the extract job (movement count per month) would replace
  the inference.
* The 25% ratio is a first setting, not calibrated.
* One verdict per month for all plants. A plant whose data stops earlier than the others is judged on the combined volume.
* Not changed, and still on their own windows: the declining-demand rule, the stockout-risk usage, the OAR demand
  sanity check, and the quarterly report's source-activity section (which still reads any month with rows as
  available and a gap between two staged months as a confirmed zero).
* The recommendation detail's consumption chart is empty while the window is `MISSING_DATA`.
