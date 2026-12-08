"""W6.2: Reservation -> PR -> PO -> GR -> GI, extending W6.1.

Pure unit tests against small fake repositories -- no CSV, no database, no
generated production data. Postgres query-shape/real-data tests live in
``test_reservation_ledger_postgres.py``.
"""

from datetime import date
from decimal import Decimal

from app.initiatives.i13.models import GrLinkStatus, LifecycleStatus, ReservationPrLinkStatus
from app.initiatives.i13.reservation_ledger import build_reservation_ledger
from app.shared.material_scope import MaterialScope


def _reservation(rsnum, rspos, material, plant, qty, banfn=None, bnfpo=None):
    return {
        "Rsnum": rsnum, "Rspos": rspos, "Matnr": material, "Werks": plant,
        "Bdmng": Decimal(qty), "Bdter": date(2026, 1, 1), "Banfn": banfn, "Bnfpo": bnfpo,
    }


def _gi(rsnum, rspos, bwart, qty, day):
    return {"Rsnum": rsnum, "Rspos": rspos, "Bwart": bwart, "Menge": Decimal(qty), "BudatMkpf": date(2026, 2, day)}


def _pr(banfn, bnfpo, material, plant, qty):
    return {"Banfn": banfn, "Bnfpo": bnfpo, "Matnr": material, "Werks": plant, "Menge": Decimal(qty), "Badat": date(2026, 1, 1)}


def _po(ebeln, ebelp, material, plant, qty, banfn=None, bnfpo=None):
    return {"Ebeln": ebeln, "Ebelp": ebelp, "Matnr": material, "Werks": plant, "Menge": Decimal(qty), "Banfn": banfn, "Bnfpo": bnfpo}


def _gr(ebeln, ebelp, bwart, qty, day):
    return {"Ebeln": ebeln, "Ebelp": ebelp, "Bwart": bwart, "Menge": Decimal(qty), "BudatMkpf": date(2026, 1, 1 + day)}


class _FakeReservationRepository:
    def __init__(self, reservations=(), gi_rows=()):
        self._reservations = list(reservations)
        self._gi_rows = list(gi_rows)

    def get_reservations(self, *, reservation_number=None, pr_number=None, material=None, plant=None):
        rows = self._reservations
        if reservation_number:
            rows = [r for r in rows if r["Rsnum"] == reservation_number]
        if pr_number:
            rows = [r for r in rows if r.get("Banfn") == pr_number]
        if material:
            rows = [r for r in rows if r["Matnr"] == material]
        if plant:
            rows = [r for r in rows if r["Werks"] == plant]
        return rows

    def get_goods_issue_by_reservation(self, *, reservation_number=None):
        rows = self._gi_rows
        if reservation_number:
            rows = [r for r in rows if r["Rsnum"] == reservation_number]
        return rows


class _FakeProcurementRepository:
    def __init__(self, prs=(), po_items=(), gr_rows=()):
        self._prs = list(prs)
        self._po_items = list(po_items)
        self._gr_rows = list(gr_rows)

    def get_purchase_requisitions(self, *, pr_number=None, material=None, plant=None):
        rows = self._prs
        if pr_number:
            rows = [r for r in rows if r["Banfn"] == pr_number]
        if material:
            rows = [r for r in rows if r["Matnr"] == material]
        if plant:
            rows = [r for r in rows if r["Werks"] == plant]
        return rows

    def get_purchase_order_items(self, *, po_number=None, pr_number=None, material=None, plant=None):
        rows = self._po_items
        if pr_number:
            rows = [r for r in rows if r.get("Banfn") == pr_number]
        if material:
            rows = [r for r in rows if r["Matnr"] == material]
        if plant:
            rows = [r for r in rows if r["Werks"] == plant]
        return rows

    def get_goods_receipt_history(self, *, po_number=None):
        return self._gr_rows

    def get_deterministic_gi_candidates(self, *, po_number=None):
        return []


def _oar_scope_index(*keys):
    """(material, plant) -> "ND" (an OAR MRP type) for every key given."""
    return {key: "ND" for key in keys}


def _build(reservations=(), gi_rows=(), prs=(), po_items=(), gr_rows=(), scope_index=None, **kwargs):
    reservation_repo = _FakeReservationRepository(reservations, gi_rows)
    procurement_repo = _FakeProcurementRepository(prs, po_items, gr_rows)
    scope_index = scope_index if scope_index is not None else _oar_scope_index(
        *{(r["Matnr"], r["Werks"]) for r in reservations}
    )
    return build_reservation_ledger(
        reservation_repo, procurement_repo, material_scope_index=scope_index, **kwargs
    )


