"""GET /api/i13/utilisation-ledger.

W6.2: Reservation -> PR -> PO -> GR -> GI, the complete I13 STITCH ledger,
OAR-scoped by default (W2.4). Reads real Postgres data only -- routes stay
thin; all stitching lives in ``app.initiatives.i13.reservation_ledger``.
"""

from collections.abc import Mapping
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.i13.deps import (
    CREATED_DATES_HEADER,
    CreatedRange,
    created_range,
    mark_created_dates,
    required_range,
    page,
    snapshot_or_live,
    with_expected_delivery,
    with_material_names,
    with_sap_user_names,
)
from app.core.db import get_db
from app.initiatives.i13.attribution import attribute_consumption
from app.initiatives.i13.models import LifecycleStatus, ReservationLedgerEntry
from app.initiatives.i13.ordering import newest_created_first
from app.initiatives.i13.reservation_ledger import build_reservation_ledger
from app.initiatives.i13.session_link import (
    session_by_reservation,
    session_plan_windows,
    session_references,
    session_requesters,
    session_signed_in_users,
)
from app.initiatives.i13.snapshot import I13Snapshot
from app.initiatives.i13.snapshot_store import kinds
from app.initiatives.i13.snapshot_store.reader import SqlSnapshot
from app.initiatives.i13.uat import SIMULATED_RANGE_START
from app.integrations.sap.postgres_material import fetch_material_scope_index
from app.integrations.sap.postgres_procurement import PostgresProcurementRepository
from app.integrations.sap.postgres_reservation import PostgresReservationRepository
from app.schemas.i13 import ReservationLedgerEntryResponse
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


def window_in_range(window: tuple[date | None, date | None] | None, wanted: CreatedRange) -> bool:
    """Whether a plan's consumption window touches the Required at range
    (user review, 24 Dec 2026): Required at shows an assistant reservation's
    window, so the filter matches what the column shows. A plan with no
    window, or no plan, is never in a range."""
    if window is None:
        return False
    start, end = window[0] or window[1], window[1] or window[0]
    if start is None or end is None:
        return False
    return (wanted.end is None or start <= wanted.end) and (wanted.start is None or end >= wanted.start)


def _in_required_window(db: Session, sessions: Mapping[tuple[str, str], str], wanted: CreatedRange) -> set[tuple[str, str]]:
    """The assistant reservations whose plan window is in the range."""
    windows = session_plan_windows(db, set(sessions.values()))
    return {key for key, sid in sessions.items() if window_in_range(windows.get(sid), wanted)}


def _session_links(db: Session) -> tuple[dict[tuple[str, str], str], dict[str, str], dict[str, str]]:
    """Reservation -> linked session (by SGTXT), and how each linked session is
    quoted on screen, plus the name in each session's Requester box. The link
    table is small (one row per linked reservation item), so all are read
    whole, once per request."""
    sessions = session_by_reservation(db)
    ids = set(sessions.values())
    return sessions, session_references(db, ids), session_requesters(db, ids)


def _signed_in(db: Session, entries, sessions: Mapping[tuple[str, str], str]) -> dict[str, tuple[str, str]]:
    """Who was signed in for each assistant session on a page (that page only)."""
    keys = [(e.reservation_number, e.reservation_item) for e in entries]
    return session_signed_in_users(db, {sessions[k] for k in keys if k in sessions})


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


def _to_response(
    entry: ReservationLedgerEntry,
    sessions: dict[tuple[str, str], str] | None = None,
    sgtxt: Mapping[tuple[str, str], str] | None = None,
    history_start: date | None = None,
    references: Mapping[str, str] | None = None,
    requesters: Mapping[str, str] | None = None,
    dates: _Dates | None = None,
    signed_in: Mapping[str, tuple[str, str]] | None = None,
) -> ReservationLedgerEntryResponse:
    attribution = attribute_consumption(entry)
    response = ReservationLedgerEntryResponse.model_validate(entry)
    key = (entry.reservation_number, entry.reservation_item)
    session_id = (sessions or {}).get(key)
    user = (signed_in or {}).get(session_id) if session_id else None
    return response.model_copy(
        update={
            "attribution_status": attribution.status,
            "attribution_evidence": attribution.evidence,
            "session_id": session_id,
            "session_reference": (references or {}).get(session_id, session_id) if session_id else None,
            # The name typed in the assistant. A Non-AI reservation has none.
            # ``goods_recipient`` (RESB-WEMPF, the tab's Requester) and
            # ``created_by`` (RKPF-USNAM, Created by) are copied from the entry.
            "requester_name": (requesters or {}).get(session_id) if session_id else None,
            # Who was signed in when the assistant ran (assistant reservations,
            # real sign-in only); the screen falls back to ``created_by``.
            "created_by_user": user[0] if user else None,
            "created_by_user_email": (user[1] or None) if user else None,
            "sgtxt": (sgtxt or {}).get(key),
            "uat_simulated": int(entry.reservation_number) >= SIMULATED_RANGE_START
            if entry.reservation_number.isdigit()
            else False,
            "issued_before_history": issued_before_history(entry, history_start),
            "movement_history_start": history_start,
            **(dates.fields(entry, session_id) if dates is not None else {}),
        }
    )


