"""The I13 in-memory snapshot: every read-heavy I13 result, computed once.

This is the serving pattern Initiative 8 already uses
(``app.initiatives.i8.service.get_snapshot``), applied to Initiative 13 -- see
``docs/I13_Instant_Load_Plan_24_Sep_2026.md`` §4.

Why
---
Every I13 read route used to rebuild its answer from the ``raw_*`` tables on
each request, in Python: ``/summary`` took over 90 seconds, ``/validation`` 17,
``/watch`` 12, ``/ledger`` 9. The builders themselves are not slow -- measured
on 24-Sep, the whole set runs in about 37 seconds when it shares one set of
repository instances (so every raw table is read once) -- it was paying that
cost per request, and paying the shared parts several times per request, that
made the screens unusable.

So the builders run once, here, into one immutable :class:`I13Snapshot`, and
the routes filter and page that object instead. The builders are unchanged:
the snapshot calls exactly the functions the routes used to call, so a
snapshot answer and a ``?live=true`` answer are the same computation.

What is *not* in the snapshot
-----------------------------
Anything a person writes: captured consumption plans, ACT exceptions and their
confirmations, assistant sessions, justifications, quantity suggestions. Those
are small tables and are read on every request, the way I8 reads attestations
live over its cached register. Results that depend on them -- the summary's
no-plan and plan-breach counts, the legacy exception queue -- are recomputed
from the snapshot plus the live plans at request time, cached only until the
plans change (:func:`exception_queue`).

A plan captured through the assistant also changes that material's WATCH row
(acquired-vs-plan). :func:`refresh_key` recomputes just that one row and swaps
it in, so the WATCH screen reflects the capture on the next view.

Lifecycle
---------
* **Start-up** (``app.main`` lifespan): :func:`start_background_build`. The
  server accepts requests immediately; snapshot-backed routes answer 503
  ``building`` until the first build lands.
* **Nothing started it** (a test, a script): the first :func:`get_i13_snapshot`
  builds synchronously -- the same lazy behaviour as I8's ``get_snapshot``.
* **A reseed or a new day**: the fingerprint (latest ``ingestion_run`` per I13
  table, the reference date, the I13 config, the reference-plans file) changes.
  :func:`check_fingerprint` notices and rebuilds in the background; the old
  snapshot keeps serving until the new one is swapped in.
* **Manual**: ``POST /api/i13/snapshot/refresh``.

One snapshot per process. Run the API with a single worker (decision D14).
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import get_sessionmaker
from app.core.logging import get_logger
from app.initiatives.i13.config import I13Config, get_i13_config
from app.initiatives.i13.consumption_attribution import ConsumptionAttributionService
from app.initiatives.i13.exceptions import exception_queue_from
from app.initiatives.i13.ledger_compat import (
    LegacyLedgerEntry,
    PoDetails,
    PrDetails,
    ProcurementStatus,
    build_legacy_ledger,
    grni_lines,
    po_details_by_line,
    pr_details_by_line,
)
from app.initiatives.i13.models import (
    AgingBand,
    ConsumptionAttribution,
    ExceptionQueueItem,
    MovementMetrics,
    PartialLedgerEntry,
    ProcurementChainDiagnostics,
    ReclassificationCandidate,
    ReservationLedgerEntry,
    WatchMetric,
)
from app.initiatives.i13.movement_metrics import compute_all_movement_metrics
from app.initiatives.i13.movements import ISSUE_TYPES, RECEIPT_TYPES, reversal_types_for, standing_events
from app.initiatives.i13.plans import (
    ConsumptionPlan,
    load_captured_plans,
    load_reference_plans,
)
from app.initiatives.i13.procurement_chain import (
    build_procurement_chain,
    compute_chain_diagnostics,
)
from app.initiatives.i13.reclassification import build_reclassification_candidates
from app.initiatives.i13.reservation_ledger import build_reservation_ledger
from app.initiatives.i13.session_link import sync_links
from app.initiatives.i13.stock_issue_matching import po_line_issues
from app.initiatives.i13.watch import OpenPoLine, compute_watch_metrics, open_po_lines, with_po_details
from app.integrations.sap.postgres_material import fetch_material_scope_index
from app.integrations.sap.postgres_movements import PostgresMovementRepository
from app.integrations.sap.postgres_procurement import PostgresProcurementRepository
from app.integrations.sap.postgres_reservation import PostgresReservationRepository
from app.models import IngestionRun
from app.shared.material_scope import MaterialScope, classify_material_scope
from app.shared.snapshot_builds import exclusive_build

logger = get_logger(__name__)

Key = tuple[str, str]
Row = dict[str, Any]

#: The tables whose reload changes an I13 answer. ``criticality_current`` is
#: here because reclassification reads criticality from it, and a monthly
#: criticality upload writes an ingestion_run row for it.
FINGERPRINT_TABLES = (
    "raw_eban",
    "raw_ekpo",
    "raw_ekbe",
    "raw_mseg",
    "raw_mkpf",
    "raw_mard",
    "raw_resb",
    "raw_marc",
    "criticality_current",
)


class SnapshotBuilding(Exception):
    """No snapshot is available yet because the first build is still running."""

    def __init__(self, started_at: datetime | None) -> None:
        super().__init__("The I13 snapshot is still being built")
        self.started_at = started_at


class SnapshotFailed(Exception):
    """No snapshot is available because the last build failed."""


@dataclass(frozen=True)
class MonthlyConsumption:
    """One material-plant-month of net goods movements.

    ``issued_quantity``/``issue_count`` use the same reversal-aware netting as
    WATCH's consumption (``movements.net_quantity``/``net_event_count`` over
    ``ISSUE_TYPES``); ``received_quantity`` the same over ``RECEIPT_TYPES``.
    """

    month: str  # "YYYY-MM"
    issued_quantity: Decimal
    issue_count: int
    received_quantity: Decimal


@dataclass(frozen=True)
class GrniEntry:
    """One PO line received at least the GR-not-issued threshold ago with
    stock not yet issued -- the per-line form of WATCH's
    ``gr_not_issued_flag`` (``watch._gr_not_issued``), FRS FR-6. Issued is
    the line's own reservation's issues, or the stock issued out of its
    deliveries oldest first (``stock_issue_matching``)."""

    ledger: LegacyLedgerEntry
    outstanding_quantity: Decimal
    days_since_gr: int
    material_scope: MaterialScope


@dataclass(frozen=True)
class I13Snapshot:
    """Everything the I13 read routes serve, as of one build.

    Immutable: a refresh builds a new one and swaps it in, so a request that
    already holds a snapshot keeps reading a consistent one.
    """

    version: int
    reference_date: date
    built_at: datetime
    build_seconds: float
    fingerprint: str

    material_scope_index: Mapping[Key, str | None]
    movement_metrics: tuple[MovementMetrics, ...]
    watch: Mapping[Key, WatchMetric]
    procurement_chain: tuple[PartialLedgerEntry, ...]
    chain_diagnostics: ProcurementChainDiagnostics
    reservation_ledger: tuple[ReservationLedgerEntry, ...]
    legacy_ledger: tuple[LegacyLedgerEntry, ...]
    consumption_attribution: tuple[ConsumptionAttribution, ...]
    reclassification: tuple[ReclassificationCandidate, ...]
    monthly_consumption: Mapping[Key, tuple[MonthlyConsumption, ...]]
    stock_by_key: Mapping[Key, Decimal]
    reference_plans: tuple[ConsumptionPlan, ...]

    # The summary's aging-band counts. Computed at build time because they
    # depend only on SAP data; the plan-dependent counts are not stored here.
    oar_position_count: int
    band_counts: Mapping[str, int]

    #: RESB.SGTXT per reservation item, where non-empty -- where the requester
    #: types the assistant's session ID (see session_link). Includes the UAT
    #: overlay when that is on.
    sgtxt_by_reservation: Mapping[Key, str] = field(default_factory=dict)

    #: Issue and issue-reversal movement rows (201/261/202/262) per
    #: material-plant, so a band can be computed as of any day -- FR-6's
    #: reconciliation against ZMM065 needs the band on the report's run date.
    issue_events: Mapping[Key, tuple[Row, ...]] = field(default_factory=dict)
    #: Earliest posting date in the movement history: what the platform can see
    #: back to, which explains a band that disagrees with an older report.
    movement_history_start: date | None = None
    #: (PO, item) -> posting dates of its goods receipts (EKBE category E, 101),
    #: for confirming the 30-Day GR Report receipt by receipt.
    receipt_dates_by_po_line: Mapping[Key, frozenset[date]] = field(default_factory=dict)
    #: (PR, item) -> EBAN-BADAT and EBAN-ERNAM, for the procurement lines'
    #: PR created on / PR created by (8 Dec 2026).
    pr_details_by_line: Mapping[Key, PrDetails] = field(default_factory=dict)
    #: (RSNUM, RSPOS) -> RESB-CRDAT, for the Reservation step of a
    #: procurement line's tracker (8 Dec 2026).
    reservation_created_by_line: Mapping[Key, date | None] = field(default_factory=dict)
    #: (PO, item) -> EKKO-AEDAT and EKKO-ERNAM, for the PO step (8 Dec 2026).
    po_details_by_line: Mapping[Key, PoDetails] = field(default_factory=dict)

    notes: tuple[str, ...] = field(default=())

    # --- derived indexes, built on first use and then reused ---------------

    def scope_of(self, material: str, plant: str) -> MaterialScope:
        return classify_material_scope(self.material_scope_index.get((material, plant)))

    def watch_row(self, material: str, plant: str) -> WatchMetric | None:
        """One WATCH row -- the same call ``SqlSnapshot.watch_row`` answers, so a
        caller holding either store reads it the same way. (``watch`` itself is
        a mapping here and a paged query there.)"""
        return self.watch.get((material, plant))

    @cached_property
    def watch_sorted(self) -> tuple[WatchMetric, ...]:
        return tuple(self.watch[key] for key in sorted(self.watch))

    @cached_property
    def legacy_ledger_by_id(self) -> dict[str, LegacyLedgerEntry]:
        return {entry.ledger_id: entry for entry in self.legacy_ledger}

    @cached_property
    def _ordered_by_po_line(self) -> dict[tuple[str, str], Decimal]:
        return {
            (e.po_number, e.po_item): e.ordered_quantity
            for e in self.procurement_chain
            if e.po_number and e.po_item and e.ordered_quantity is not None
        }

    def ordered_quantities_for(self, lines: Iterable[tuple[str, str]]) -> dict[tuple[str, str], Decimal]:
        """(PO, item) -> EKPO-MENGE -- ``SqlSnapshot.ordered_quantities_for``'s
        answer, from the chain this snapshot already holds."""
        ordered = self._ordered_by_po_line
        return {line: ordered[line] for line in set(lines) if line in ordered}

    def pr_details_for(self, lines: Iterable[tuple[str, str]]) -> dict[tuple[str, str], PrDetails]:
        """(PR, item) -> EBAN-BADAT and EBAN-ERNAM --
        ``SqlSnapshot.pr_details_for``'s answer, from the PR rows read at build."""
        details = self.pr_details_by_line
        return {line: details[line] for line in set(lines) if line in details}

    def po_details_for(self, lines: Iterable[tuple[str, str]]) -> dict[tuple[str, str], PoDetails]:
        """(PO, item) -> EKKO-AEDAT and EKKO-ERNAM -- ``SqlSnapshot.po_details_for``'s
        answer, from the PO rows read at build."""
        details = self.po_details_by_line
        return {line: details[line] for line in set(lines) if line in details}

    def open_po_lines(self, material: str, plant: str) -> list[OpenPoLine]:
        """The PO lines behind this material+plant's open-PO quantity, with the
        PO's creation date and creator -- ``SqlSnapshot.open_po_lines``'s answer.
        Which lines SAP has closed is read off the ledger built from the same
        rule (``po_lines``): a line it calls CLOSED or NOT_AN_ORDER."""
        entries = [e for e in self.procurement_chain if e.material == material and e.plant == plant]
        not_open = {
            (e.po_number, e.po_item)
            for e in self.legacy_ledger
            if e.material == material and e.plant == plant and e.po_number
            and e.procurement_status in (ProcurementStatus.CLOSED, ProcurementStatus.NOT_AN_ORDER)
        }
        return with_po_details(open_po_lines(entries, not_open), self.po_details_for)

    def reservation_dates_for(self, lines: Iterable[tuple[str, str]]) -> dict[tuple[str, str], date | None]:
        """(RSNUM, RSPOS) -> RESB-CRDAT -- ``SqlSnapshot.reservation_dates_for``'s
        answer, from the reservation rows read at build."""
        created = self.reservation_created_by_line
        return {line: created[line] for line in set(lines) if line in created}

    @cached_property
    def legacy_ledger_oar(self) -> tuple[LegacyLedgerEntry, ...]:
        return tuple(e for e in self.legacy_ledger if self.scope_of(e.material, e.plant) is MaterialScope.OAR)

    @cached_property
    def reservation_ledger_oar(self) -> tuple[ReservationLedgerEntry, ...]:
        return tuple(e for e in self.reservation_ledger if e.material_scope is MaterialScope.OAR)

    @cached_property
    def grni_entries(self) -> tuple[GrniEntry, ...]:
        """Every PO line that meets the GRNI rule, oldest GR first. Same
        predicate as ``watch._gr_not_issued`` (``ledger_compat.grni_lines``)."""
        threshold = get_i13_config().watch.gr_not_issued_threshold_days
        found = [
            GrniEntry(
                ledger=entry, outstanding_quantity=outstanding, days_since_gr=age,
                material_scope=self.scope_of(entry.material, entry.plant),
            )
            for entry, outstanding, age in grni_lines(
                self.legacy_ledger, as_of=self.reference_date, threshold_days=threshold
            )
        ]
        found.sort(key=lambda g: (-g.days_since_gr, g.ledger.material, g.ledger.plant, g.ledger.ledger_id))
        return tuple(found)

    @cached_property
    def history_months(self) -> tuple[str, ...]:
        """Every month the movement history covers, in order."""
        months = {m.month for series in self.monthly_consumption.values() for m in series}
        return tuple(sorted(months))


