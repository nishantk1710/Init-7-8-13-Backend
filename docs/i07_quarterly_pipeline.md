# I07 — quarterly recommendations

I07 recommendations are regenerated **once a quarter** and stay **frozen** in between. A full pipeline
run (staging → … → recommendations → stockout risk) on a due date produces the results every I07 page
and export shows until the next due date. For example, the run of **1 December** stays in place until **1 March**.

Before this change, the nightly watcher reran the pipeline on any night the SAP source data had changed,
which in practice meant new recommendations almost every day. That data-change trigger has been
**removed**: SAP data arriving between due dates never starts a run, and there is no setting to bring it back.

## How it works

`app/initiatives/i7/pipeline_scheduler.py`, cadence `quarterly` (the default):

- **Due dates**: day `I7_PIPELINE_QUARTERLY_DAY` (default `1`) of each month in
  `I7_PIPELINE_QUARTERLY_MONTHS` (default `3,6,9,12`). That gives 1 Mar, 1 Jun, 1 Sep and 1 Dec.
- **When a run starts**: in the existing nightly slot (`I7_PIPELINE_NIGHTLY_HOUR_UTC`, default 20:00 UTC,
  which is 22:00 SAST) on the due date. It runs **whether or not SAP data changed**, through
  `watch.run_now`, not the data-change check.
- **Frozen in between**: once a run that started on or after the due date has succeeded, nothing reruns
  the pipeline automatically until the next due date. New SAP data arriving mid-quarter does not trigger a run.
- **Retries**: a failed or interrupted run is retried in the next slots (`I7_PIPELINE_RETRIES`, default
  2, so 3 attempts in total), counted per due date in `i7_pipeline_run`. When the retries are used up,
  the watcher logs an error and waits for a manual run or the next quarter.
- **Catch-up**: if a due date is missed because the app was down, the run still starts on a later night
  within `I7_PIPELINE_QUARTERLY_CATCHUP_DAYS` (default 7). After that window, the quarter is left to a
  manual run. This means switching the watcher on mid-quarter never replaces recommendations that are
  already frozen.
- **A run before the due date does not count.** A manual run on 28 November does not stop the
  1 December run.

Only the pipeline is quarterly. The watcher still ticks every night because the KPI snapshots, the
SAP-adoption check and the monthly and quarterly reports are daily jobs.

## Report quarters follow the run dates

The quarterly report's quarter is the pipeline cycle, not the calendar quarter (`app/initiatives/i7/reporting/period.py`).
Each quarter runs from one quarterly run date to the day before the next, so a quarter's report covers exactly
one quarterly run. The cycle starts in December:

| Quarter | Dates | Run |
| --- | --- | --- |
| Q1 2027 | 1 Dec 2026 – 28 Feb 2027 | 1 Dec 2026 |
| Q2 2027 | 1 Mar 2027 – 31 May 2027 | 1 Mar 2027 |
| Q3 2027 | 1 Jun 2027 – 31 Aug 2027 | 1 Jun 2027 |
| Q4 2027 | 1 Sep 2027 – 30 Nov 2027 | 1 Sep 2027 |

A quarter is named by the year it ends in. The automatic report for a quarter is generated after it closes, which
is the night of the next run date. Monthly reports stay on calendar months. `tests/i7/reporting/test_period_cycle.py`
fails if `I7_PIPELINE_QUARTERLY_MONTHS` / `_DAY` and the report quarters drift apart.

## Which recommendation a quarter's report shows

For each material-plant, the report reads its **latest eligible recommendation within the quarter**: the newest
row generated between the quarter's first and last day.

* A manual run that regenerated a material-plant updates the quarter's report with the new values: its tables,
  counts and working capital. Only material-plants that were *Ready for review* or *Rejected*, among others not in
  the approval chain, are regenerated.
* A protected material-plant keeps its row, so the report keeps its values. Protected means pending approval,
  adjusted, returned, held, approved, waiting for SAP, or in active SAP adoption tracking. This is the
  generation's own rule (`recommendations/service.py`), and it is unchanged.
* The replaced row is not deleted or changed; it stays in `i7_recommendation` as history. *Records generated* is
  still a count of rows, including replaced ones. Every other count is one per material-plant.
* A row generated after the quarter does not take a material-plant out of it. The report page asks the
  recommendations list for `latest_in_period=true`, and the Recommendations page's own rule (newest overall) is
  unchanged.

