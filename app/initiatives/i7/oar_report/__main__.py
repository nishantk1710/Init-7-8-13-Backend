"""Backtest, distribution and calibration reports for the OAR sizing methods. Read-only; run it on a NON-PRODUCTION database.

    python -m app.initiatives.i7.oar_report backtest     --out ./oar_report
    python -m app.initiatives.i7.oar_report distribution --out ./oar_report
    python -m app.initiatives.i7.oar_report calibrate    --out ./oar_report
    python -m app.initiatives.i7.oar_report all          --out ./oar_report --granularity weekly

Each writes CSV files (for the business) and ``oar_sizing_report.md``. It reads the database named by ``DATABASE_URL`` and the
policy ``default_policy()`` gives (the signed service-level matrix; or, on a non-production database only, the dev mock
``I7_DEV_MOCK_SERVICE_LEVEL=true`` -- illustrative levels, said so in the report). Nothing is written to the database.

Exits 0 on success, non-zero on failure.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.logging import configure_logging, get_logger

logger = get_logger(__name__)

TITLE = "# OAR sizing methods: backtest, distribution and calibration"


def _banner(policy) -> str:
    lines = [f"Policy `{policy.policy_id}` v{policy.policy_version}; sizing method in force `{policy.oar_sizing.method}`; generated {datetime.now():%Y-%m-%d %H:%M}."]
    if not policy.service_level.is_configured:
        lines.append(
            "**The service-level matrix is not signed: every own-usage method is NOT_EVALUABLE under it, so the backtest has nothing to size. "
            "Sign the matrix, or on non-production set `I7_DEV_MOCK_SERVICE_LEVEL=true` (illustrative levels, not a decision).**"
        )
    elif "dev-mock" in policy.policy_id:
        lines.append("**Service levels here are the developer mock (illustrative), not the signed matrix. Do not read the coverage-versus-target column as a business result.**")
    return "\n\n".join(lines)


def _lightgbm_for_backtest(session, cases, backtest):
    """``(artifact or None, the sentence the report prints about LightGBM)``.

    LightGBM joins the backtest only through a BACKTEST-ONLY artifact trained through month 12 of the backtest window, so months 13-24 are out of sample for it.
    """
    from app.initiatives.i7.oar_lightgbm import repository as lightgbm_repository

    firsts = {case.first_month for case in cases}
    if len(firsts) != 1:
        return None, "LightGBM is NOT in this run: the material-plants do not share one window start, so there is no single month 12 to train it through."
    month = backtest.fit_end_month(next(iter(firsts)))
    found = lightgbm_repository.load_backtest_artifact(session, month)
    if found is None:
        return None, (
            f"LightGBM is NOT in this run: no backtest-only artifact trained through {month:%Y-%m} (month 12 of this window). Create one with "
            f"`python -m app.initiatives.i7.oar_lightgbm train --train-until {month:%Y-%m}` and run this report again."
        )
    verdict = f"its own saved gate passed for: {found.saved_segments_passed}" if found.saved_gate_passed else "its own saved gate passed for no demand pattern"
    return found.artifact, (
        f"LightGBM IS in this run, from the backtest-only artifact `{found.artifact.version}` (trained through {found.train_until:%Y-%m}, so months 13-24 are out of sample "
        f"for it like every other method). The gate is bypassed here so it can be measured; {verdict}."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i7.oar_report", description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("backtest", "distribution", "calibrate", "all"))
    parser.add_argument("--out", type=Path, required=True, help="Folder for the CSV files and oar_sizing_report.md (created if absent).")
    parser.add_argument("--granularity", choices=("weekly", "daily"), default="weekly", help="Stock simulation step. Default weekly.")
    parser.add_argument("--max-cases", type=int, default=None, help="Trial run: use about this many material-plants (every k-th, repeatable).")
    parser.add_argument("--tolerance", type=float, default=0.02, help="Calibration: coverage tolerance (absolute). Default 0.02.")
    parser.add_argument("--knee-gain", type=float, default=0.005, help="Calibration: order-cycle fill-rate gain below which more cover is not worth it. Default 0.005.")
    parser.add_argument("--min-evidence", type=int, default=30, help="Calibration: fewest measured cycles (or sized materials) a candidate needs before a value is suggested. Default 30.")
    args = parser.parse_args(argv)
    configure_logging(get_settings())

    from app.initiatives.i7.oar_report import backtest, calibration, distribution, render
    from app.initiatives.i7.policy.dev_fixtures import default_policy

    args.out.mkdir(parents=True, exist_ok=True)
    policy = default_policy()
    sections = [TITLE, "", _banner(policy), ""]
    want = lambda name: args.command in (name, "all")

    try:
        with get_sessionmaker()() as session:
            cases = skipped = None
            if want("backtest") or want("calibrate"):
                cases, skipped = backtest.load_cases(session, max_cases=args.max_cases)
                logger.info("%d material-plants with 24 months of usage (skipped: %s)", len(cases), skipped)

            if want("backtest"):
                artifact, note = _lightgbm_for_backtest(session, cases, backtest)
                run = backtest.run_backtest(cases, policy, args.granularity, lightgbm=artifact)
                run.lightgbm_note = note
                for k, v in skipped.items():
                    run.skipped[k] = run.skipped.get(k, 0) + v
                summary = backtest.summarise(run.outcomes, run.labels)
                render.write_csv(args.out / "backtest_summary.csv", summary, render.SUMMARY_COLUMNS)
                render.write_csv(args.out / "backtest_cases.csv", render.case_rows(run.outcomes))
                sections += [render.backtest_markdown(run, summary), ""]

            if want("distribution"):
                rows = distribution.load_rows(session)
                report = distribution.distribution_report(rows)
                for name, table in report.items():
                    render.write_csv(args.out / f"distribution_{name}.csv", table)
                newest = max((r.generated_at for r in rows if r.generated_at), default=None)
                sections += [render.distribution_markdown(report, len(rows), newest, policy.policy_id), ""]

            if want("calibrate"):
                counts = calibration.ersda_counts(session)
                evidence, suggestions, notes = {}, [], {}
                tail_rows, tail, affected = calibration.calibrate_tail(cases, policy, args.granularity, args.tolerance, min_evidence=args.min_evidence)
                evidence["tail"], notes["tail"] = tail_rows, f"{affected:,} slow-moving material-plants with fewer than {max(calibration.TAIL_CANDIDATES):g} expected demand events in the lead time."
                top, per_candidate, ersda = calibration.ersda_evidence(counts, policy.oar_sizing.ersda_shared_date_threshold)
                evidence["ersda_top"], evidence["ersda_candidates"] = top, per_candidate
                months_rows, months = calibration.calibrate_history_months(cases, policy, args.granularity, args.tolerance, min_evidence=args.min_evidence)
                evidence["months"] = months_rows
                dm_rows, dm = calibration.calibrate_demand_months(cases, policy, args.granularity, args.tolerance, min_evidence=args.min_evidence)
                evidence["demand_months"] = dm_rows
                cycle_rows, cycle = calibration.calibrate_order_cycle(cases, policy, args.granularity, args.knee_gain, min_evidence=args.min_evidence)
                evidence["cycle"] = cycle_rows
                suggestions = [tail, ersda, months, dm, cycle]
                for name, table in evidence.items():
                    render.write_csv(args.out / f"calibration_{name}.csv", table)
                render.write_csv(
                    args.out / "calibration_suggestions.csv",
                    [{"setting": s.setting, "current": s.current, "suggested": s.suggested, "rule": s.rule, "note": s.note} for s in suggestions],
                )
                sections += [render.calibration_markdown(suggestions, evidence, notes), ""]
    except Exception:
        logger.exception("oar report failed")
        return 1

    (args.out / "oar_sizing_report.md").write_text("\n".join(sections), encoding="utf-8")
    logger.info("written to %s", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
