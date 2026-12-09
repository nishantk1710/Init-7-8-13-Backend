# I07 Quarterly Report scheduling — what's code and what's Azure infrastructure

This document separates what ships in this repository from what someone with
Azure Portal/CLI access to VZI's subscription must still provision. **Nothing
in this document has been deployed by this change.** No Azure Logic App,
Function Timer, or WebJob exists today as a result of this PR — only the
application-side support for one to call is in place.

## Why this exists

The I07 Quarterly Deep-Dive Report was originally triggered by a Windows Task
Scheduler job ("I07 Quarterly Report", running `generate_quarterly.py --auto`)
against a Windows host. That job cannot exist on this app's current deployment
target, **Azure App Service for Linux**
(`app-vzi-aicom-nonprod-san`) — there is no Windows Task Scheduler on Linux,
and no equivalent was ever built for this platform. As a result, after the
migration, nothing triggers quarterly report generation at all; the report
can still be produced correctly on demand (see below), but never
automatically.

## What's implemented in code (this PR)

- `POST /api/v1/i7/reports/quarterly/generate` accepts an **optional**
  `quarter` field. Called with an empty body (`{}`), the backend resolves the
  latest *closed* report quarter itself (quarters follow the pipeline due dates, see below)
  (`app.initiatives.i7.reporting.period.latest_closed_quarter`) and generates
  that — so whatever calls this endpoint never has to compute a quarter.
- `python -m app.reporting.generate_quarterly` (no arguments) does the same
  resolution. The documented explicit form,
  `python -m app.reporting.generate_quarterly --quarter "Q3 2026"`, is
  unchanged.
- Both paths are **idempotent per quarter** (upsert by `quarter`, pre-existing
  behavior, not changed by this PR) — calling either twice, or retrying after
  a timeout, overwrites the same row rather than creating a duplicate. This
  makes both paths **safe to retry** from any scheduler without a dedup
  mechanism on the caller's side.
- A manual "Generate latest closed quarter" button now exists in the I07
  Quarterly Reports UI, for a human to use while no automatic trigger is
  configured (or as a one-off regeneration at any other time).

None of this starts an in-process scheduler. There is still no celery, no
apscheduler, and no `while True: sleep(...)` loop anywhere in this
application — by design, per Azure App Service's own operating model: a
container can restart or scale to multiple instances at any time, and an
in-process timer would either run zero or N times depending on which
instance(s) happen to be running at the trigger moment.

## Audit (27 Oct 2026): is there an automatic trigger?

**No trigger is enabled anywhere, and none can be confirmed from the repository.** What the code has:

| Candidate | Generates the quarterly report? |
| --- | --- |
| `app/initiatives/i7/pipeline_scheduler.py` (nightly watcher) | **No**, until the step below is switched on. It ran the pipeline and, if `I7_KPI_SNAPSHOT_ENABLED`, captured monthly KPI snapshots — never `generate_quarterly_report`. |
| `app/ingest/scheduler.py` (delta/full refresh) | No — SAP ingest only. |
| `POST /reports/quarterly/generate`, `python -m app.reporting.generate_quarterly` | Only when something *calls* them. |
| Azure Logic App / WebJob | **Unverified.** It is an Azure resource, not code; nothing in the repo can show whether it was ever provisioned. Check the portal (resource group of `app-vzi-aicom-nonprod-san`), or run its trigger with *Run now* and look for a new row in `GET /reports/quarterly`. |

So unless someone provisioned the Logic App, the report is never generated automatically. Both of the nightly flags it
shares with the snapshots (`I7_PIPELINE_WATCH_ENABLED`, `I7_KPI_SNAPSHOT_ENABLED`) default to **off**.

## In-app alternative — implemented, OFF by default, not deployed

If no Azure trigger is wanted, the nightly watcher can do it (`app/initiatives/i7/reporting/auto_generate.py`, wired in
`pipeline_scheduler.tick`). It adds no second timer. It is one of the two options; enabling both would only cost a no-op,
because a final report is never regenerated.

| Setting | Default | Meaning |
| --- | --- | --- |
| `I7_QUARTERLY_REPORT_AUTO_ENABLED` | `false` | Turn the step on. Acts only when `I7_PIPELINE_WATCH_ENABLED` is also on. Turn on `I7_KPI_SNAPSHOT_ENABLED` with it, or the report has no month-end snapshots and says so. |
| `I7_QUARTERLY_REPORT_AUTO_WINDOW_DAYS` | `7` | It only generates a quarter that closed within this many days (1–31), so switching it on mid-quarter does not produce a report for an old quarter. |

Order of the nightly steps in an open slot: snapshots → **quarterly report** → quarterly pipeline run → SAP adoption
check. On a due date (the first day after a quarter) the closed quarter's report is therefore generated **before** the
quarterly run rebuilds the recommendations, in the same tick. While the report is still being produced (another instance
holds its lock) the run waits for a later tick; a FAILED report does not hold the run back (it is retried in the next
slot).