# --- build -------------------------------------------------------------------


def _monthly_consumption(movements: list[Row]) -> dict[Key, tuple[MonthlyConsumption, ...]]:
    """Issues and receipts per material, plant and month of posting.

    A reversal is taken off the movement it cancels (``standing_events``), not
    off the month it was posted in, so no month goes negative and the last
    month with an issue is the Consumption tab's last issue date (7-Nov-2026:
    8000004187 showed -1 in five months, and an issue in October 2025 that
    November's 262 cancelled). A month keeps its row while anything moved in
    it, a fully reversed issue included, as before.
    """
    issued: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: Decimal("0"))
    issue_events: dict[tuple[str, str, str], int] = defaultdict(int)
    received: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: Decimal("0"))

    def bucket_of(row: Row) -> tuple[str, str, str]:
        moved_on = row["BudatMkpf"]
        return (row["Matnr"], row["Werks"], f"{moved_on.year:04d}-{moved_on.month:02d}")

    by_key: dict[Key, list[Row]] = defaultdict(list)
    for row in movements:
        if row.get("BudatMkpf") is not None and row.get("Matnr") is not None:
            by_key[(row["Matnr"], row["Werks"])].append(row)
    for rows in by_key.values():
        for row, standing in standing_events(rows, ISSUE_TYPES):
            bucket = bucket_of(row)
            issued[bucket] += standing
            issue_events[bucket] += 1 if standing > 0 else 0
        for row, standing in standing_events(rows, RECEIPT_TYPES):
            received[bucket_of(row)] += standing

    series: dict[Key, list[MonthlyConsumption]] = defaultdict(list)
    for bucket in sorted(set(issued) | set(issue_events) | set(received)):
        material, plant, month = bucket
        series[(material, plant)].append(
            MonthlyConsumption(
                month=month,
                issued_quantity=issued.get(bucket, Decimal("0")),
                issue_count=issue_events.get(bucket, 0),
                received_quantity=received.get(bucket, Decimal("0")),
            )
        )
    return {key: tuple(values) for key, values in series.items()}


