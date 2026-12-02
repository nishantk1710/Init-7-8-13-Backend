"""GET /api/i13/utilisation-ledger.

W6.2: Reservation -> PR -> PO -> GR -> GI, the complete I13 STITCH ledger,
OAR-scoped by default (W2.4). Reads real Postgres data only -- routes stay
thin; all stitching lives in ``app.initiatives.i13.reservation_ledger``.
"""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.i13.deps import page, snapshot_or_live, with_expected_delivery, with_material_names
from app.api.i13.non_ai_suggestion import briefs_for
from app.api.i13.non_ai_suggestion import enabled as ai_on_the_day_enabled
from app.core.db import get_db
from app.initiatives.i13.attribution import attribute_consumption
from app.initiatives.i13.models import LifecycleStatus, ReservationLedgerEntry
from app.initiatives.i13.non_ai_suggestion import store as ai_on_the_day_store
from app.initiatives.i13.ordering import newest_requirement_first
from app.initiatives.i13.reservation_ledger import build_reservation_ledger
from collections.abc import Mapping

from app.initiatives.i13.session_link import (
    session_by_reservation,
    session_plan_windows,
    session_references,
    session_requesters,
)
from app.initiatives.i13.snapshot import I13Snapshot
from app.initiatives.i13.snapshot_store.reader import SqlSnapshot
from app.initiatives.i13.uat import SIMULATED_RANGE_START
from app.integrations.sap.postgres_material import fetch_material_scope_index
from app.integrations.sap.postgres_procurement import PostgresProcurementRepository
from app.integrations.sap.postgres_reservation import PostgresReservationRepository
from app.schemas.i13 import AiOnTheDayBrief, ReservationLedgerEntryResponse
from app.shared.material_scope import MaterialScope

router = APIRouter()


def _sgtxt_of(rows) -> dict[tuple[str, str], str]:
    return {(r["Rsnum"], r["Rspos"]): r["Sgtxt"] for r in rows if r.get("Sgtxt")}


def lifecycle_filter(raw: str | None) -> frozenset[str] | None:
    """The statuses ``?lifecycle_status=`` asks for: one, or several
    comma-separated (the Reservations tab's "Not issued" is every status short
    of an issue). None when it asks for none; an unknown value is dropped, so
    one that names only unknown values matches nothing. Pure, for the tests."""
    if not raw or not raw.strip():
        return None
    wanted = set()
    for part in raw.split(","):
        try:
            wanted.add(LifecycleStatus(part.strip().upper()).value)
        except ValueError:
            continue
    return frozenset(wanted)


def issued_before_history(entry: ReservationLedgerEntry, history_start: date | None) -> bool:
    """Nothing issued, and required before the earliest movement held: an issue
    could predate the history, so 0 is not a known zero. Pure, for the tests."""
    return bool(
        history_start
        and entry.requirement_date
        and entry.issued_quantity == 0
        and entry.requirement_date < history_start
    )


def _session_links(db: Session) -> tuple[dict[tuple[str, str], str], dict[str, str], dict[str, str]]:
    """Reservation -> linked session (by SGTXT), and how each linked session is
    quoted on screen, plus the name in each session's Requester box. The link
    table is small (one row per linked reservation item), so all are read
    whole, once per request."""
    sessions = session_by_reservation(db)
    ids = set(sessions.values())
    return sessions, session_references(db, ids), session_requesters(db, ids)


class _Dates:
    """The planned window of the assistant session each reservation on a page
    is linked to (read for that page only -- the plan table is small), and the
    reservation's created date (RESB-CRDAT), which the ledger entry carries
    from the build. SAP pre-fills its requirement date (RESB-BDTER) from the
    created date: equal on every assistant reservation on prod (25-Nov-2026),
    so the screen reads the plan's window for those."""

    def __init__(self, db: Session, entries, sessions: Mapping[tuple[str, str], str]):
        keys = [(e.reservation_number, e.reservation_item) for e in entries]
        self.windows = session_plan_windows(db, {sessions[k] for k in keys if k in sessions})

    def fields(self, entry: ReservationLedgerEntry, session_id: str | None) -> dict:
        window = self.windows.get(session_id) if session_id else None
        return {
            "created_date": entry.created_on,
            "plan_recorded": window is not None,
            "planned_start": window[0] if window else None,
            "planned_end": window[1] if window else None,
        }


