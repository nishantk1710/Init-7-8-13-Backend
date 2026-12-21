"""Train, check and list the LightGBM artifacts that size OAR materials. Run on a database with the OAR feature rows (non-production first).

    python -m app.initiatives.i7.oar_lightgbm train --dry-run     # validate and print the per-pattern gate; save nothing
    python -m app.initiatives.i7.oar_lightgbm train               # validate, train on every row, SAVE a new artifact
    python -m app.initiatives.i7.oar_lightgbm list                # the saved artifacts and which are approved-able

Training needs the signed service-level matrix (the quantiles ARE the service levels; with none it refuses). It never switches LightGBM on: the
artifact is used only while ``I7_OAR_LIGHTGBM_ENABLED=true`` AND its saved gate passed, for the demand patterns whose gate passed.

Exits 0 on success, non-zero on failure or when nothing could be trained.
"""

from __future__ import annotations

import argparse
import sys

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.logging import configure_logging, get_logger

logger = get_logger(__name__)

METRIC_COLUMNS = (
    "rows", "baseline", "target_service_level", "lightgbm_pinball", "baseline_pinball", "lightgbm_coverage", "baseline_coverage",
    "lightgbm_f_mae", "baseline_f_mae", "gate_passed",
)


def _print_gate(evaluation) -> None:
    print("\nHeld-out rolling-origin results by demand pattern (LightGBM vs the SES / SBA baseline on the same rows):")
    print("pattern".ljust(14) + "".join(c.ljust(22) for c in METRIC_COLUMNS))
    for name, metrics in evaluation.segments.items():
        cells = [("-" if metrics.get(c) is None else (f"{metrics[c]:.4f}" if isinstance(metrics.get(c), float) else str(metrics.get(c)))) for c in METRIC_COLUMNS]
        print(name.ljust(14) + "".join(c.ljust(22) for c in cells))
        print("  gate:", metrics.get("gate_detail"))
    print("\nFolds:")
    for fold in evaluation.folds:
        print(" ", fold)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i7.oar_lightgbm", description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("train", "list"))
    parser.add_argument("--dry-run", action="store_true", help="train: validate and print, save nothing.")
    parser.add_argument("--rounds", type=int, default=None, help="train: boosting rounds per model (default 200).")
    parser.add_argument("--seed", type=int, default=None, help="train: random seed (default fixed).")
    args = parser.parse_args(argv)
    configure_logging(get_settings())

    from app.initiatives.i7.forecasting import lightgbm_model as lgbm
    from app.initiatives.i7.oar_lightgbm import repository, training
    from app.initiatives.i7.policy.dev_fixtures import default_policy

    policy = default_policy()
    try:
        with get_sessionmaker()() as session:
            if args.command == "list":
                rows = repository.list_artifacts(session)
                for row in rows:
                    print(row)
                if not rows:
                    print("no artifacts saved")
                return 0

            corpus, skipped = repository.load_corpus(session, policy)
            print(f"{len(corpus)} material-plants to train on (left out: {skipped or 'none'}); policy {policy.policy_id}")
            trained = training.train_artifact(
                corpus, policy, seed=args.seed or lgbm.OAR_SEED, rounds=args.rounds or lgbm.OAR_ROUNDS, progress=lambda m: print(" ", m)
            )
            if trained.models is None:
                print(f"NOT TRAINED: {trained.status.value}: {trained.detail}")
                return 2
            _print_gate(trained.evaluation)
            verdict = trained.evaluation.segments_passed
            print(f"\nGate: {'PASSED for ' + ', '.join(verdict) if verdict else 'no pattern passed: this artifact could never be used'}")
            if args.dry_run:
                print("dry run: nothing saved")
                return 0
            row = repository.save_artifact(session, trained, policy)
            session.commit()
            print(f"saved {row.version} (gate_passed={row.gate_passed}, models={row.model_count}). "
                  f"It is used only while I7_OAR_LIGHTGBM_ENABLED=true and only for: {row.segments_passed or 'nothing'}.")
            return 0
    except Exception:
        logger.exception("oar lightgbm command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