def _issue_events(movements: list[Row]) -> tuple[dict[Key, tuple[Row, ...]], date | None]:
    """Issue and issue-reversal rows per material-plant, and the history start."""
    wanted = set(ISSUE_TYPES) | reversal_types_for(ISSUE_TYPES)
    grouped: dict[Key, list[Row]] = defaultdict(list)
    start: date | None = None
    for row in movements:
        moved_on = row.get("BudatMkpf")
        if moved_on is not None and (start is None or moved_on < start):
            start = moved_on
        if row.get("Bwart") in wanted:
            grouped[(row["Matnr"], row["Werks"])].append(row)
    return {key: tuple(rows) for key, rows in grouped.items()}, start


def _receipt_dates(gr_rows: list[Row]) -> dict[Key, frozenset[date]]:
    """(PO, item) -> the posting dates of its 101 goods receipts."""
    dates: dict[Key, set[date]] = defaultdict(set)
    for row in gr_rows:
        if row.get("Bwart") in RECEIPT_TYPES and row.get("BudatMkpf") is not None:
            dates[(row["Ebeln"], row["Ebelp"])].add(row["BudatMkpf"])
    return {key: frozenset(values) for key, values in dates.items()}


def reference_date_for(settings: Settings | None = None) -> date:
    """The date every snapshot metric is measured as of.

    ``I13_SNAPSHOT_REFERENCE_DATE`` pins it (ISO date); empty means today,
    which is what every live route has always used. Because today is part of
    the fingerprint, a snapshot built yesterday is rebuilt on the first check
    after midnight rather than silently ageing by a day.
    """
    settings = settings or get_settings()
    pinned = (settings.i13_snapshot_reference_date or "").strip()
    return date.fromisoformat(pinned) if pinned else date.today()


