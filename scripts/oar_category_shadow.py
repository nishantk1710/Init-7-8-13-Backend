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
    parser.add_argument("--sample-targets", type=int, default=300, help="targets whose rejected pairs are listed")
    parser.add_argument("--limit", type=int, default=40, help="rejected pairs printed")
    parser.add_argument("--csv", help="write the sampled rejected pairs to this file for review")
    args = parser.parse_args(argv)

    from app.core.config import get_settings
    from app.core.db import get_sessionmaker
    from app.initiatives.i7.policy.dev_fixtures import default_policy

    settings = get_settings()
    policy = default_policy()
    # Two separate constructions. A normal gate takes APPROVED axes only (the taxonomy's ``Axis.status``); naming a
    # proposed one is refused. A PREVIEW applies the proposals to size them: flagged, shadow-only, and refused by the
    # real OAR run.
    try:
        gate = (
            GateConfig.preview() if args.hard_axes.strip().lower() == "proposed"
            else GateConfig.from_settings(True, args.hard_axes)
        )
    except ValueError as exc:
        print(f"{exc}\n(use --hard-axes proposed to PREVIEW unapproved axes in the shadow report)", file=sys.stderr)
        return 2
    config = RetrievalConfig.from_settings(settings)

    with get_sessionmaker()() as session:
        targets = repository.attach_classifications(session, repository.load_targets(session))
        donors = repository.attach_classifications(session, repository.load_candidate_population(session))
        price_range = repository.price_range(donors)
        inventory_values = repository.load_inventory_values(session)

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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