The report quarters are not hard-coded: `reporting/period.py` builds them from `I7_PIPELINE_QUARTERLY_MONTHS` and
`I7_PIPELINE_QUARTERLY_DAY` — the same settings as the runs — so each quarter runs from one due date to the day before
the next. Q1 is the quarter that contains 1 January, named by that year. Exactly four months are required; the watcher
refuses any other value.

Behaviour of the report step, in order:

1. **Quarter** = `latest_closed_quarter(now)`. A running quarter is never generated.
2. **Due** only if it closed ≤ window days ago *and* there is no COMPLETED report **generated after the quarter closed**.
   A report generated by hand while the quarter was still running is partial and is replaced; a final one is left alone.
3. Waits (does nothing) while a pipeline run is in progress.
4. Takes a SQL Server application lock (`i7_quarterly_report_auto`); a second instance reports BUSY. The decision is
   re-read once the lock is held.
5. Calls the same `generate_quarterly_report` + `save_report` as the API and CLI (upsert by quarter → idempotent).
6. A failure is logged (`i7.reporting.auto.generate.failed`) and **writes nothing** — it never overwrites an existing report
   with a FAILED row. It is retried in the next slot (`H, H+2, H+4`), at most once per slot, and again the next night.

**Enabling it** is a deliberate App Settings change plus a restart; this repository does not do it for any environment.
First run on a real quarter boundary: 1 March 2027, in the first open slot after midnight UTC (00:00 with the default
20:00 + two retries), generates Q1 2027 (1 Dec 2026 – 28 Feb 2027) before the quarterly run starts.

## Testing it without waiting a quarter

Nothing below touches the shared database or the system clock; run from the backend root with the database blanked so a
leftover `.env` cannot be used (Git Bash — in PowerShell `$env:DATABASE_URL=''` *removes* the variable instead):

```bash
DATABASE_URL= LLM_PROVIDER=stub .venv/Scripts/python.exe -m pytest \
  tests/i7/reporting/test_period_latest_closed.py tests/i7/reporting/test_auto_generate.py \
  tests/i7/reporting/test_nightly_quarterly_step.py tests/i7/reporting/test_reports_api_offline.py \
  tests/i7/reporting/test_preview_quarterly.py tests/i7/reporting/test_completed_quarter.py -q
```

* **Preview a completed quarter, saving nothing** (real data, only the date moved; read-only session):
  `python -m app.reporting.preview_quarterly --as-of 2027-01-01 --json q4.json --xlsx q4.xlsx`
  Also prints what the nightly step would decide on that day.
* **Three populated months** are exercised only in the isolated in-memory database of `test_completed_quarter.py`.
* **The old `needs_db` tests** (`test_reports_api.py`, `test_generate_quarterly_cli.py`) delete the saved report for the
  real latest closed quarter when they finish — do not run them against the shared database.

## The monthly report — removed (Dec 2026)

A monthly report (one calendar month, saved under a label such as `"Oct 2026"`) existed briefly and has been removed:
the Reports page, the API (`{"period": "month"}`), the CLIs (`--period month`) and the nightly step
(`I7_MONTHLY_REPORT_AUTO_ENABLED`) are gone. A row an earlier build saved under a month label stays in
`i7_quarterly_report` but is no longer listed. Per-month figures *inside* a quarterly report (activity by month, the
month-end KPI snapshots) are unchanged.

## What is NOT implemented, and must be provisioned by someone with Azure access

An external, Azure-native trigger that calls the endpoint above on a
quarterly cadence. Two concrete options, either of which satisfies the
requirement — pick one:

### Option A — Azure Logic App (recommended: no code to maintain, managed retries)

1. Portal → Create a resource → **Logic App** (Consumption plan is sufficient
   for four calls a year) in the same resource group as
   `app-vzi-aicom-nonprod-san`.
2. Add a **Recurrence** trigger: Frequency = Month, Interval = 3, start date
   anchored so it fires on each pipeline due date (1 March/June/September/December
   by default -- the day after each report quarter closes — generation reads "closed" quarters,
   so firing a day or two late is harmless, but firing *before* the quarter
   closes would generate the wrong one; do not point this at the last day of
   the closing quarter).
3. Add an **HTTP** action:
   - Method: `POST`
   - URI: `https://app-vzi-aicom-nonprod-san-hkhabvd6dkegfbh4.southafricanorth-01.azurewebsites.net/api/v1/i7/reports/quarterly/generate`
   - Body: `{}`
   - Headers: `Content-Type: application/json`
4. Set the HTTP action's **retry policy** (Settings → Retry Policy) — a fixed
   or exponential policy with a few retries is safe to configure, because the
   endpoint is idempotent (see above). Set the action's timeout above the
   generation time (~40-50s today against current data volumes; leave
   headroom, e.g. 5 minutes) — the default HTTP action timeout can otherwise
   cut off a slow run and trigger an unnecessary retry mid-generation (still
   harmless given idempotency, just wasteful).