def compute_fingerprint(db: Session, *, settings: Settings | None = None, config: I13Config | None = None) -> str:
    """Cheap: one grouped query over ``ingestion_run``, plus the config and date.

    On the "sql" store the fingerprint says only whether the SAP rows or the
    config changed -- what a full build is for. A new day is a re-age
    (``snapshot_store.builder.reage``, minutes, no SAP read) only with
    I13_REAGE_ENABLED, decided from the served version's reference date; and a UAT reservation refreshes
    its own material in place (``uat._apply``), so neither belongs here: each
    would otherwise start a full rebuild of over an hour. A pinned reference
    date still counts, since moving the pin is asking for different numbers.
    """
    settings = settings or get_settings()
    stored = settings.i13_snapshot_store.strip().lower() == "sql"
    config = config or get_i13_config()
    rows = db.execute(
        select(IngestionRun.target_table, func.max(IngestionRun.id), func.max(IngestionRun.finished_at))
        .where(IngestionRun.status == "succeeded", IngestionRun.target_table.in_(FINGERPRINT_TABLES))
        .group_by(IngestionRun.target_table)
        .order_by(IngestionRun.target_table)
    ).all()
    plans_file = Path(settings.i13_data_dir) / "platform" / "consumption_plans.csv"
    # Only while the file is actually read -- see I13_REFERENCE_PLANS_ENABLED.
    # Otherwise regenerating it would rebuild a snapshot it cannot affect.
    plans_stamp = (
        plans_file.stat().st_mtime_ns
        if settings.i13_reference_plans_enabled and plans_file.exists()
        else 0
    )
    parts = [f"{table}:{run_id}:{finished}" for table, run_id, finished in rows]
    if stored:
        pinned = (settings.i13_snapshot_reference_date or "").strip()
        parts += [f"pinned:{pinned}"] if pinned else []
    else:
        parts += [f"date:{reference_date_for(settings).isoformat()}"]
    parts += [f"config:{config!r}", f"plans:{plans_stamp}"]
    # Both change which materials are OAR at all, so changing either must rebuild.
    parts.append(f"exclude_deleted:{settings.i13_exclude_deleted_materials}")
    parts.append(f"oar_mrp_types:{','.join(sorted(settings.i13_oar_mrp_type_set))}")
    # Both change which PO lines are open: every material's open-PO quantity
    # (WATCH, the assistant's facts) and the ledger's procurement status.
    parts.append(f"open_po_respect_closed:{settings.i13_open_po_respect_closed}")
    parts.append(f"non_order_doc_types:{','.join(sorted(settings.i13_non_order_doc_type_set))}")
    # Changes which requisition lines the ledger holds and the reservation lifecycle.
    parts.append(f"pr_respect_deleted:{settings.i13_pr_respect_deleted}")
    if stored:
        # What the store keeps beside each payload (kinds.RECORD_LAYOUT).
        from app.initiatives.i13.snapshot_store import kinds

        parts.append(f"records:{kinds.RECORD_LAYOUT}")
    if settings.i13_uat_simulation_enabled and not stored:
        from app.models.i13_session_link import UatReservationSgtxt

        uat_count, uat_last = db.execute(
            select(func.count(UatReservationSgtxt.id), func.max(UatReservationSgtxt.created_at))
        ).one()
        parts.append(f"uat:{uat_count}:{uat_last}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def build_i13_snapshot(
    db: Session,
    *,
    version: int = 1,
    settings: Settings | None = None,
    config: I13Config | None = None,
) -> I13Snapshot:
    """Run every I13 builder once, sharing repositories, and freeze the result.

    Always does the work; :func:`get_i13_snapshot` is the cached entry point.
    """
    settings = settings or get_settings()
    config = config or get_i13_config()
    data_dir = Path(settings.i13_data_dir)
    as_of = reference_date_for(settings)
    fingerprint = compute_fingerprint(db, settings=settings, config=config)
    started = time.monotonic()

    # ONE instance of each repository for the whole build. Their reads are
    # memoized per instance (``_request_cache``), so the eight builders below
    # read each raw table once between them instead of once each.
    movement_repo = PostgresMovementRepository(db)
    procurement_repo = PostgresProcurementRepository(db)
    reservation_repo = PostgresReservationRepository(db)

    def timed(label: str, fn):
        step_started = time.monotonic()
        result = fn()
        logger.info("I13 snapshot: %s in %.1fs", label, time.monotonic() - step_started)
        return result

    scope_index = timed("material scope index", lambda: fetch_material_scope_index(db))
    movement_metrics = timed(
        "movement metrics",
        lambda: compute_all_movement_metrics(
            movement_repo,
            thresholds=config.aging,
            window_months=config.watch.consumption_window_months,
            as_of=as_of,
        ),
    )
    # Goods issued per PO line, matched once for the ledger, WATCH and GRNI.
    history_start = min(
        (r["BudatMkpf"] for r in movement_repo.get_movement_history() if r.get("BudatMkpf") is not None),
        default=None,
    )
    line_issues = timed(
        "PO line issues",
        lambda: po_line_issues(procurement_repo, reservation_repo, movement_repo, history_start=history_start),
    )
    procurement_chain = timed("procurement chain", lambda: build_procurement_chain(procurement_repo))
    chain_diagnostics = timed("chain diagnostics", lambda: compute_chain_diagnostics(procurement_repo))
    reservation_ledger = timed(
        "reservation ledger",
        lambda: build_reservation_ledger(
            reservation_repo, procurement_repo, material_scope_index=scope_index, include_out_of_scope=True
        ),
    )
    legacy_ledger = timed(
        "legacy ledger",
        lambda: build_legacy_ledger(
            procurement_repo, reservation_repo, scope_index, include_out_of_scope=True, line_issues=line_issues
        ),
    )
    # With `db`, so captured plans count towards acquired-vs-plan (gap G1).
    watch_metrics = timed(
        "WATCH metrics",
        lambda: compute_watch_metrics(
            movement_repo, procurement_repo, reservation_repo, scope_index, config, data_dir, as_of=as_of, db=db,
            line_issues=line_issues,
        ),
    )
    reference_plans = tuple(load_reference_plans(data_dir))
    plans = list(reference_plans) + load_captured_plans(db)
    attribution = timed(
        "consumption attribution",
        lambda: ConsumptionAttributionService(
            cost_centre_enabled=config.attribution.cost_centre_enabled
        ).attribute_entries(reservation_ledger, reservation_repo.get_reservations(), plans),
    )
    reclassification = timed(
        "reclassification", lambda: build_reclassification_candidates(movement_repo, scope_index, config, as_of=as_of)
    )
    monthly = timed("monthly consumption", lambda: _monthly_consumption(movement_repo.get_movement_history()))
    stock_by_key = dict(movement_repo.get_current_stock())
    issue_events, history_start = _issue_events(movement_repo.get_movement_history())
    receipt_dates = _receipt_dates(procurement_repo.get_goods_receipt_history())

    # Session IDs typed into the reservations' item text (SGTXT): keep the
    # text, and bring session_reservation_link in step with it. The same rows
    # the ledger was built from (memoized), so this is no extra read.
    reservation_rows = reservation_repo.get_reservations()
    sgtxt_by_reservation = {(r["Rsnum"], r["Rspos"]): r["Sgtxt"] for r in reservation_rows if r.get("Sgtxt")}
    linked = timed("session links", lambda: sync_links(db, reservation_rows))
    db.commit()
    logger.info("I13 snapshot: session links %s", linked)

    # The summary's band counts, exactly as summary.build_summary counts them:
    # OAR keys only, and an OAR key with no movement history is NON_MOVING.
    oar_keys = {key for key, code in scope_index.items() if classify_material_scope(code) is MaterialScope.OAR}
    band_counts = {AgingBand.FAST.value: 0, AgingBand.SLOW.value: 0, AgingBand.NON_MOVING.value: 0}
    seen: set[Key] = set()
    for metric in movement_metrics:
        key = (metric.material, metric.plant)
        if key in oar_keys:
            seen.add(key)
            band_counts[metric.aging_band.value] += 1
    band_counts[AgingBand.NON_MOVING.value] += len(oar_keys - seen)

    elapsed = time.monotonic() - started
    logger.info(
        "I13 snapshot v%d built in %.1fs as of %s: %d WATCH rows, %d ledger entries, %d chain entries",
        version,
        elapsed,
        as_of,
        len(watch_metrics),
        len(reservation_ledger),
        len(procurement_chain),
    )
    return I13Snapshot(
        version=version,
        reference_date=as_of,
        built_at=datetime.now(timezone.utc),
        build_seconds=round(elapsed, 1),
        fingerprint=fingerprint,
        material_scope_index=dict(scope_index),
        movement_metrics=tuple(movement_metrics),
        watch={(m.material, m.plant): m for m in watch_metrics},
        procurement_chain=tuple(procurement_chain),
        chain_diagnostics=chain_diagnostics,
        reservation_ledger=tuple(reservation_ledger),
        legacy_ledger=tuple(legacy_ledger),
        consumption_attribution=tuple(attribution),
        reclassification=tuple(reclassification),
        monthly_consumption=monthly,
        stock_by_key=stock_by_key,
        reference_plans=reference_plans,
        sgtxt_by_reservation=sgtxt_by_reservation,
        issue_events=issue_events,
        movement_history_start=history_start,
        receipt_dates_by_po_line=receipt_dates,
        # The same memoized PR rows the chain was built from: no extra read.
        pr_details_by_line=pr_details_by_line(procurement_repo.get_purchase_requisitions()),
        po_details_by_line=po_details_by_line(procurement_repo.get_purchase_order_items()),
        reservation_created_by_line={
            (r["Rsnum"], r["Rspos"]): r.get("Crdat") for r in reservation_rows if r.get("Rsnum") and r.get("Rspos")
        },
        oar_position_count=len(oar_keys),
        band_counts=band_counts,
    )