@with_material_names()
@with_expected_delivery()
@with_sap_user_names()
def live_reservation_ledger(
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
    ai: bool | None = Query(
        None,
        description=(
            "true: only reservations made through the assistant (their item text names a session); "
            "false: only those raised directly in SAP (Non-AI). Unset: both."
        ),
    ),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    created: CreatedRange = Depends(created_range),
    required: CreatedRange = Depends(required_range),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> list[ReservationLedgerEntryResponse]:
    """Newest created (RESB-CRDAT) first, then newest reservation number.
    ``created_from`` / ``created_to`` keep the reservations created in that
    range, both days included."""
    sessions, references, requesters = _session_links(db)
    sgtxt: Mapping[tuple[str, str], str] | None = None
    wanted_statuses = lifecycle_filter(lifecycle_status)
    # AI / Non-AI (8 Dec 2026): a reservation is AI when its item text names
    # an assistant session -- exactly what the Session column shows.
    ai_keys = set(sessions)
    if isinstance(snapshot, SqlSnapshot):
        keys = None
        if session_id:
            wanted_session = session_id.strip().upper()
            keys = {key for key, sid in sessions.items() if sid == wanted_session}
        if ai is True:
            keys = ai_keys if keys is None else keys & ai_keys
        elif ai is False and keys is not None:
            keys = keys - ai_keys
        rows, total = snapshot.reservation_ledger(
            material=material, plant=plant, reservation_number=reservation_number, pr_number=pr_number,
            lifecycle_status=wanted_statuses, oar_only=not include_out_of_scope, reservation_keys=keys,
            excluded_keys=ai_keys if ai is False and keys is None else None,
            created_from=created.start, created_to=created.end,
            required_from=required.start, required_to=required.end,
            required_by_plan=(ai_keys, _in_required_window(db, sessions, required)) if required else None,
            limit=limit, offset=offset,
        )
        response.headers["X-Total-Count"] = str(total)
        mark_created_dates(response, snapshot, kinds.RLEDGER, created)
        texts = {(e.reservation_number, e.reservation_item): s for e, s in rows if s}
        dates = _Dates(db, [entry for entry, _ in rows], sessions)
        signed_in = _signed_in(db, [entry for entry, _ in rows], sessions)
        return [
            _to_response(
                entry, sessions, texts, snapshot.recorded_history_start, references, requesters, dates, signed_in
            )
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
    if ai is not None:
        entries = [e for e in entries if ((e.reservation_number, e.reservation_item) in ai_keys) is ai]
    if created:
        entries = [e for e in entries if created.holds(e.created_on)]
    if required:
        in_window = _in_required_window(db, sessions, required)
        entries = [
            e
            for e in entries
            if (
                (e.reservation_number, e.reservation_item) in in_window
                if (e.reservation_number, e.reservation_item) in ai_keys
                else required.holds(e.requirement_date)
            )
        ]
    # Newest created first, as the stored snapshot orders it.
    entries = newest_created_first(entries)
    # The in-memory snapshot holds the same history start; the live path does not know it.
    history_start = snapshot.movement_history_start if snapshot is not None else None
    shown = page(entries, response, limit=limit, offset=offset)
    dates = _Dates(db, shown, sessions)
    signed_in = _signed_in(db, shown, sessions)
    return [
        _to_response(entry, sessions, sgtxt, history_start, references, requesters, dates, signed_in)
        for entry in shown
    ]


@with_expected_delivery()
@with_sap_user_names()
def live_reservation_ledger_entry(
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
            _Dates(db, [entry], sessions), _signed_in(db, [entry], sessions),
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
        _Dates(db, [matching[0]], sessions),
        _signed_in(db, [matching[0]], sessions),
    )


# --- the routes: this environment's ledger, or an imported copy -------------------
#
# ``?source=prod`` (the Reservations tab only, 15 Dec 2026) serves the copy of
# prod's ledger loaded into ``i13_reservations_import``, row for row in prod's
# order and shape, with each row's verdict and saving. Without it -- every
# other screen -- the route is the live ledger it always was. The live
# functions above carry the name, unit and delivery decorators; the copy
# already holds what prod's filled in, so it skips them.


def _import_run(db: Session, source: str):
    from app.core.config import get_settings
    from app.initiatives.i13.reservations_import import store as import_store

    if not get_settings().i13_reservations_import_enabled:
        raise HTTPException(status_code=404, detail="The reservations import is off (I13_RESERVATIONS_IMPORT_ENABLED).")
    run = import_store.current_run(db, source.strip().lower())
    if run is None:
        raise HTTPException(status_code=404, detail=f"No {source} reservations are loaded.")
    return run


@router.get("/utilisation-ledger", response_model=list[ReservationLedgerEntryResponse])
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
    ai: bool | None = Query(
        None,
        description=(
            "true: only reservations made through the assistant (their item text names a session); "
            "false: only those raised directly in SAP (Non-AI). Unset: both."
        ),
    ),
    verdict: str | None = Query(
        None, description="With source only: one verdict bucket (disagree, covered, no-concern, ai, not-judged). See reservations_import."
    ),
    source: str | None = Query(
        None, description="'prod': the imported copy of that environment's ledger, with verdicts (Reservations tab)."
    ),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    created: CreatedRange = Depends(created_range),
    required: CreatedRange = Depends(required_range),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> list[ReservationLedgerEntryResponse]:
    """Newest created (RESB-CRDAT) first, then newest reservation number.
    ``created_from`` / ``created_to`` keep the reservations created in that
    range, both days included."""
    if source:
        from app.initiatives.i13.reservations_import import store as import_store

        if required:
            # The imported copy keeps no requirement date to filter on (user review, Dec 2026).
            raise HTTPException(
                status_code=422, detail="required_from / required_to are not available on an imported ledger"
            )
        if verdict and verdict not in import_store.FILTERS:
            raise HTTPException(status_code=422, detail=f"verdict must be one of: {', '.join(import_store.FILTERS)}")
        run = _import_run(db, source)
        rows, total = import_store.list_rows(
            db, run, import_filters(
                material, plant, reservation_number, pr_number, lifecycle_status, session_id, ai, created, verdict
            ),
            limit=limit, offset=offset,
        )
        response.headers["X-Total-Count"] = str(total)
        if created:
            response.headers[CREATED_DATES_HEADER] = "stored"
        return rows
    return live_reservation_ledger(
        response=response, material=material, plant=plant, reservation_number=reservation_number,
        pr_number=pr_number, lifecycle_status=lifecycle_status, include_out_of_scope=include_out_of_scope,
        session_id=session_id, ai=ai, limit=limit, offset=offset, created=created, required=required, db=db,
        snapshot=snapshot,
    )


def import_filters(material, plant, reservation_number, pr_number, lifecycle_status, session_id, ai, created, verdict):
    from app.initiatives.i13.reservations_import.store import Filters

    return Filters(
        material=material, plant=plant, reservation_number=reservation_number, pr_number=pr_number,
        statuses=lifecycle_filter(lifecycle_status), session_id=session_id, ai=ai,
        created_from=created.start, created_to=created.end, verdict=verdict or None,
    )


@router.get("/utilisation-ledger/{reservation_number}/{reservation_item}", response_model=ReservationLedgerEntryResponse)
def get_reservation_ledger_entry(
    reservation_number: str,
    reservation_item: str,
    include_out_of_scope: bool = Query(False, description="See /utilisation-ledger."),
    source: str | None = Query(None, description="See /utilisation-ledger."),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> ReservationLedgerEntryResponse:
    if source:
        from app.initiatives.i13.reservations_import import store as import_store

        found = import_store.one(db, _import_run(db, source), reservation_number, reservation_item)
        if found is None:
            raise HTTPException(status_code=404, detail="Reservation ledger entry not found")
        return found
    return live_reservation_ledger_entry(
        reservation_number=reservation_number, reservation_item=reservation_item,
        include_out_of_scope=include_out_of_scope, db=db, snapshot=snapshot,
    )