# --- Reservation -> PR --------------------------------------------------


def test_reservation_links_to_pr_via_explicit_reference() -> None:
    entries = _build(
        reservations=[_reservation("50001", "1", "MAT1", "1300", "5", banfn="2000000001", bnfpo="10")],
        prs=[_pr("2000000001", "10", "MAT1", "1300", "5")],
        po_items=[_po("4500000001", "10", "MAT1", "1300", "5", banfn="2000000001", bnfpo="10")],
        gr_rows=[_gr("4500000001", "10", "101", "5", 1)],
    )
    assert len(entries) == 1
    assert entries[0].reservation_pr_link_status is ReservationPrLinkStatus.LINKED
    assert entries[0].po_number == "4500000001"
    assert entries[0].received_quantity == Decimal("5")


def test_reservation_with_no_pr_reference() -> None:
    entries = _build(reservations=[_reservation("50002", "1", "MAT1", "1300", "5")])
    assert len(entries) == 1
    assert entries[0].reservation_pr_link_status is ReservationPrLinkStatus.NO_PR_REFERENCE
    assert entries[0].po_number is None
    assert entries[0].received_quantity is None


def test_reservation_pr_reference_not_in_loaded_pr_set_is_unresolved() -> None:
    entries = _build(
        reservations=[_reservation("50003", "1", "MAT1", "1300", "5", banfn="2000000099", bnfpo="10")],
    )
    assert entries[0].reservation_pr_link_status is ReservationPrLinkStatus.PR_REFERENCE_UNRESOLVED
    assert entries[0].procurement_issued_quantity is None
    assert entries[0].direct_store_issued_quantity is None


def test_mrp_consolidation_is_reported_unresolved_not_split() -> None:
    """Two reservations pointing at the same PR item -- no approved
    allocation rule exists, so both must be CONSOLIDATION_UNRESOLVED, and
    neither may claim the shared PR's quantities."""
    entries = _build(
        reservations=[
            _reservation("50010", "1", "MAT1", "1300", "2", banfn="2000000010", bnfpo="10"),
            _reservation("50011", "1", "MAT1", "1300", "3", banfn="2000000010", bnfpo="10"),
        ],
        prs=[_pr("2000000010", "10", "MAT1", "1300", "5")],
        po_items=[_po("4500000010", "10", "MAT1", "1300", "5", banfn="2000000010", bnfpo="10")],
        gr_rows=[_gr("4500000010", "10", "101", "5", 1)],
    )
    assert len(entries) == 2
    for entry in entries:
        assert entry.reservation_pr_link_status is ReservationPrLinkStatus.CONSOLIDATION_UNRESOLVED
        assert entry.po_number is None, "must not guess which reservation owns the shared PR's PO"
        assert entry.received_quantity is None
        assert entry.procurement_issued_quantity is None


def test_a_row_with_no_reservation_number_is_skipped_and_does_not_share_the_pr() -> None:
    """8 Dec 2026, non-prod: a RESB row with no reservation number named the
    same PR item as a real reservation. It is not a reservation -- skipped --
    so the real one links to its PO and receipt instead of "PR shared"."""
    entries = _build(
        reservations=[
            _reservation("879961", "1", "MAT1", "1300", "1", banfn="2000021238", bnfpo="10"),
            _reservation(None, "1", "MAT1", "1300", "1", banfn="2000021238", bnfpo="10"),
            _reservation("  ", "2", "MAT1", "1300", "1", banfn="2000021238", bnfpo="10"),
        ],
        prs=[_pr("2000021238", "10", "MAT1", "1300", "1")],
        po_items=[_po("4500000253", "10", "MAT1", "1300", "1", banfn="2000021238", bnfpo="10")],
        gr_rows=[_gr("4500000253", "10", "101", "1", 1)],
    )
    assert [e.reservation_number for e in entries] == ["879961"]
    assert entries[0].reservation_pr_link_status is ReservationPrLinkStatus.LINKED
    assert entries[0].po_number == "4500000253"
    assert entries[0].received_quantity == Decimal("1")


