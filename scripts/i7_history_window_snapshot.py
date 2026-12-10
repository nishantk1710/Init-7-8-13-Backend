"""Before / after figures for the history-window change. Read-only: nothing here writes a table.

    python -m scripts.i7_history_window_snapshot snapshot --label before     # run on the build you are leaving
    python -m scripts.i7_history_window_snapshot snapshot --label after      # run after features, OAR and recommendations
    python -m scripts.i7_history_window_snapshot compare before after

``snapshot`` reads the newest succeeded feature run, the newest OAR run and the newest recommendation of every OAR
material-plant, and writes the counts below to ``/tmp/i7_history_window_<label>.json``:

* ``history_status`` by scope, and for OAR rows by plant and by criticality;
* the donor pool (SUFFICIENT, active, SAP ROP and Max above 0) by criticality;
* the OAR run's targets by estimate status, and the neighbour counts of the ones it sized;
* the newest OAR recommendations by history, conversion verdict and status, and how many have values.

``compare`` prints the two side by side. The comparison is pure (dicts in, rows out) and covered by
``tests/i7/test_history_window_snapshot.py``; only ``snapshot`` touches the database, so only it needs the App Service.

Run the "after" snapshot only once the features, the OAR similarity run and the recommendations have all been rebuilt
under the new setting: a recommendation row from before the change would be compared against new donors.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

PATH = "/tmp/i7_history_window_{label}.json"


def diff_counts(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[tuple[str, Any, Any, Any]]:
    """Every figure that differs: ``(name, before, after, change)``. Nested dicts are flattened with ``/``."""

    def flat(value: Any, prefix: str = "") -> dict[str, Any]:
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for key, inner in value.items():
                out.update(flat(inner, f"{prefix}{key}/"))
            return out
        return {prefix.rstrip("/"): value}

    left, right = flat(before), flat(after)
    rows: list[tuple[str, Any, Any, Any]] = []
    for name in sorted(set(left) | set(right)):
        was, now = left.get(name), right.get(name)
        if was == now:
            continue
        numeric = isinstance(was, (int, float)) or was is None
        change = (now or 0) - (was or 0) if numeric and isinstance(now, (int, float, type(None))) else None
        rows.append((name, was, now, change))
    return rows


def _group(rows, *columns) -> dict[str, int]:
    out: Counter[str] = Counter()
    for row in rows:
        out["/".join(str(row[c]) for c in columns)] += row["n"]
    return dict(sorted(out.items()))


def snapshot() -> dict[str, Any]:
    from sqlalchemy import text

    from app.core.db import get_sessionmaker

    with get_sessionmaker()() as s:
        def rows(sql: str, **params):
            return [r._mapping for r in s.execute(text(sql), params)]

        run = s.execute(text(
            "SELECT TOP 1 id, history_window_months, window_status, window_end FROM i7_feature_run "
            "WHERE status='succeeded' ORDER BY id DESC")).first()
        run_id = run.id
        oar_run = s.execute(text("SELECT MAX(oar_run_id) FROM i7_recommendation WHERE is_oar = 1")).scalar()

        status = rows(
            "SELECT oar_scope, history_status, COUNT(*) AS n FROM i7_material_feature WHERE feature_run_id=:r "
            "GROUP BY oar_scope, history_status", r=run_id)
        oar_plant = rows(
            "SELECT sap_plant_code, history_status, COUNT(*) AS n FROM i7_material_feature "
            "WHERE feature_run_id=:r AND oar_scope='IN_SCOPE' GROUP BY sap_plant_code, history_status", r=run_id)
        oar_tier = rows(
            "SELECT COALESCE(criticality,'NULL') AS criticality, history_status, COUNT(*) AS n FROM i7_material_feature "
            "WHERE feature_run_id=:r AND oar_scope='IN_SCOPE' GROUP BY COALESCE(criticality,'NULL'), history_status", r=run_id)
        donors = rows(
            "SELECT COALESCE(f.criticality,'NULL') AS criticality, COUNT(*) AS n FROM i7_material_feature f "
            "WHERE f.feature_run_id=:r AND f.history_status='SUFFICIENT' AND f.current_reorder_point > 0 "
            "AND f.current_maximum_stock > 0 AND EXISTS (SELECT 1 FROM i7_staged_material m "
            "WHERE m.sap_material_number = f.sap_material_number AND m.deletion_flag = 0) "
            "GROUP BY COALESCE(f.criticality,'NULL')", r=run_id)
        targets = rows(
            "SELECT estimate_status, COUNT(*) AS n FROM i7_oar_target WHERE oar_run_id=:o GROUP BY estimate_status", o=oar_run)
        neighbours = rows(
            "SELECT neighbour_count, COUNT(*) AS n FROM i7_oar_target WHERE oar_run_id=:o AND estimate_status='SUCCESS' "
            "GROUP BY neighbour_count", o=oar_run)
        recs = rows(
            "SELECT history_status, conversion_eligibility, status, "
            "CASE WHEN recommended_rop IS NOT NULL OR recommended_max_stock IS NOT NULL THEN 1 ELSE 0 END AS has_values, "
            "COUNT(*) AS n FROM i7_recommendation WHERE is_oar = 1 AND id IN "
            "(SELECT MAX(id) FROM i7_recommendation GROUP BY sap_material_number, sap_plant_code) "
            "GROUP BY history_status, conversion_eligibility, status, "
            "CASE WHEN recommended_rop IS NOT NULL OR recommended_max_stock IS NOT NULL THEN 1 ELSE 0 END")

    return {
        "run": {"feature_run": run_id, "history_window_months": run.history_window_months, "window_status": run.window_status,
                "window_end": str(run.window_end), "oar_run": oar_run},
        "history_status_by_scope": _group(status, "oar_scope", "history_status"),
        "oar_history_status_by_plant": _group(oar_plant, "sap_plant_code", "history_status"),
        "oar_history_status_by_criticality": _group(oar_tier, "criticality", "history_status"),
        "donors_by_criticality": _group(donors, "criticality"),
        "oar_targets_by_estimate_status": _group(targets, "estimate_status"),
        "sized_targets_by_neighbour_count": _group(neighbours, "neighbour_count"),
        "oar_recommendations": _group(recs, "history_status", "conversion_eligibility", "status", "has_values"),
        "oar_recommendations_with_values": sum(r["n"] for r in recs if r["has_values"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot")
    snap.add_argument("--label", required=True)
    comp = sub.add_parser("compare")
    comp.add_argument("before")
    comp.add_argument("after")
    args = parser.parse_args()

    if args.command == "snapshot":
        data = snapshot()
        path = Path(PATH.format(label=args.label))
        path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        print(f"wrote {path}")
        print(json.dumps(data["run"], indent=2))
        return

    before = json.loads(Path(PATH.format(label=args.before)).read_text(encoding="utf-8"))
    after = json.loads(Path(PATH.format(label=args.after)).read_text(encoding="utf-8"))
    print(f"{'figure':<70} {'before':>10} {'after':>10} {'change':>10}")
    for name, was, now, change in diff_counts(before, after):
        print(f"{name:<70} {str(was):>10} {str(now):>10} {'' if change is None else change:>10}")


if __name__ == "__main__":
    main()
