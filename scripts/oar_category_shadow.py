"""Shadow report for the OAR category gate: what would change if it were switched on. READ-ONLY.

    python -m scripts.oar_category_shadow                       # the whole population, report on the terminal
    python -m scripts.oar_category_shadow --csv blocked.csv     # also write the sampled rejected pairs for review
    python -m scripts.oar_category_shadow --limit 100 --sample-targets 500
    python -m scripts.oar_category_shadow --hard-axes bearing.element,valve.type   # apply these APPROVED axes
    python -m scripts.oar_category_shadow --hard-axes proposed                     # PREVIEW of unapproved axes

By default no axis is applied (none is approved): the report shows the category check alone.

It loads the targets and donors exactly as an OAR run does, attaches the PERSISTED classifications, runs the engine
twice in memory (gate off, gate on) and prints the comparison. It writes NOTHING to the database and does not touch
the stored recommendations. It needs the database; run it where the other OAR scripts run (the App Service SSH
console), after the pipeline has built ``material_classification``.

Without the text model (BGE) the text dimension is off, exactly as a run without the model: the report then
describes the effect on a structured-and-business-only score, and says so. Read it as the size of the gate's effect,
not as a prediction of the production recommendation.

THE REPORT DOES NOT SAY WHETHER THE GATE IS RIGHT. Give the sampled rejected pairs to a reviewer (the
``relevant`` column of the CSV) -- they must judge the correct matches the gate removed as well as the wrong ones.
"""

from __future__ import annotations

import argparse
import csv
import sys

from app.initiatives.i7.oar import category_shadow, repository
from app.initiatives.i7.oar.retrieval import RetrievalConfig
from app.initiatives.i7.oar.service import PrecomputedEmbeddingProvider, prepare_embeddings
from app.initiatives.i7.oar.text_similarity import BgeEmbeddingProvider
from app.shared.material_classification import CLASSIFIER_VERSION
from app.shared.material_classification.gate import GateConfig


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shadow report for the OAR category gate (read-only).")
    parser.add_argument(
        "--hard-axes", default="",
        help="comma-separated axis ids to apply as hard; each must be APPROVED in the taxonomy (default: none, so the "
             "gate is category-only; naming a proposed axis is an error). 'proposed' is a shadow-only PREVIEW of every "
             "proposed hard axis, labelled as unapproved; it can never be used for a real run.",
    )
    parser.add_argument(
        "--rules", default="",
        help="comma-separated cross-axis compatibility rule ids (compatibility.RULES); each must be APPROVED. 'proposed' "
             "is a shadow-only PREVIEW of every proposed rule.",
    )
    parser.add_argument("--sample-targets", type=int, default=300, help="targets whose rejected pairs are listed")
    parser.add_argument("--limit", type=int, default=40, help="rejected pairs printed")
    parser.add_argument("--csv", help="write the sampled rejected pairs to this file for review")
    parser.add_argument(
        "--classify-in-memory", action="store_true",
        help="classify every description NOW with the current classifier instead of reading material_classification "
             "(use when the stored rows are from an older classifier version). Nothing is written.",
    )
    parser.add_argument(
        "--compare-run", type=int,
        help="also compare against this STORED OAR run (read-only): neighbours, ROP and max stock per target",
    )
    parser.add_argument("--changed-csv", help="with --compare-run: write every target whose result differs from it")
    args = parser.parse_args(argv)

    from app.core.config import get_settings
    from app.core.db import get_sessionmaker
    from app.initiatives.i7.policy.dev_fixtures import default_policy

    settings = get_settings()
    policy = default_policy()
    # Two separate constructions. A normal gate takes APPROVED axes only (the taxonomy's ``Axis.status``); naming a
    # proposed one is refused. A PREVIEW applies the proposals to size them: flagged, shadow-only, and refused by the
    # real OAR run.
    axes_preview = args.hard_axes.strip().lower() == "proposed"
    rules_preview = args.rules.strip().lower() == "proposed"
    try:
        if axes_preview or rules_preview:
            gate = GateConfig.preview(
                axes=None if axes_preview else [a.strip() for a in args.hard_axes.split(",") if a.strip()],
                rules=None if rules_preview else [r.strip() for r in args.rules.split(",") if r.strip()],
            )
        else:
            gate = GateConfig.from_settings(True, args.hard_axes, args.rules)
    except ValueError as exc:
        print(f"{exc}\n(use --hard-axes proposed / --rules proposed to PREVIEW unapproved ones in the shadow report)",
              file=sys.stderr)
        return 2
    config = RetrievalConfig.from_settings(settings)

    with get_sessionmaker()() as session:
        targets, donors = repository.load_targets(session), repository.load_candidate_population(session)
        if args.classify_in_memory:
            targets, donors = _classify(targets), _classify(donors)
        else:
            targets = repository.attach_classifications(session, targets)
            donors = repository.attach_classifications(session, donors)
        price_range = repository.price_range(donors)
        inventory_values = repository.load_inventory_values(session)
        stored = _load_run(session, args.compare_run) if args.compare_run else None

    print(f"classifier version: {CLASSIFIER_VERSION}; {len(targets)} targets, {len(donors)} donors", file=sys.stderr)
    if not any(t.classification for t in targets):
        print("NO CLASSIFICATIONS FOUND for the current classifier version. Run the pipeline's classification stage "
              "(or `python -m scripts.run_full_pipeline`) first; with none, the gate rejects nothing.", file=sys.stderr)

    provider = BgeEmbeddingProvider(batch_size=settings.i7_oar_embedding_batch_size)
    embeddings, _ = prepare_embeddings(
        provider, [t.description for t in targets] + [d.description for d in donors], store=None,
        batch_size=settings.i7_oar_embedding_batch_size,
    )
    if embeddings is None:
        print("WARNING: the text model is not available -- scores use group, unit and price only.", file=sys.stderr)
    scoring = PrecomputedEmbeddingProvider(embeddings, provider.model_name, provider.model_version)

    report = category_shadow.build_report(
        targets, donors, policy=policy, provider=scoring, embeddings=embeddings, price_range=price_range,
        inventory_values=inventory_values, config=config, gate=gate, sample_targets=args.sample_targets,
    )
    print(category_shadow.render(report, limit=args.limit))

    if args.csv:
        rows = category_shadow.blocked_pairs_csv_rows(report)
        with open(args.csv, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]) if rows else ["empty"])
            writer.writeheader()
            writer.writerows(rows)
        print(f"\n{len(rows)} rejected pairs written to {args.csv}", file=sys.stderr)
    if stored is not None:
        names = {d.sap_material_number: d.description for d in list(donors) + list(targets)}
        print(_compare(report, stored, args.compare_run, names, args.changed_csv))
    return 0