def test_reservation_split_across_multiple_pos_produces_multiple_entries() -> None:
    """Reuses W6.1's own multi-sourcing finding: one PR split across two
    POs must surface as two entries under the same reservation, not one."""
    entries = _build(
        reservations=[_reservation("50020", "1", "MAT1", "1300", "20", banfn="2000000020", bnfpo="10")],
        prs=[_pr("2000000020", "10", "MAT1", "1300", "20")],
        po_items=[
            _po("4500000020", "10", "MAT1", "1300", "12", banfn="2000000020", bnfpo="10"),
            _po("4500000021", "10", "MAT1", "1300", "8", banfn="2000000020", bnfpo="10"),
        ],
    )
    assert len(entries) == 2
    assert {e.po_number for e in entries} == {"4500000020", "4500000021"}
    assert all(e.reservation_number == "50020" for e in entries)


# --- Goods issue -> Reservation (the new deterministic link) ---------------


def test_gi_resolves_via_reservation_where_w61_could_not() -> None:
    entries = _build(
        reservations=[_reservation("50030", "1", "MAT1", "1300", "10", banfn="2000000030", bnfpo="10")],
        prs=[_pr("2000000030", "10", "MAT1", "1300", "10")],
        po_items=[_po("4500000030", "10", "MAT1", "1300", "10", banfn="2000000030", bnfpo="10")],
        gr_rows=[_gr("4500000030", "10", "101", "10", 1)],
        gi_rows=[_gi("50030", "1", "201", "4", 1), _gi("50030", "1", "261", "2", 5)],
    )
    entry = entries[0]
    assert entry.issued_quantity == Decimal("6")
    assert entry.lifecycle_status is LifecycleStatus.PARTIALLY_ISSUED


def test_no_issue_yet_is_zero_not_unresolved() -> None:
    entries = _build(
        reservations=[_reservation("50031", "1", "MAT1", "1300", "10", banfn="2000000031", bnfpo="10")],
        prs=[_pr("2000000031", "10", "MAT1", "1300", "10")],
        po_items=[_po("4500000031", "10", "MAT1", "1300", "10", banfn="2000000031", bnfpo="10")],
        gr_rows=[_gr("4500000031", "10", "101", "10", 1)],
    )
    entry = entries[0]
    assert entry.issued_quantity == Decimal("0")
    assert entry.gi_link_status.value == "LINKED"
    assert entry.lifecycle_status is LifecycleStatus.RECEIVED


def test_gi_reversal_via_reservation_nets_correctly() -> None:
    entries = _build(
        reservations=[_reservation("50032", "1", "MAT1", "1300", "10", banfn="2000000032", bnfpo="10")],
        prs=[_pr("2000000032", "10", "MAT1", "1300", "10")],
        po_items=[_po("4500000032", "10", "MAT1", "1300", "10", banfn="2000000032", bnfpo="10")],
        gr_rows=[_gr("4500000032", "10", "101", "10", 1)],
        gi_rows=[_gi("50032", "1", "201", "5", 1), _gi("50032", "1", "202", "2", 3)],
    )
    assert entries[0].issued_quantity == Decimal("3")


def test_no_gi_matching_by_material_plant_alone() -> None:
    """A GI row for an unrelated reservation, same material/plant, must
    never attribute to this reservation."""
    entries = _build(
        reservations=[_reservation("50033", "1", "MAT1", "1300", "10", banfn="2000000033", bnfpo="10")],
        prs=[_pr("2000000033", "10", "MAT1", "1300", "10")],
        po_items=[_po("4500000033", "10", "MAT1", "1300", "10", banfn="2000000033", bnfpo="10")],
        gr_rows=[_gr("4500000033", "10", "101", "10", 1)],
        gi_rows=[_gi("99999999", "9", "201", "7", 1)],
    )
    assert entries[0].issued_quantity == Decimal("0")


# --- Partial availability (direct-store vs. procurement split) -------------


def test_direct_store_and_procurement_issue_split() -> None:
    """reservation qty 10; 4 issued directly (no procurement backing),
    6 procured & received & issued -- must not claim all 10 as procured."""
    entries = _build(
        reservations=[_reservation("50040", "1", "MAT1", "1300", "10", banfn="2000000040", bnfpo="10")],
        prs=[_pr("2000000040", "10", "MAT1", "1300", "6")],
        po_items=[_po("4500000040", "10", "MAT1", "1300", "6", banfn="2000000040", bnfpo="10")],
        gr_rows=[_gr("4500000040", "10", "101", "6", 1)],
        gi_rows=[_gi("50040", "1", "201", "10", 5)],
    )
    entry = entries[0]
    assert entry.issued_quantity == Decimal("10")
    assert entry.received_quantity == Decimal("6")
    assert entry.procurement_issued_quantity == Decimal("6")
    assert entry.direct_store_issued_quantity == Decimal("4")