# --- the cache ---------------------------------------------------------------


@dataclass
class _State:
    snapshot: I13Snapshot | None = None
    status: str = "idle"  # idle | building | ready | failed
    building_since: datetime | None = None
    last_error: str | None = None
    last_check: float = 0.0
    failed_at: float = 0.0
    thread: threading.Thread | None = None


_state = _State()
_RETRY_AFTER_FAILURE_SECONDS = 60.0
# Guards `_state`. Held only briefly -- never across a build.
_lock = threading.Lock()
# Serialises builds, so two triggers never spend 40 seconds producing one answer.
_build_lock = threading.Lock()


def _next_version() -> int:
    return (_state.snapshot.version + 1) if _state.snapshot else 1


def _build_and_swap(reason: str) -> I13Snapshot | None:
    with _build_lock:
        with _lock:
            _state.status = "building"
            _state.building_since = datetime.now(timezone.utc)
            version = _next_version()
        logger.info("I13 snapshot build started (%s)", reason)
        db = get_sessionmaker()()
        try:
            with exclusive_build("I13"):
                snapshot = build_i13_snapshot(db, version=version)
        except Exception as exc:  # noqa: BLE001 -- recorded and surfaced, never swallowed silently
            logger.exception("I13 snapshot build failed (%s)", reason)
            with _lock:
                _state.status = "failed" if _state.snapshot is None else "ready"
                _state.last_error = f"{type(exc).__name__}: {exc}"
                _state.building_since = None
                _state.failed_at = time.monotonic()
            return None
        finally:
            db.close()
        with _lock:
            _state.snapshot = snapshot
            _state.status = "ready"
            _state.last_error = None
            _state.building_since = None
            _state.last_check = time.monotonic()
        return snapshot