def _classify(attributes):
    """Each material with a classification made NOW by the current classifier (cached per description + MTART)."""
    from app.shared.material_classification import classify_material

    cache: dict = {}
    out = []
    for a in attributes:
        key = (a.description, a.material_type)
        if key not in cache:
            cache[key] = classify_material(a.description, material_type=a.material_type).ref()
        out.append(a._replace(classification=cache[key]))
    return out


def _load_run(session, run_id: int) -> dict:
    """``{(material, plant): (status, rop, max_stock, frozenset(neighbours))}`` of a stored OAR run. Read-only."""
    from sqlalchemy import text

    neighbours: dict = {}
    for m, p, nm, np_ in session.execute(
        text("select sap_material_number, sap_plant_code, neighbour_material, neighbour_plant "
             "from i7_oar_neighbour where oar_run_id = :r"), {"r": run_id}
    ):
        neighbours.setdefault((m, p), set()).add((nm, np_))
    out = {}
    for m, p, status, rop, mx in session.execute(
        text("select sap_material_number, sap_plant_code, estimate_status, rop, max_stock "
             "from i7_oar_target where oar_run_id = :r"), {"r": run_id}
    ):
        out[(m, p)] = (status, rop, mx, frozenset(neighbours.get((m, p), ())))
    return out


def _compare(report, stored: dict, run_id: int, names: dict, changed_csv: str | None) -> str:
    """The shadow's two in-memory runs against the stored run: how faithfully the gate-off run reproduces it, and how
    the gated run differs from it."""
    def key(r):
        return (r.sap_material_number, r.sap_plant_code)

    def nset(r):
        return frozenset((n.material, n.plant) for n in r.neighbours)

    same_baseline = sum(
        1 for r in report.baseline
        if key(r) in stored and stored[key(r)][3] == nset(r) and stored[key(r)][1:3] == (r.estimate.rop, r.estimate.max_stock)
    )
    common = [r for r in report.proposed if key(r) in stored]
    changed, lost_all, rop_changed, max_changed, estimate_lost, estimate_gained = [], 0, 0, 0, 0, 0
    new_donors: set = set()
    for r in common:
        s_status, s_rop, s_max, s_nb = stored[key(r)]
        p_nb = nset(r)
        if s_nb and not p_nb:
            lost_all += 1
        if s_rop != r.estimate.rop:
            rop_changed += 1
        if s_max != r.estimate.max_stock:
            max_changed += 1
        if s_rop is not None and r.estimate.rop is None:
            estimate_lost += 1
        if s_rop is None and r.estimate.rop is not None:
            estimate_gained += 1
        new_donors |= {m for m, _ in p_nb - s_nb}
        if p_nb != s_nb or (s_rop, s_max) != (r.estimate.rop, r.estimate.max_stock):
            changed.append((r, s_rop, s_max, s_nb, p_nb))
    lines = [
        "",
        f"== Against STORED run {run_id} (read-only; run {run_id} is not modified)",
        f"  targets in both               : {len(common)} of {len(report.proposed)} (stored run: {len(stored)})",
        f"  gate-OFF in-memory run reproduces run {run_id} exactly (neighbours + ROP + max): {same_baseline}",
        f"  gated run: targets with a different neighbour set or ROP/max: {len(changed)}",
        f"  gated run: targets that had neighbours in run {run_id} and have NONE now: {lost_all}",
        f"  gated run: ROP changed {rop_changed} | max stock changed {max_changed} | "
        f"estimate lost {estimate_lost} | estimate gained {estimate_gained}",
        f"  gated run: donor materials used that run {run_id} did not use for that target: {len(new_donors)}",
    ]
    if changed_csv:
        import csv

        with open(changed_csv, "w", newline="", encoding="utf-8") as handle:
            w = csv.writer(handle)
            w.writerow(["target", "plant", "description", f"run{run_id}_rop", f"run{run_id}_max", "gated_rop", "gated_max",
                        "removed_neighbours", "added_neighbours"])
            for r, s_rop, s_max, s_nb, p_nb in changed:
                fmt = lambda ms: " | ".join(f"{m} {(names.get(m) or '')[:40]}" for m, _ in sorted(ms))
                w.writerow([r.sap_material_number, r.sap_plant_code, names.get(r.sap_material_number), s_rop, s_max,
                            r.estimate.rop, r.estimate.max_stock, fmt(s_nb - p_nb), fmt(p_nb - s_nb)])
        lines.append(f"  {len(changed)} changed targets written to {changed_csv}")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