def ai_on_the_day_keys(db: Session, wanted: str | None) -> set[tuple[str, str]] | None:
    """The rows ``?ai_on_the_day=`` asks for: ``any`` = every Non-AI reservation
    sized, else one outcome (``AI lower``...). None when it asks for none; empty
    when the feature is off, so the filter then matches nothing."""
    if not wanted or not wanted.strip():
        return None
    if not ai_on_the_day_enabled():
        return set()
    outcome = wanted.strip()
    return ai_on_the_day_store.keys(db, outcome=None if outcome.lower() == "any" else outcome)


def _ai_for(db: Session, entries) -> Mapping[tuple[str, str], AiOnTheDayBrief]:
    return briefs_for(db, [(e.reservation_number, e.reservation_item) for e in entries])


def _to_response(
    entry: ReservationLedgerEntry,
    sessions: dict[tuple[str, str], str] | None = None,
    sgtxt: Mapping[tuple[str, str], str] | None = None,
    history_start: date | None = None,
    references: Mapping[str, str] | None = None,
    requesters: Mapping[str, str] | None = None,
    dates: _Dates | None = None,
    ai: Mapping[tuple[str, str], AiOnTheDayBrief] | None = None,
) -> ReservationLedgerEntryResponse:
    attribution = attribute_consumption(entry)
    response = ReservationLedgerEntryResponse.model_validate(entry)
    key = (entry.reservation_number, entry.reservation_item)
    session_id = (sessions or {}).get(key)
    return response.model_copy(
        update={
            "attribution_status": attribution.status,
            "attribution_evidence": attribution.evidence,
            "session_id": session_id,
            "session_reference": (references or {}).get(session_id, session_id) if session_id else None,
            # Only a reservation made through the assistant has one: SAP carries
            # no requester (RESB-WEMPF is the goods recipient, not who asked).
            "requester_name": (requesters or {}).get(session_id) if session_id else None,
            "sgtxt": (sgtxt or {}).get(key),
            "uat_simulated": int(entry.reservation_number) >= SIMULATED_RANGE_START
            if entry.reservation_number.isdigit()
            else False,
            "issued_before_history": issued_before_history(entry, history_start),
            "movement_history_start": history_start,
            **(dates.fields(entry, session_id) if dates is not None else {}),
            "ai_on_the_day": (ai or {}).get(key),
        }
    )