def _build_after(after: threading.Thread | None, reason: str) -> None:
    if after is not None:
        after.join()
    _build_and_swap(reason)


def start_background_build(reason: str, *, after: threading.Thread | None = None) -> bool:
    """Build (or rebuild) on a daemon thread. Returns False if one is running.

    With ``after``, the build starts only once that thread has finished -- how
    start-up puts it behind the I08 build. Routes see ``building`` meanwhile,
    rather than starting a build of their own.

    With ``I13_SNAPSHOT_STORE=sql`` the build is the batched one into Azure SQL
    (``snapshot_store``), and start-up builds only when nothing current is
    stored -- see ``snapshot_store/lifecycle.py``.
    """
    from app.initiatives.i13.snapshot_store import lifecycle

    if lifecycle.enabled():
        if reason == "start-up":
            threading.Thread(target=lifecycle.start_up, args=(after,), name="i13-store-start", daemon=True).start()
            return True
        # A manual refresh is someone asking on purpose: it is not held back
        # by the automatic-attempt limit.
        return lifecycle.start_background_build(reason, after=after, manual=reason.startswith("manual"))
    with _lock:
        if _state.thread is not None and _state.thread.is_alive():
            return False
        if _state.snapshot is None:
            _state.status = "building"
            _state.building_since = datetime.now(timezone.utc)
        thread = threading.Thread(target=_build_after, args=(after, reason), name="i13-snapshot", daemon=True)
        _state.thread = thread
    thread.start()
    return True