def test_partially_issued_with_no_procurement_compares_against_reservation_quantity() -> None:
    """No PR/PO at all, and issued_quantity < reservation_quantity -- must
    read PARTIALLY_ISSUED, not ISSUED (there is no received_quantity to
    compare against, so the reservation's own requested quantity is used)."""
    entries = _build(
        reservations=[_reservation("50042", "1", "MAT1", "1300", "100")],
        gi_rows=[_gi("50042", "1", "201", "40", 1)],
    )
    entry = entries[0]
    assert entry.issued_quantity == Decimal("40")
    assert entry.direct_store_issued_quantity == Decimal("40")
    assert entry.lifecycle_status is LifecycleStatus.PARTIALLY_ISSUED


def test_all_direct_store_when_no_procurement_at_all() -> None:
    entries = _build(
        reservations=[_reservation("50041", "1", "MAT1", "1300", "4")],
        gi_rows=[_gi("50041", "1", "201", "4", 1)],
    )
    entry = entries[0]
    assert entry.reservation_pr_link_status is ReservationPrLinkStatus.NO_PR_REFERENCE
    assert entry.procurement_issued_quantity == Decimal("0")
    assert entry.direct_store_issued_quantity == Decimal("4")
    assert entry.lifecycle_status is LifecycleStatus.ISSUED


# --- OAR scope (W2.4) --------------------------------------------------


def test_non_oar_material_excluded_by_default() -> None:
    entries = _build(
        reservations=[_reservation("50050", "1", "MAT-POD", "1300", "5")],
        scope_index={("MAT-POD", "1300"): "POD"},
    )
    assert entries == []


def test_include_out_of_scope_returns_non_oar_materials() -> None:
    entries = _build(
        reservations=[_reservation("50051", "1", "MAT-POD", "1300", "5")],
        scope_index={("MAT-POD", "1300"): "POD"},
        include_out_of_scope=True,
    )
    assert len(entries) == 1
    assert entries[0].material_scope is MaterialScope.EXCLUDED


def test_oar_material_included_by_default() -> None:
    entries = _build(
        reservations=[_reservation("50052", "1", "MAT-OAR", "1300", "5")],
        scope_index={("MAT-OAR", "1300"): "ND"},
    )
    assert len(entries) == 1
    assert entries[0].material_scope is MaterialScope.OAR


# --- the lifecycle of a reservation with no PO: what its PR reference says --------
#
# "No PO" is PR_CREATED on a procurement line, which starts from a PR. Here most
# reservations name no PR at all, so PR_CREATED would claim a requisition the
# data does not show.


def test_no_pr_on_the_reservation_is_reserved_not_pr_created() -> None:
    entry = _build(reservations=[_reservation("50020", "1", "MAT1", "1300", "5")])[0]
    assert entry.lifecycle_status is LifecycleStatus.RESERVED


def test_a_pr_the_extract_does_not_hold_is_pr_not_found() -> None:
    entry = _build(
        reservations=[_reservation("50021", "1", "MAT1", "1300", "5", banfn="2000000099", bnfpo="10")],
    )[0]
    assert entry.lifecycle_status is LifecycleStatus.PR_NOT_FOUND


def test_a_pr_several_reservations_name_is_pr_shared() -> None:
    entries = _build(
        reservations=[
            _reservation("50022", "1", "MAT1", "1300", "2", banfn="2000000022", bnfpo="10"),
            _reservation("50023", "1", "MAT1", "1300", "3", banfn="2000000022", bnfpo="10"),
        ],
        prs=[_pr("2000000022", "10", "MAT1", "1300", "5")],
    )
    assert {e.lifecycle_status for e in entries} == {LifecycleStatus.PR_SHARED}


def test_a_linked_pr_with_no_po_yet_is_still_pr_created() -> None:
    entry = _build(
        reservations=[_reservation("50024", "1", "MAT1", "1300", "5", banfn="2000000024", bnfpo="10")],
        prs=[_pr("2000000024", "10", "MAT1", "1300", "5")],
    )[0]
    assert entry.reservation_pr_link_status is ReservationPrLinkStatus.LINKED
    assert entry.lifecycle_status is LifecycleStatus.PR_CREATED