**A closed quarter is frozen.** Once a quarter has ended and a report generated *after* its end is saved, `POST
/reports/quarterly/generate` returns that saved report unchanged and never recomputes it. The same rule already
stops the nightly step from regenerating it. A report generated while the quarter was still running is partial,
and is replaced by the first one after the close.

## Settings

| Setting | Default | |
| --- | --- | --- |
| `I7_PIPELINE_WATCH_ENABLED` | `false` | Must be `true` on the App Service, or nothing runs automatically. |
| `I7_PIPELINE_QUARTERLY_MONTHS` | `3,6,9,12` | Comma-separated months, 1-12. |
| `I7_PIPELINE_QUARTERLY_DAY` | `1` | 1-28. |
| `I7_PIPELINE_QUARTERLY_CATCHUP_DAYS` | `7` | 1-31. |

An invalid value is logged and leaves the timer off. It never takes the app down.

## Running one by hand

A manual run (`python -m scripts.run_full_pipeline`) still works at any time and replaces the frozen
results. It does not move the next due date.

## "Generate new recommendations" (mid-quarter run from the page)

An Inventory Controller (`Spares.InventoryController`) can start the same pipeline from the
Recommendations page. Code: `app/initiatives/i7/manual_run.py`, routes in `app/api/i7/pipeline_runs.py`.

* `GET /api/v1/i7/pipeline-runs/manual-preview` feeds the confirmation dialog. It shows:
  * the last successful run
  * the next quarterly date
  * how many material-plants would be regenerated, and how many are protected
  * whether a run may start now
* `POST /api/v1/i7/pipeline-runs` with `{"reason": "..."}` returns **202** with the run id at once. The run
  continues in a background thread, and the page polls `GET /pipeline-runs/{id}` (or `/latest`). The `manual`
  section of that response covers every attempt.
* It is recorded with `trigger_reason = manual`, the requester (`requested_by`, from the signed-in user) and the
  reason (`request_reason`).

**Protected material-plants.** Every run already leaves alone a material-plant whose newest
recommendation is pending approval, adjusted, returned, held, approved, or waiting for SAP. A manual run also
leaves alone one that was handed to SAP and is still tracked for adoption: its window is open, or its result is
not final yet. Those keep their row, id, values, approval history and adoption tracking. The quarterly run keeps
its existing rule.

**Retries.** A failed attempt is retried automatically, with 4 attempts in all and 10 minutes between them. Each
attempt is its own run row: `attempt` 1-4, and every retry points at the first one through `retry_of_run_id`.
No retry is started in the following cases:
* a quarterly run has rebuilt the recommendations since the request
* another run holds the lock (that request did not start)

A failed attempt writes no recommendation, because the recommendations stage commits once at its end.

**Guardrails.**
* At most one request a day (UTC). A request that never started does not count.
* Allowed during the nightly window (22:00-04:00 SAST, 20:00-02:00 UTC); the time alone never blocks or warns. Only
  when a run is already going in that window does the dialog say "The nightly rebuild is running (22:00 to 04:00
  SAST). You can rebuild after 04:00 SAST, once it has finished." (`nightly_warning`).
* None while a run holds the pipeline lock, or while a request is queued or waiting to retry.

**The quarterly schedule is unaffected:**
* The due dates do not move.
* A manual run *before* a due date does not satisfy it.
* Failed manual runs do not use up the quarterly retries, which count `trigger_reason = quarterly` only.
* A manual run that *succeeds* inside a due date's catch-up window does count as that quarter's run.

| Setting | Default | |
| --- | --- | --- |
| `I7_MANUAL_RUN_MAX_ATTEMPTS` | `4` | Attempts in all (first + retries). |
| `I7_MANUAL_RUN_RETRY_DELAY_SECONDS` | `600` | Between attempts. |
| `I7_MANUAL_RUN_BLACKOUT_START_HOUR_UTC` / `_END_HOUR_UTC` | `20` / `2` | The nightly window the dialog warns about (not a block). |
| `I7_MANUAL_RUN_QUARTERLY_WARNING_DAYS` | `7` | The dialog warns when the quarterly run is this close. |

Migration `c5b2e7a91f30` adds the five nullable columns to `i7_pipeline_run`.