def get_i13_snapshot() -> I13Snapshot:
    """The current snapshot.

    * Available (even mid-rebuild) -> returned at once.
    * Never started -> built now, synchronously (I8's lazy behaviour).
    * First build running in the background -> :class:`SnapshotBuilding`.
    * Last build failed and nothing to serve -> :class:`SnapshotFailed`.
    """
    with _lock:
        snapshot, status = _state.snapshot, _state.status
        building_since, last_error = _state.building_since, _state.last_error
        background = _state.thread is not None and _state.thread.is_alive()
        failed_ago = time.monotonic() - _state.failed_at
    if snapshot is not None:
        return snapshot
    if background:
        raise SnapshotBuilding(building_since)
    if status == "failed":
        # Retried, but not on every request: a build that fails fast (database
        # down) would otherwise be re-attempted by every caller in a tight loop.
        if failed_ago >= _RETRY_AFTER_FAILURE_SECONDS and start_background_build("retry after failure"):
            raise SnapshotBuilding(datetime.now(timezone.utc))
        raise SnapshotFailed(last_error or "unknown error")
    built = _build_and_swap("first request")
    if built is None:
        with _lock:
            raise SnapshotFailed(_state.last_error or "unknown error")
    return built


def peek_i13_snapshot() -> I13Snapshot | None:
    """The current snapshot if there is one; never builds, never raises."""
    with _lock:
        return _state.snapshot


def serving_snapshot(db: Session):
    """What a scoped background job (post-capture detection, UAT) should read:
    the stored version over ``db`` with ``I13_SNAPSHOT_STORE=sql``, else the
    in-memory snapshot if one is built. ``None`` sends the caller live."""
    if not get_settings().i13_snapshot_enabled:
        return None
    from app.initiatives.i13.snapshot_store import lifecycle

    if lifecycle.enabled():
        from app.initiatives.i13.snapshot_store.reader import SqlSnapshot

        run = lifecycle.ready_run(db)
        return SqlSnapshot(db, run) if run is not None else None
    return peek_i13_snapshot()


def served_info() -> dict[str, Any] | None:
    """What the I13 response headers report: when the served snapshot was
    built, as of which date, and whether a rebuild is running."""
    from app.initiatives.i13.snapshot_store import lifecycle

    if lifecycle.enabled():
        return lifecycle.served_info()
    current = peek_i13_snapshot()
    if current is None:
        return None
    return {
        "built_at": current.built_at,
        "reference_date": current.reference_date,
        "rebuilding": snapshot_status()["rebuilding"],
    }


def snapshot_status() -> dict[str, Any]:
    from app.initiatives.i13.snapshot_store import lifecycle

    if lifecycle.enabled():
        return lifecycle.status()
    with _lock:
        snapshot = _state.snapshot
        return {
            "status": _state.status,
            "enabled": get_settings().i13_snapshot_enabled,
            "version": snapshot.version if snapshot else None,
            "reference_date": snapshot.reference_date if snapshot else None,
            "built_at": snapshot.built_at if snapshot else None,
            "build_seconds": snapshot.build_seconds if snapshot else None,
            "fingerprint": snapshot.fingerprint if snapshot else None,
            "building_since": _state.building_since,
            "rebuilding": _state.snapshot is not None and _state.status == "building",
            "last_error": _state.last_error,
        }


def check_fingerprint(db: Session, *, min_interval_seconds: float | None = None) -> bool:
    """Start a background rebuild if the data under the snapshot has changed.

    Rate-limited to one check per ``i13_snapshot_check_interval_seconds``.
    Returns True when a rebuild was started.
    """
    from app.initiatives.i13.snapshot_store import lifecycle

    if lifecycle.enabled():
        return lifecycle.check_fingerprint(db, min_interval_seconds=min_interval_seconds)
    interval = (
        get_settings().i13_snapshot_check_interval_seconds if min_interval_seconds is None else min_interval_seconds
    )
    with _lock:
        snapshot = _state.snapshot
        if snapshot is None or time.monotonic() - _state.last_check < interval:
            return False
        _state.last_check = time.monotonic()
    current = compute_fingerprint(db)
    if current == snapshot.fingerprint:
        return False
    logger.info("I13 snapshot fingerprint changed (%s -> %s); rebuilding", snapshot.fingerprint, current)
    return start_background_build("data changed")