def test_a_deleted_pr_with_no_po_is_pr_deleted() -> None:
    entry = _build(
        reservations=[_reservation("50026", "1", "MAT1", "1300", "5", banfn="2000000026", bnfpo="10")],
        prs=[{**_pr("2000000026", "10", "MAT1", "1300", "5"), "Loekz": "X"}],
    )[0]
    assert entry.reservation_pr_link_status is ReservationPrLinkStatus.PR_DELETED
    assert entry.lifecycle_status is LifecycleStatus.PR_DELETED
    assert entry.po_number is None


def test_a_deleted_pr_a_po_orders_follows_the_po() -> None:
    entry = _build(
        reservations=[_reservation("50027", "1", "MAT1", "1300", "5", banfn="2000000027", bnfpo="10")],
        prs=[{**_pr("2000000027", "10", "MAT1", "1300", "5"), "Loekz": "X"}],
        po_items=[_po("4500000027", "10", "MAT1", "1300", "5", banfn="2000000027", bnfpo="10")],
    )[0]
    assert entry.reservation_pr_link_status is ReservationPrLinkStatus.LINKED
    assert entry.po_number == "4500000027"
    assert entry.lifecycle_status is LifecycleStatus.ORDERED


def test_a_deleted_pr_issued_from_stock_is_still_issued() -> None:
    entry = _build(
        reservations=[_reservation("50028", "1", "MAT1", "1300", "5", banfn="2000000028", bnfpo="10")],
        prs=[{**_pr("2000000028", "10", "MAT1", "1300", "5"), "Loekz": "X"}],
        gi_rows=[_gi("50028", "1", "261", "5", 3)],
    )[0]
    assert entry.lifecycle_status is LifecycleStatus.ISSUED


def test_issued_from_stock_with_no_pr_is_still_issued() -> None:
    entry = _build(
        reservations=[_reservation("50025", "1", "MAT1", "1300", "5")],
        gi_rows=[_gi("50025", "1", "261", "5", 3)],
    )[0]
    assert entry.lifecycle_status is LifecycleStatus.ISSUED


# --- "issued 0" before the movement history held is not a known zero --------------


def test_issued_before_history_only_when_nothing_issued_and_required_earlier() -> None:
    from app.api.i13.reservation_ledger import issued_before_history

    old = _build(reservations=[_reservation("50030", "1", "MAT1", "1300", "5")])[0]
    start = old.requirement_date.replace(year=old.requirement_date.year + 1)
    assert issued_before_history(old, start) is True
    assert issued_before_history(old, None) is False, "unknown history start: claim nothing"
    assert issued_before_history(old, old.requirement_date) is False, "required on the first day held"
    issued = _build(
        reservations=[_reservation("50031", "1", "MAT1", "1300", "5")],
        gi_rows=[_gi("50031", "1", "261", "5", 3)],
    )[0]
    assert issued_before_history(issued, start) is False, "an issue was seen: it is known"


# --- ?lifecycle_status= takes one status or several ------------------------------


def test_lifecycle_filter_reads_one_or_several_statuses() -> None:
    from app.api.i13.reservation_ledger import lifecycle_filter

    assert lifecycle_filter(None) is None
    assert lifecycle_filter(" ") is None
    assert lifecycle_filter("received") == {"RECEIVED"}
    assert lifecycle_filter("ISSUED, partially_issued") == {"ISSUED", "PARTIALLY_ISSUED"}
    assert lifecycle_filter("RESERVED,nonsense") == {"RESERVED"}, "an unknown value is dropped"
    assert lifecycle_filter("nonsense") == frozenset(), "only unknown values: matches nothing"


# --- Requester (RESB-WEMPF) and Created by (RKPF-USNAM), 7 Dec 2026 ------


def test_reservation_carries_the_goods_recipient_as_typed_and_who_created_it() -> None:
    typed = {**_reservation("50101", "1", "MAT1", "1300", "5"), "Wempf": " PLANT FITTER ", "Usnam": "KKUNDERU"}
    blank = {**_reservation("50102", "1", "MAT1", "1300", "5"), "Wempf": "   "}
    missing = _reservation("50103", "1", "MAT1", "1300", "5")
    entries = {e.reservation_number: e for e in _build(reservations=[typed, blank, missing])}
    assert entries["50101"].goods_recipient == "PLANT FITTER"
    assert entries["50101"].created_by == "KKUNDERU"
    assert entries["50102"].goods_recipient is None
    assert entries["50103"].goods_recipient is None
    assert entries["50103"].created_by is None