@router.get("/utilisation-ledger", response_model=list[ReservationLedgerEntryResponse])
@with_material_names()
@with_expected_delivery()
def list_reservation_ledger(
    response: Response,
    material: str | None = Query(None),
    plant: str | None = Query(None),
    reservation_number: str | None = Query(None),
    pr_number: str | None = Query(None),
    lifecycle_status: str | None = Query(
        None, description="One status, or several comma-separated (RESERVED,PR_CREATED,...): any of them matches."
    ),
    include_out_of_scope: bool = Query(False, description="Include non-OAR (Min-Max/Excluded) materials."),
    session_id: str | None = Query(None, description="Only reservations whose SGTXT names this session."),
    ai_on_the_day: str | None = Query(
        None, description="Only Non-AI reservations sized as the assistant would have: 'any', or one outcome (AI lower, Same, AI higher, Guide only, Not enough history)."
    ),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> list[ReservationLedgerEntryResponse]:
    sessions, references, requesters = _session_links(db)
    sgtxt: Mapping[tuple[str, str], str] | None = None
    wanted_statuses = lifecycle_filter(lifecycle_status)
    if isinstance(snapshot, SqlSnapshot):
        keys = None
        if session_id:
            wanted_session = session_id.strip().upper()
            keys = {key for key, sid in sessions.items() if sid == wanted_session}
        ai_keys = ai_on_the_day_keys(db, ai_on_the_day)
        if ai_keys is not None:
            keys = ai_keys if keys is None else keys & ai_keys
        rows, total = snapshot.reservation_ledger(
            material=material, plant=plant, reservation_number=reservation_number, pr_number=pr_number,
            lifecycle_status=wanted_statuses, oar_only=not include_out_of_scope, reservation_keys=keys,
            limit=limit, offset=offset,
        )
        response.headers["X-Total-Count"] = str(total)
        texts = {(e.reservation_number, e.reservation_item): s for e, s in rows if s}
        dates = _Dates(db, [entry for entry, _ in rows], sessions)
        ai = _ai_for(db, [entry for entry, _ in rows])
        return [
            _to_response(entry, sessions, texts, snapshot.recorded_history_start, references, requesters, dates, ai)
            for entry, _ in rows
        ]
    if snapshot is not None:
        sgtxt = snapshot.sgtxt_by_reservation
        source = snapshot.reservation_ledger if include_out_of_scope else snapshot.reservation_ledger_oar
        entries = [
            e
            for e in source
            if (not material or e.material == material)
            and (not plant or e.plant == plant)
            and (not reservation_number or e.reservation_number == reservation_number)
            and (not pr_number or e.pr_number == pr_number)
        ]
    else:
        reservation_repo = PostgresReservationRepository(db)
        procurement_repo = PostgresProcurementRepository(db)
        material_scope_index = fetch_material_scope_index(db, material=material, plant=plant)
        entries = build_reservation_ledger(
            reservation_repo,
            procurement_repo,
            material_scope_index=material_scope_index,
            material=material,
            plant=plant,
            reservation_number=reservation_number,
            pr_number=pr_number,
            include_out_of_scope=include_out_of_scope,
        )
        # The same memoized rows the ledger was built from.
        sgtxt = _sgtxt_of(
            reservation_repo.get_reservations(
                reservation_number=reservation_number, pr_number=pr_number, material=material, plant=plant
            )
        )
    if wanted_statuses is not None:
        entries = [e for e in entries if e.lifecycle_status.value in wanted_statuses]
    if session_id:
        wanted = session_id.strip().upper()
        linked = {key for key, sid in sessions.items() if sid == wanted}
        entries = [e for e in entries if (e.reservation_number, e.reservation_item) in linked]
    ai_keys = ai_on_the_day_keys(db, ai_on_the_day)
    if ai_keys is not None:
        entries = [e for e in entries if (e.reservation_number, e.reservation_item) in ai_keys]
    # Newest requirement date first, as the stored snapshot orders it.
    entries = newest_requirement_first(entries)
    # The in-memory snapshot holds the same history start; the live path does not know it.
    history_start = snapshot.movement_history_start if snapshot is not None else None
    shown = page(entries, response, limit=limit, offset=offset)
    dates = _Dates(db, shown, sessions)
    ai = _ai_for(db, shown)
    return [_to_response(entry, sessions, sgtxt, history_start, references, requesters, dates, ai) for entry in shown]


@router.get("/utilisation-ledger/{reservation_number}/{reservation_item}", response_model=ReservationLedgerEntryResponse)
@with_expected_delivery()
def get_reservation_ledger_entry(
    reservation_number: str,
    reservation_item: str,
    include_out_of_scope: bool = Query(False, description="See /utilisation-ledger."),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> ReservationLedgerEntryResponse:
    if isinstance(snapshot, SqlSnapshot):
        found = snapshot.reservation_entries(
            reservation_number, reservation_item, oar_only=not include_out_of_scope
        )
        if not found:
            raise HTTPException(status_code=404, detail="Reservation ledger entry not found")
        entry, text = found[0]
        key = (entry.reservation_number, entry.reservation_item)
        sessions, references, requesters = _session_links(db)
        return _to_response(
            entry, sessions, {key: text} if text else {}, snapshot.recorded_history_start, references, requesters,
            _Dates(db, [entry], sessions), _ai_for(db, [entry]),
        )
    if snapshot is not None:
        matching = [
            e
            for e in snapshot.reservation_ledger
            if e.reservation_number == reservation_number
            and e.reservation_item == reservation_item
            and (include_out_of_scope or e.material_scope is MaterialScope.OAR)
        ]
    else:
        reservation_repo = PostgresReservationRepository(db)
        procurement_repo = PostgresProcurementRepository(db)
        material_scope_index = fetch_material_scope_index(db)
        entries = build_reservation_ledger(
            reservation_repo,
            procurement_repo,
            material_scope_index=material_scope_index,
            reservation_number=reservation_number,
            include_out_of_scope=include_out_of_scope,
        )
        matching = [e for e in entries if e.reservation_item == reservation_item]
    if not matching:
        raise HTTPException(status_code=404, detail="Reservation ledger entry not found")
    sgtxt = (
        snapshot.sgtxt_by_reservation
        if snapshot is not None
        else _sgtxt_of(PostgresReservationRepository(db).get_reservations(reservation_number=reservation_number))
    )
    sessions, references, requesters = _session_links(db)
    return _to_response(
        matching[0], sessions, sgtxt, snapshot.movement_history_start if snapshot is not None else None, references, requesters,
        _Dates(db, [matching[0]], sessions), _ai_for(db, [matching[0]]),
    )