def refresh_material(db: Session, material: str, plant: str, *, reservations: bool = False) -> bool:
    """Recompute one material-plant and swap it into the snapshot.

    Always its WATCH row (a plan captured through the assistant gives
    acquired-vs-plan something to measure against). With ``reservations=True``
    also its reservation-ledger entries, attributions and SGTXT -- after a UAT
    reservation is simulated or stamped -- and it re-syncs that material's
    session links. Scoped, so it costs about what the assistant's own
    assessment costs, not a rebuild. Returns False when there is no snapshot.
    """
    from app.initiatives.i13.snapshot_store import lifecycle

    if lifecycle.enabled():
        from app.initiatives.i13.snapshot_store.refresh import (
            refresh_material as refresh_stored,
        )

        return refresh_stored(db, material, plant, reservations=reservations)
    snapshot = peek_i13_snapshot()
    if snapshot is None:
        return False
    settings = get_settings()
    config = get_i13_config()
    key = (material, plant)
    movement_repo = PostgresMovementRepository(db)
    procurement_repo = PostgresProcurementRepository(db)
    reservation_repo = PostgresReservationRepository(db)
    scope_index = fetch_material_scope_index(db, material=material, plant=plant)
    metrics = compute_watch_metrics(
        movement_repo,
        procurement_repo,
        reservation_repo,
        scope_index,
        config,
        Path(settings.i13_data_dir),
        material=material,
        plant=plant,
        as_of=snapshot.reference_date,
        db=db,
        history_start=snapshot.movement_history_start,
    )
    fresh = next((m for m in metrics if (m.material, m.plant) == key), None)

    entries: list[ReservationLedgerEntry] = []
    attributions: list[ConsumptionAttribution] = []
    rows: list[Row] = []
    if reservations:
        rows = reservation_repo.get_reservations(material=material, plant=plant)
        # Same memoized repository, so this is the ledger WATCH just used.
        entries = build_reservation_ledger(
            reservation_repo,
            procurement_repo,
            material_scope_index=scope_index,
            material=material,
            plant=plant,
            include_out_of_scope=True,
        )
        plans = list(snapshot.reference_plans) + load_captured_plans(db)
        attributions = ConsumptionAttributionService(
            cost_centre_enabled=config.attribution.cost_centre_enabled
        ).attribute_entries(entries, rows, plans)
        sync_links(db, rows, scope=key)

    with _lock:
        current = _state.snapshot
        if current is None:
            return False
        watch = dict(current.watch)
        if fresh is None:
            watch.pop(key, None)
        else:
            watch[key] = fresh
        changes: dict[str, Any] = {"version": current.version + 1, "watch": watch}
        if reservations:
            changes["reservation_ledger"] = tuple(
                e for e in current.reservation_ledger if (e.material, e.plant) != key
            ) + tuple(entries)
            changes["consumption_attribution"] = tuple(
                a for a in current.consumption_attribution if (a.material, a.plant) != key
            ) + tuple(attributions)
            # Computed once: this material's reservation keys, whose SGTXT is replaced.
            replaced = {
                (e.reservation_number, e.reservation_item)
                for e in current.reservation_ledger
                if (e.material, e.plant) == key
            }
            sgtxt = {k: v for k, v in current.sgtxt_by_reservation.items() if k not in replaced}
            sgtxt.update({(r["Rsnum"], r["Rspos"]): r["Sgtxt"] for r in rows if r.get("Sgtxt")})
            changes["sgtxt_by_reservation"] = sgtxt
        _state.snapshot = replace(current, **changes)
    logger.info("I13 snapshot: refreshed %s/%s (reservations=%s)", material, plant, reservations)
    return True


def refresh_key(db: Session, material: str, plant: str) -> bool:
    """One material-plant's WATCH row -- see :func:`refresh_material`."""
    return refresh_material(db, material, plant)


def reset_i13_snapshot() -> None:
    """Drop the cached snapshot. For tests."""
    with _lock:
        _state.snapshot = None
        _state.status = "idle"
        _state.building_since = None
        _state.last_error = None
        _state.last_check = 0.0
    with _queue_lock:
        _queue_cache.clear()


# --- request-time results over the snapshot + live plans -------------------


def current_plans(db: Session, snapshot: I13Snapshot) -> list[ConsumptionPlan]:
    """Reference plans (frozen with the snapshot) + captured plans (live)."""
    return list(snapshot.reference_plans) + load_captured_plans(db)


_queue_cache: dict[tuple[int, int], tuple[ExceptionQueueItem, ...]] = {}
_queue_lock = threading.Lock()


def exception_queue(snapshot: I13Snapshot, plans: list[ConsumptionPlan]) -> tuple[ExceptionQueueItem, ...]:
    """The legacy (W6.3) exception queue over the snapshot and these plans.

    Cached per (snapshot version, plans) -- a captured plan changes the key,
    so the summary's no-plan/plan-breach counts move on the next request.
    """
    key = (snapshot.version, hash(tuple((p.plan_id, p.status, p.planned_quantity) for p in plans)))
    with _queue_lock:
        cached = _queue_cache.get(key)
    if cached is not None:
        return cached
    config = get_i13_config()
    items = tuple(
        exception_queue_from(
            list(snapshot.reservation_ledger),
            plans,
            snapshot.watch_sorted,
            config,
            as_of=snapshot.reference_date,
        )
    )
    with _queue_lock:
        _queue_cache.clear()
        _queue_cache[key] = items
    return items