5. Save, then **Run Trigger → Run now** once to confirm it reaches the app
   and generates a report (check the I07 Quarterly Reports UI or
   `GET /reports/quarterly` for the new row), before relying on the schedule.

### Option B — Azure CLI, scripted (same outcome, for someone who prefers `az` over the Portal)

```bash
az logic workflow create \
  --resource-group <resource-group-name> \
  --location southafricanorth \
  --name i07-quarterly-report-trigger \
  --definition '{
    "$schema": "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#",
    "triggers": {
      "Recurrence": {
        "type": "Recurrence",
        "recurrence": { "frequency": "Month", "interval": 3 }
      }
    },
    "actions": {
      "GenerateQuarterlyReport": {
        "type": "Http",
        "inputs": {
          "method": "POST",
          "uri": "https://app-vzi-aicom-nonprod-san-hkhabvd6dkegfbh4.southafricanorth-01.azurewebsites.net/api/v1/i7/reports/quarterly/generate",
          "headers": { "Content-Type": "application/json" },
          "body": {}
        }
      }
    }
  }'
```

Adjust `--resource-group` and the Recurrence's start time/timezone to land on
the 1st of Jan/Apr/Jul/Oct. This is illustrative — verify against the current
`az logic workflow` syntax for the CLI version in use, and test with
`az logic workflow trigger run` before trusting the schedule.

### Option C — Azure WebJob (if Logic Apps are not the team's preferred tool)

A scheduled (triggered) WebJob with a `settings.job` cron expression
(`0 0 0 1 1,4,7,10 *`) running a script that calls the same endpoint with
`curl` can substitute for Option A. This repo does not currently contain a
WebJob package for this purpose; one would need to be authored and deployed
alongside (or independently of) the main App Service deployment.

## Authentication — what's actually true today, not invented for this one endpoint

**Nothing in this application enforces authentication anywhere, on any
route**, including this one. `app/core/security.py` is an explicit,
documented placeholder: Azure Entra ID is the intended mechanism for
application users, but it is not implemented, and no interim mechanism
(API key, shared secret, mTLS) has been decided either. This is true of every
I07/I08/I13 route today — the quarterly-report generate endpoint is exactly
as exposed as, say, the recommendations list endpoint.

**This PR does not add bespoke auth to just this endpoint.** Doing so would
be inconsistent with the rest of the application and would pre-empt a
decision (`app/core/security.py`'s own stated plan) that belongs to the whole
app, not to one report. Until that decision is made:

- The Logic App/WebJob calling this endpoint needs no credential today — it
  will succeed exactly as an unauthenticated `curl` would.
- If this is unacceptable before auth lands app-wide, the narrowest
  Azure-native option *without inventing an in-app mechanism* is restricting
  network access: an Azure Front Door/Application Gateway rule, an App
  Service access restriction allowing only the Logic App's outbound IP range,
  or VNet integration between the Logic App and the App Service's private
  endpoint. These are infrastructure-level controls, configured outside this
  repository, and are not implemented by this PR either.
- When application-wide auth is implemented, this endpoint should require
  whatever the rest of the app requires — most likely a Logic App "Managed
  Identity" + Azure AD token acquisition, which Logic Apps support natively
  without a stored secret. Do not hard-code an API key or token into the
  Logic App definition or into this repository's source when that day comes;
  use Managed Identity, or an App Setting / Key Vault reference, matching
  this repo's existing secret-handling conventions (see `deploy.yml`'s own
  notes on `DATABASE_URL` via Key Vault reference).

## Retry / idempotency guarantee relied on above

`repository.save_report` upserts by `quarter` alone — generating the same
quarter twice (whether a deliberate manual re-run, or a Logic App retry after
a transient failure) overwrites that quarter's one row rather than creating a
duplicate. This was true before this PR and is unchanged by it; the
scheduling guidance above depends on it rather than re-implementing
deduplication at the trigger layer.

## Verifying the deployed trigger, once provisioned

```bash
# Confirm the endpoint resolves and generates without specifying a quarter:
curl -X POST https://app-vzi-aicom-nonprod-san-hkhabvd6dkegfbh4.southafricanorth-01.azurewebsites.net/api/v1/i7/reports/quarterly/generate \
  -H "Content-Type: application/json" -d '{}'

# Confirm the result is listed:
curl https://app-vzi-aicom-nonprod-san-hkhabvd6dkegfbh4.southafricanorth-01.azurewebsites.net/api/v1/i7/reports/quarterly

# Confirm explicit-quarter calls still work unchanged:
curl -X POST https://app-vzi-aicom-nonprod-san-hkhabvd6dkegfbh4.southafricanorth-01.azurewebsites.net/api/v1/i7/reports/quarterly/generate \
  -H "Content-Type: application/json" -d '{"quarter": "Q3 2026"}'
```
