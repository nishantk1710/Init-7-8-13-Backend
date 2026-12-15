"""Which entity set lands in which table.

Unlike the seed's manifest, this one is *derived* rather than written down, and
the difference is not laziness. The July delivery names its files four different
ways, so that mapping genuinely cannot be computed and had to be recorded by
hand. Here the mapping is mechanical -- ``MaterialPlantSet`` becomes
``odata_material_plant`` -- and deriving it means a set added to the discovery
snapshot appears here automatically instead of being silently skipped until
someone notices.

What is written down is only what cannot be derived: which sets can be read
incrementally and how, what SAP demands before it serves a set, and the notes
explaining why.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache

from app.integrations.sap.contract import EntitySet, contract, discovery_dir
from app.integrations.sap.filters import HONOURED, verdict_for
from app.integrations.sap.known_conditions import (
    NON_UNIQUE_DECLARED_KEYS,
    READ_BROKEN_SETS,
)

# Raw tables from the live service. The prefix keeps them apart from the seed's
# ``raw_`` tables, which hold the same SAP data under different column names.
TABLE_PREFIX = "odata_"

# Verified empty in this client during the 08-Sep discovery sweep. Still
# ingested -- an empty table is a fact worth landing, and the day SAP starts
# populating one of these we want the pipeline already pointed at it rather
# than discovering the omission months later.
#
# Empty since 2026-10-07: all three sets that were here now hold rows
# (counts.csv) -- ReservationItemSet 7,088, MaterialValuationSet 2,116,
# MonthlyMovementStatisticSet 1,429.
KNOWN_EMPTY: frozenset[str] = frozenset()

# ``$count`` returns HTTP 400 on these. Not fatal: the client falls back to
# page-until-short-page, so they read fine, it just cannot state a total up
# front and therefore cannot cross-check the row count against one.
#
# Empty since 2026-10-07: $count answers a number on all 21 sets (counts.csv),
# including the four that were here (MaterialValuationSet, ChangeDocHeaderSet,
# ChangeDocItemSet, BatchStockSet).
NO_COUNT: frozenset[str] = frozenset()

# Sets SAP serves without reliable $skip paging, ordered or not. Measured on QA,
# 4 Dec 2026: 60,000 rows of ReservationRequestDetailsSet paged in 5,000s came
# back as 47,864 distinct requests ordered by Resreqnr and 44,064 unordered;
# ReservationRequestItemSet the same (55,000 read, 41,690 distinct). They are
# only ever read in single requests of at most fetch.SINGLE_PAGE_TOP rows, and
# a full one is refused: a delta window in one request, or one request per day
# when it would not fit; children by key, fifty keys to a request; whole only by
# ``--first-load`` (first_load.READ_BY), never by a full pull.
UNPAGEABLE: frozenset[str] = frozenset({"ReservationRequestDetailsSet", "ReservationRequestItemSet"})

# Key fields SAP leaves blank on purpose, where blank is a value to match on.
#
# MBEW's valuation type (BWTAR) is empty for every material valued as a whole
# -- most of them -- and a split-valued material has a row with BWTAR blank
# beside one row per valuation type, so the blank row is a record of its own,
# not a key the extract failed to fill. The merge therefore keeps these rows,
# matches blank to blank (a CSV load writes '', a workbook load NULL), and
# never "repairs" the blank from another row -- contrast EKBE's GJAHR, which
# the CSV leaves blank by mistake (raw_merge._repair_blank_keys). Without
# this, the weekly full pull skipped every unsplit material as "without key".
#
# EINE's plant (WERKS) and S032's storage location (LGORT) are the same kind of
# blank, measured on PRD 2026-11-18 against SAP's own $count: 93,399 info record
# purchasing-org rows carry no plant (the org-level conditions, valid for every
# plant) and 75,033 S032 rows no storage location (the plant-level totals). The
# CSV extract delivered every one of them with the same blank, so they are
# records, not unfilled keys. Before this, the merge skipped each of them as
# "without key": not one new EINE row had reached raw_eine since the 5 Nov CSV
# load (70 missing), 40 new S032 rows were missing, and the 75k plant-level
# S032 rows were never updated by the delta.
BLANK_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "MaterialValuationSet": frozenset({"Bwtar"}),
    "InfoRecordOrgSet": frozenset({"Werks"}),
    "StockMovementStatisticSet": frozenset({"Lgort"}),
}

# Sets SAP refuses to serve without a predicate. A bare read returns HTTP 400 --
# not because the set is empty, but because the service demands one.
#
# Measured, not guessed. From the 16-Sep sweep (discovery/probes.csv):
#
#   ChangeDocItemSet    $top=5                              -> HTTP 400
#   ChangeDocHeaderSet  $filter=Objectclas eq 'MATERIAL'    -> HTTP 200
#
# MATERIAL is the narrowest class that still carries everything these
# initiatives read -- MARA, MARC and MARD changes all sit under it. Deliberately
# NOT narrowed further to Tabname eq 'MARC': that would be a business decision
# about which changes matter, and the raw layer should not be making those.
#
# Consequence worth knowing: these two tables hold MATERIAL-class change
# documents, not every change document in the client. The run manifest records
# the filter so the table's provenance travels with it.
REQUIRED_FILTER: dict[str, str] = {
    "ChangeDocHeaderSet": "Objectclas eq 'MATERIAL'",
    "ChangeDocItemSet": "Objectclas eq 'MATERIAL'",
}


def table_name(entity_set_name: str) -> str:
    """``MaterialPlantSet`` -> ``material_plant``.

    The trailing ``Set`` is noise once the name is a table, and the boundary
    rule handles runs of capitals -- ``POHistorySet`` has to become
    ``po_history`` and not ``p_o_history``.
    """
    stem = re.sub(r"Set$", "", entity_set_name)
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", stem)
    return spaced.lower()


# How a delta field's date is written in a $filter. Measured per field on
# 2026-10-07 (delta_support.csv), NOT read off the declared type: a DATS field
# SAP re-typed to Edm.String takes one of two text shapes, and the wrong one is
# not an error -- on GoodsMovementItemSet `CpudtMkpf ge '20250101'` answers
# HTTP 200 with all 68,618 rows, while `ge '01.01.2025'` answers the 6 that
# match. A datetime literal on a re-typed field is HTTP 400.
LITERAL_DATETIME = "datetime"  # Aedat ge datetime'2026-09-15T00:00:00'
LITERAL_DATS = "dats"          # Cpudt ge '20260915'
LITERAL_DOTTED = "dotted"      # CpudtMkpf ge '15.09.2026'
# A period, not a day: S031 is keyed by month (Spmon, 'yyyymm'). The mark is
# the first day of the newest month read, so the window always re-reads that
# month -- its row is rewritten by every movement until the month closes.
LITERAL_MONTH = "month"        # Spmon ge '202609'
LITERALS = frozenset({LITERAL_DATETIME, LITERAL_DATS, LITERAL_DOTTED, LITERAL_MONTH})

# SAP's "no date" in a DATS field: a row that never moved, never dated.
UNDATED_DATS = "00000000"


@dataclass(frozen=True)
class Delta:
    """How to ask SAP for only what changed.

    Two parts, and a set has one or both:

    **Its own window.** The set carries a date SAP filters on, and that date
    moves whenever a row is created or changed::

        Delta(field="Cpudt", literal=LITERAL_DATS)  ->  Cpudt ge '20260915'

    **Its parents' keys.** Something that changes this set's rows is recorded
    on another set instead, so the parents are read by THEIR windows and this
    set is re-read for every key they hand back::

        Delta(via=("PurchaseOrderItemSet", "POHistorySet"), via_key="Ebeln")

    Both together is the common case in the purchase-order family: EKPO's own
    Aedat moves on every item change, but a goods receipt that marks the item
    delivery-complete moves nothing on EKPO -- it writes an EKBE row. So EKPO
    reads its own window AND every purchase order with new history.

    Which shape a set gets is decided by measurement, and each choice below
    cites what was measured.
    """

    field: str | None = None
    literal: str = LITERAL_DATETIME
    via: tuple[str, ...] = ()
    via_key: str | None = None

    # Evidence, where it does not come from delta_support.csv.
    #
    # The default bar is a HONOURED verdict in that file for this field and
    # this literal shape. A free-text citation rather than a boolean: "someone
    # ticked a box" is not evidence, and the next person needs to know where
    # to look.
    verified: str | None = None

    # Days the set's own window always reaches back, whatever its mark says.
    # For a date a person or an interface can set in the past: a row created
    # today but dated three days ago is behind a mark that has already moved
    # past it, and a window that starts at the mark never sees it. With a
    # look-back the window starts at the earlier of the mark and today less
    # this many days; the overlap is absorbed by the merge, which matches on
    # the key and writes only what changed. Zero (the default) is the mark
    # alone. An explicit --since is taken as given, look-back or not.
    lookback_days: int = 0

    # The set's document number, for rows that carry no date at all. SAP
    # numbers a set's documents from one range, upwards, so a document
    # created since the last cycle has a number near the top of the ones we
    # already hold, whatever its date says. With a number key, the hourly
    # delta also reads every row numbered at or above the highest we hold
    # less DELTA_NUMBER_WINDOW (config; 0 is off) -- see fetch.number_window.
    # Only where ``key ge '<number>'`` was measured honoured on the set.
    number_key: str | None = None

    # Whether ``field eq '00000000'`` -- SAP's "no date" in a DATS field --
    # was measured honoured on this set, so the rows that carry no date of
    # their own can be read on their own. No date window ever returns such a
    # row; the nightly refresh reads them when its list names the set as
    # ``NAME:undated`` (refresh.py). Only for a DATS field: the zero date is
    # that shape's.
    undated: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.via, str):
            # One parent, written the short way.
            object.__setattr__(self, "via", (self.via,))
        if bool(self.via) != (self.via_key is not None):
            raise ValueError("A Delta's via= and via_key= go together: parents need a key to hand over.")
        if self.field is None and not self.via:
            raise ValueError("A Delta needs a field of its own, parents to read through, or both.")
        if self.literal not in LITERALS:
            raise ValueError(f"Unknown literal shape {self.literal!r}; one of {sorted(LITERALS)}.")
        if not isinstance(self.lookback_days, int) or self.lookback_days < 0:
            raise ValueError(f"lookback_days must be a whole number of days, 0 or more; got {self.lookback_days!r}.")
        if self.lookback_days and self.field is None:
            raise ValueError("lookback_days widens a set's own window, so it needs a field= to window on.")
        if self.number_key is not None and (not isinstance(self.number_key, str) or not self.number_key.strip()):
            raise ValueError(f"number_key names the property a set is numbered on; got {self.number_key!r}.")
        if self.number_key is not None and self.field is None:
            raise ValueError("number_key adds to a set's own window, so it needs a field= of its own as well.")
        if self.undated and (self.field is None or self.literal != LITERAL_DATS):
            raise ValueError("undated reads a DATS field= at its zero date, so it needs one, in the dats literal.")

    @property
    def direct(self) -> bool:
        """Whether this set reads a window of its own."""
        return self.field is not None

    @property
    def undated_filter(self) -> str | None:
        """The filter for this set's rows with no date, or None where that
        read was not measured honoured (``undated``)."""
        if not self.undated or self.field is None:
            return None
        return f"{self.field} eq '{UNDATED_DATS}'"

    @property
    def derived(self) -> bool:
        """Whether this set is re-read for keys its parents hand over."""
        return bool(self.via)


# Deltas, declared only where the filter is measured HONOURED against live SAP,
# with the literal shape that was measured. Re-designed 2026-10-07 from three
# measurements against DEV, all through the client (scratch evidence in the
# 2026-10-07 commit message; the filter probes are delta_support.csv):
#
#   1. Every EKPO change and every EKET change on record moves EKPO.Aedat.
#      CDPOS (EINKBELEG) holds 7,605 EKPO updates and 384 EKET updates
#      (MENGE, EINDT, SLFDT, ...); not one is dated after its item's Aedat.
#      EKKO.Aedat does NOT move: it is the creation date (98% equal to Bedat),
#      and 2,786 of 8,724 header changes are dated after it.
#   2. A goods receipt moves nothing on EKPO. 117 of 624 delivery-complete
#      items (ELIKZ) took their last EKBE entry after their Aedat -- the
#      receipt set the flag. Receipts also move EKET.WEMNG.
#   3. Of 75 header changes to the fields EKKO projects (EKGRP 58, WAERS 17),
#      72 sit on a purchase order with an item change on or after them.
#
# Before this, the whole family hung off EKKO.Aedat. That read new purchase
# orders and nothing else: every change to an existing one -- quantity, price,
# deletion flag, delivery date, every goods receipt -- was invisible to the
# delta and waited for the next full CSV pull.
#
# The bar is deliberately higher than the client's own check_filter, which
# blocks properties measured IGNORED or REJECTED and lets an *unprobed* one
# through. That is the right call for an ad-hoc query, where a person is
# watching. It is the wrong one for a pipeline that runs unattended: an
# unprobed filter that turns out to be ignored returns HTTP 200 with the whole
# set, and a "delta" that silently pulls everything is both wrong and slow.
DELTAS: dict[str, Delta] = {
    # EKPO by its own change date (finding 1), plus every purchase order with
    # new history (finding 2).
    "PurchaseOrderItemSet": Delta(field="Aedat", via=("POHistorySet",), via_key="Ebeln"),
    # EKKO by its creation date -- new purchase orders -- plus every purchase
    # order whose items changed (finding 3). A header-only change with no item
    # change (3 of 75 measured) waits for the CSV refresh; reading
    # EINKBELEG change documents to catch those is the next step if it matters.
    # Text-typed since the 2026-10 transport (Edm.String, '20261013'); the
    # datetime literal this used to send is HTTP 400 on QA as of 2026-10-13.
    "PurchaseOrderSet": Delta(
        field="Aedat", literal=LITERAL_DATS, via=("PurchaseOrderItemSet",), via_key="Ebeln"
    ),
    # EKET has no date of its own that means "changed" (Eindt is the delivery
    # date). Its changes ride on EKPO.Aedat (finding 1) and its received
    # quantity on EKBE (finding 2), so it is re-read for both sets of keys.
    "POScheduleLineSet": Delta(via=("PurchaseOrderItemSet", "POHistorySet"), via_key="Ebeln"),
    # EKBE by entry date. History rows are written once and never changed --
    # a reversal is a new row -- so the entry date is a complete increment.
    # Text-typed since 2026-10 ('20260916'); a datetime literal is HTTP 400.
    # Budat would be wrong even if it worked: a posting date can be backdated.
    "POHistorySet": Delta(field="Cpudt", literal=LITERAL_DATS),
    # MKPF by entry date. Budat was IGNORED through September and is HTTP 400
    # since 2026-10-05; Cpudt is honoured, and is the right field anyway --
    # posting dates are backdated, entry dates are not.
    "MaterialDocumentHeaderSet": Delta(field="Cpudt"),
    # MSEG by its header's entry date, which the set now carries itself and
    # filters on -- only in SAP's display shape. Material document lines are
    # never changed after posting, so this is a complete increment, read
    # directly rather than fifty MKPF keys at a time.
    "GoodsMovementItemSet": Delta(field="CpudtMkpf", literal=LITERAL_DOTTED),
    # CDHDR by change date, alongside the Objectclas predicate the set
    # demands (combine() sends both). Text-typed since 2026-10; the datetime
    # literal this used to send is now HTTP 400.
    "ChangeDocHeaderSet": Delta(field="Udate", literal=LITERAL_DATS),
    # EBAN by requisition date: new purchase requisitions. Badat is a DATS
    # SAP exposes as Edm.String(10); 'yyyymmdd' is honoured (impossible value
    # -> 0, a real day -> its rows, measured on QA 2026-10-13), the dotted and
    # ISO shapes are compared as text and the datetime literal is HTTP 400.
    # EBAN exposes no change date, so a release, a deletion flag or the
    # purchase order assigned later do not move Badat and wait for the CSV
    # route -- the same limit EKKO lives with. A requisition SAP posts to
    # /api/events/pr is therefore in raw_eban one cycle later.
    "PurchaseRequisitionSet": Delta(field="Badat", literal=LITERAL_DATS),
    # CDPOS by its header's change date, which SAP joined onto the item set
    # in the 2026-10 transport (Udate/Utime from CDHDR; measured on DEV
    # 2026-10-15: 88 of 88 rows in a window identical to their headers).
    # Alongside the Objectclas predicate, like CDHDR. Until then the only
    # route was `via ChangeDocHeaderSet on Changenr`, and that `or` chain
    # inside parentheses next to the predicate is REJECTED_HTTP_400 on this
    # set (operator_support.csv) -- which is why it reads its own date and
    # not its parent's keys.
    "ChangeDocItemSet": Delta(field="Udate", literal=LITERAL_DATS),
    #
    # --- The sets SAP gave a date in the 2026-10 transport -----------------
    #
    # Every field below was asked for because the set had no date SAP would
    # filter on, and each is measured on DEV (2026-10-15) the same way as the
    # rest: an impossible day answers 0, a real day its rows, a window reads
    # complete and sorted. What each date MEANS is written next to it, because
    # a creation date is not a change date: a set whose only date is "created
    # on" catches new rows and nothing else, and edits to existing rows reach
    # the table through the periodic full extract, not through this.
    #
    # S032: the date of the last goods movement per material/plant/location.
    # Moves on every movement, so this is a true change window. Rows that
    # never moved hold '00000000', which no window returns.
    #
    # They used to stay with the full extract, and no full extract of S032
    # has run since the 5 Nov CSV load. Measured on PRD 2026-12-15, every
    # key compared: SAP holds 75,063 rows with no storage location, ours
    # 75,033; the 30 missing are all plant-level rows created since 18 Nov
    # (29 at plant 1500, 1 at 1820), every one with Letztbew '00000000' and
    # zero stock. 'Letztbew eq '00000000'' is honoured: SAP 74,622 rows, ours
    # 74,592 -- the same 30 -- while an impossible day answers 0. Read by the
    # nightly refresh as StockMovementStatisticSet:undated (refresh.py).
    "StockMovementStatisticSet": Delta(field="Letztbew", literal=LITERAL_DATS, undated=True),
    # S031: keyed by month. The newest month's row is rewritten all month, so
    # the window re-reads from the first day of the newest month seen.
    "MonthlyMovementStatisticSet": Delta(field="Spmon", literal=LITERAL_MONTH),
    # MARA: created on. New materials only.
    "MaterialSet": Delta(field="Ersda", literal=LITERAL_DATS),
    # MAKT and MARC carry MARA's creation date (measured identical for every
    # material sampled), so they catch new materials, not a renamed
    # description or a changed MRP field.
    "MaterialDescriptionSet": Delta(field="Ersda", literal=LITERAL_DATS),
    "MaterialPlantSet": Delta(field="Ersda", literal=LITERAL_DATS),
    # Stock. MARD's and MCHB's dates are creation dates too, and a stock
    # quantity changes with every goods movement without touching them. So
    # both also re-read every material MSEG's window moved: a movement line
    # names its material, and the filter by material returns every plant,
    # location and batch of it -- a superset, merged by key.
    "StorageLocationStockSet": Delta(
        field="Ersda", literal=LITERAL_DATS, via=("GoodsMovementItemSet",), via_key="Matnr"
    ),
    "BatchStockSet": Delta(
        field="Ersda", literal=LITERAL_DATS, via=("GoodsMovementItemSet",), via_key="Matnr"
    ),
    # Info records and vendors: created on. New rows only.
    "InfoRecordSet": Delta(field="Erdat", literal=LITERAL_DATS),
    "InfoRecordOrgSet": Delta(field="Erdat", literal=LITERAL_DATS),
    "VendorSet": Delta(field="Erdat", literal=LITERAL_DATS),
    # RESB: Crdat is the reservation date (RKPF.RSDAT) or, for a component
    # of a maintenance order, the order's creation date -- measured on DEV:
    # 1,247 manual reservations carry Rsdat, 4,880 order reservations carry
    # Erdat, and 961 with neither have no date at all and stay with the full
    # extract. A goods issue against a reservation moves its withdrawn
    # quantity and final-issue flag but not Crdat; the issue is an MSEG line
    # naming the reservation, so every reservation MSEG's window touched is
    # re-read as well. '0000000000' -- no reservation -- is not a key (fetch).
    #
    # Crdat is a BASE date, and it can be set in the past. Measured on PRD
    # 2026-11-18: 19 manual reservations at plant 1300 (one material, created
    # by an interface) carry Crdat 8-10 Nov, yet the 8 Nov delta saw no row
    # dated 8 Nov all day -- they were created days later, behind a mark that
    # had moved on, and closed without a goods movement, so the MSEG route
    # never named them either. Their neighbours with a goods issue arrived;
    # they did not. Fourteen days of look-back re-reads every reservation
    # dated in the last two weeks each cycle (about 1,400 rows on PRD).
    #
    # A reservation with NO date is outside every window. Measured on PRD
    # 2026-12-15, every key compared: SAP 993,308 rows, ours 993,284, the 24
    # missing all plant 1300, Crdat and Rsdat '00000000', open, nothing
    # issued, no MSEG line, created 19 Nov - 11 Dec (motors, shot exploders,
    # a total station, and production reservations for ore and concentrate).
    # The hourly window, the nightly twelve months, the MSEG route and the
    # open-documents re-read (numbers we already hold) all miss them. Their
    # numbers do not: 'Crdat eq '00000000'' answers 0 on PRD, but
    # 'Rsnum ge '0002071394'' answered 2,380 of 993,308 rows -- ours plus
    # exactly the 24. Numbers run about 300 a day; our highest was 2,079,234,
    # and the 10,000 numbers below it held 3,062 rows.
    "ReservationItemSet": Delta(
        field="Crdat", literal=LITERAL_DATS, via=("GoodsMovementItemSet",), via_key="Rsnum",
        lookback_days=14,
        number_key="Rsnum",
    ),
    # Gate pass (ZMM_KPI02_GP_SRV, back in scope 2026-10-16). ZzdeltaDate is
    # SAP's "delta date" on all three: the header's last-changed date when it
    # has been changed and its creation date when not, so a status change
    # (released, returned, cancelled) moves it; an item's is its header's, or
    # its own out date when that is later; a return's is its own in date.
    # Measured on DEV (2026-10-15) and QA (2026-10-16): every header that was
    # ever changed carries the change date. A gate pass with no creation date
    # at all carries '00000000' and stays with the full extract.
    "GatePassHeaderSet": Delta(field="ZzdeltaDate", literal=LITERAL_DATS),
    "GatePassItemSet": Delta(field="ZzdeltaDate", literal=LITERAL_DATS),
    "GatePassReturnSet": Delta(field="ZzdeltaDate", literal=LITERAL_DATS),
    #
    # --- Reservation requests (SAP's December 2026 transport) ----------------
    #
    # ZMM_RESREQ by its creation date (Edm.DateTime; `Crdat ge datetime'...'`
    # honoured on DEV 1 Dec and on QA 4 Dec 2026, 4 of 4 rows on or after the
    # day). A creation date catches new requests only; an approval is written
    # on the ITEMS and moves nothing here (Chdat, the header's change date, is
    # empty on 91% of QA headers). So the window reaches back 30 days -- about
    # 300 requests at QA's 2026 rate -- and the items of every request in it
    # are re-read through it (below). The hand-over memory
    # (fetch.ParentWindowMemory) skips an unchanged header within one window,
    # and the window's start moves every day, so that is one re-read of a
    # month's items a day, not every hour. What keeps approvals current
    # through the day is the open-documents re-read, three times a day, of
    # every request still open whatever its age (open_docs).
    "ReservationRequestDetailsSet": Delta(field="Crdat", lookback_days=30),
    # ZMM_RESREQ_ITM (with ZMM_RESAPPR's approvals folded in) has no filter
    # SAP will honour but its keys: Matnr, Werks, Appr1stat and Reqdat answer
    # HTTP 500 on DEV and QA. Re-read for every request its parent's window
    # names, by Resreqnr (honoured on DEV and QA).
    "ReservationRequestItemSet": Delta(via=("ReservationRequestDetailsSet",), via_key="Resreqnr"),
    #
    # MBEW has no date and is a price table: refreshed whole, weekly, by the
    # scheduler's OData full pull (ODATA_FULL_PULL_SETS). Not a delta.
    # DepartmentCodeSet likewise: a small reference list with no date, read
    # whole weekly into raw_dept_codes (app/ingest/odata_tables.py). So are
    # RequestApprovalSet (the approval matrix, 409 rows on QA) and
    # ReleaseCodeDescriptionSet (release-code names, 495).
}


@dataclass(frozen=True)
class IngestSpec:
    """One entity set and the table it fills."""

    entity_set: EntitySet

    @property
    def name(self) -> str:
        return self.entity_set.name

    @property
    def service(self) -> str:
        return self.entity_set.service

    @property
    def table(self) -> str:
        return table_name(self.entity_set.name)

    @property
    def raw_table(self) -> str:
        return f"{TABLE_PREFIX}{self.table}"

    @property
    def keys(self) -> tuple[str, ...]:
        """The key SAP declares. Indexed after load; what downstream joins on."""
        return self.entity_set.keys

    @property
    def identity_keys(self) -> tuple[str, ...]:
        """The columns that actually address a row uniquely.

        Usually the declared key, but not always: CDPOS declares three columns
        and repeats them once per field changed in the same document. Duplicate
        counting is how a pull proves it lost nothing, so running it against a
        key that is not unique reports duplicates that are not there and a
        correct extract gets refused as corrupt.

        Used for the duplicate check and for the merge join. Indexes still
        follow the declared key -- that is what downstream tables join on, and
        indexing seven columns to serve a uniqueness check nobody queries would
        cost more than it returns.
        """
        return NON_UNIQUE_DECLARED_KEYS.get(self.entity_set.name, self.entity_set.keys)

    @property
    def blank_allowed_keys(self) -> frozenset[str]:
        """Key properties a row may leave blank and still be addressed by
        (``BLANK_ALLOWED_KEYS``). Empty for almost every set."""
        return BLANK_ALLOWED_KEYS.get(self.entity_set.name, frozenset())

    @property
    def expects_rows(self) -> bool:
        return self.entity_set.name not in KNOWN_EMPTY

    @property
    def pageable(self) -> bool:
        """Whether SAP pages this set reliably with ``$skip`` (``UNPAGEABLE``)."""
        return self.entity_set.name not in UNPAGEABLE

    @property
    def countable(self) -> bool:
        return self.entity_set.name not in NO_COUNT

    @property
    def delta(self) -> Delta | None:
        """How to pull incrementally, or None if only a full pull is safe."""
        return DELTAS.get(self.entity_set.name)

    @property
    def required_filter(self) -> str | None:
        """A predicate SAP will not serve this set without."""
        return REQUIRED_FILTER.get(self.entity_set.name)

    @property
    def blocked(self) -> str | None:
        """Why this set cannot be read at all right now, or None.

        A measured fact about SAP, from known_conditions.READ_BROKEN_SETS: a
        set whose every row read is a server error has no delta to run and no
        full pull to fall back to, and a sweep says so instead of trying.
        """
        return READ_BROKEN_SETS.get(self.entity_set.name)

    @property
    def disabled(self) -> bool:
        """Left out of every sweep by INGEST_DISABLED_SETS (Settings).

        A decision, not a measurement: the set may read fine, nothing consumes
        it. Named explicitly (``--set NAME``) it still runs.
        """
        from app.core.config import get_settings

        return self.entity_set.name in get_settings().ingest_disabled_set_list

    @property
    def runnable_delta(self) -> Delta | None:
        """The delta this set can run today, or None.

        Declared and runnable are different things. A parent's keys come from
        the parent's own window, so every parent needs a date SAP filters on;
        one without is no route to an increment, and a sweep that took the
        declaration at face value would read that parent whole and call it an
        increment. And a set SAP cannot serve rows from (``blocked``) has
        nothing to run either, whatever it declares -- nor does a set reading
        through a blocked parent, which has no keys to hand over. A set
        switched off (``disabled``) has no delta to run for the same reason a
        set nothing reads has no reason to be read.
        """
        delta = self.delta
        if delta is None or self.blocked or self.disabled:
            return None
        for parent_name in delta.via:
            parent = spec_for(parent_name)
            if parent.blocked or parent.delta is None or not parent.delta.direct:
                return None
        return delta

    @property
    def why_not_runnable(self) -> str | None:
        """One phrase for a listing: why no increment runs for this set."""
        if self.runnable_delta is not None:
            return None
        if self.blocked:
            return f"blocked: {self.blocked}"
        if self.disabled:
            return "disabled by INGEST_DISABLED_SETS"
        if self.delta is None:
            return "full pull only"
        return f"via {', '.join(self.delta.via)} (no window: full)"


# --- Evidence ----------------------------------------------------------------

DELTA_SUPPORT_FILE = "delta_support.csv"

# What delta_support.csv records for a derived read: the child filtered by a
# chain of `via_key eq 'k1' or via_key eq 'k2' ...`, exactly as fetch builds it.
KEY_CHAIN = "keys"


@lru_cache
def delta_support() -> dict[tuple[str, str, str], str]:
    """(entity set, property, literal shape) -> verdict, from the delta probe.

    The probe (``python -m app.ingest.delta_probe``) is the four-step test the
    impossible-value sweep cannot stand in for: total, an impossible day, one
    real day (a proper subset), and a window whose every row is checked to
    fall inside it. filter_support.csv cannot say which TEXT shape a re-typed
    date takes; this file can, because it sends the literal fetch sends.
    """
    path = discovery_dir() / DELTA_SUPPORT_FILE
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {
            (row["entity_set"], row["property"], row["literal"]): row["verdict"]
            for row in csv.DictReader(handle)
        }


def window_measured(spec: IngestSpec) -> bool:
    """Whether this set's own delta window is measured HONOURED on this system,
    in the literal shape fetch sends (or carries a ``verified`` citation).

    The question the client's filter guard (``filters.check_filter``) cannot
    answer for a delta field: it reads filter_support.csv, whose impossible
    value is a word (``'ZZ~NOPE'``), and a date SAP re-typed to Edm.String can
    answer that with HTTP 500 while serving every well-formed day -- VendorSet's
    Erdat and MaterialDescriptionSet's Ersda did exactly that on DEV and QA
    (4 Dec 2026), both HONOURED in delta_support.csv. Where this says yes, the
    window is read past that guard.
    """
    delta = spec.delta
    if delta is None or not delta.direct:
        return False
    if delta.verified:
        return True
    return delta_support().get((spec.name, delta.field or "", delta.literal)) == HONOURED


def unverified_deltas() -> dict[str, list[str]]:
    """Every declared delta this snapshot does not measure HONOURED: set -> why.

    Two questions per delta. Its own window: is ``field`` honoured in exactly
    the literal shape declared (delta_support.csv)? Its parents: is
    ``via_key`` honoured on this set as an `or` chain (delta_support.csv, or
    a HONOURED impossible-value verdict in filter_support.csv), and does every
    parent have a window of its own to hand keys over from?

    PER SYSTEM. The snapshot is the one captured from the CPI_PATH this
    process talks to (contract.discovery_dir), so a field SAP exposed on DEV
    and has not yet transported to QA is unverified on QA -- and stays left
    out there (``verified_deltas``) until the probe is run against QA and its
    delta_support.csv says HONOURED. That is the point: a filter SAP does not
    know answers HTTP 200 with the whole set.
    """
    measured = delta_support()
    problems: dict[str, list[str]] = {}
    for set_name, delta in DELTAS.items():
        if delta.verified:
            # Proven by a different probe, with the citation recorded. Not a
            # way around the check -- a way to record evidence the probe
            # cannot hold, and the citation is what makes it reviewable.
            continue
        if delta.direct:
            verdict = measured.get((set_name, delta.field or "", delta.literal))
            if verdict != HONOURED:
                problems.setdefault(set_name, []).append(
                    f"{set_name}.{delta.field} as a {delta.literal} literal: "
                    f"{verdict or 'never probed'} (a delta needs {HONOURED} in "
                    f"{DELTA_SUPPORT_FILE}, or a Delta(verified=...) citation)"
                )
        if delta.derived:
            key = delta.via_key or ""
            verdict = measured.get((set_name, key, KEY_CHAIN)) or verdict_for(set_name, key)
            if verdict != HONOURED:
                problems.setdefault(set_name, []).append(
                    f"{set_name}.{key}: {verdict or 'never probed'} "
                    f"(a delta needs {HONOURED}, or a Delta(verified=...) citation)"
                )
            for parent in delta.via:
                parent_delta = DELTAS.get(parent)
                if parent_delta is None or not parent_delta.direct:
                    problems.setdefault(set_name, []).append(
                        f"{set_name} reads through {parent}, which has no window "
                        "of its own to hand keys over from"
                    )
    return problems


def check_delta_filters() -> list[str]:
    """Every declared delta whose filter is not measured HONOURED, as one
    line each. ``unverified_deltas`` flattened; kept for the callers and the
    test that read it as a list."""
    return [problem for problems in unverified_deltas().values() for problem in problems]


def verified_deltas(chosen) -> tuple[list[IngestSpec], dict[str, str]]:
    """Split ``chosen`` into the sets whose delta this snapshot verifies and
    the ones it leaves out, with why.

    The CLI's ``--delta --all`` and the scheduler run the first group and say
    the second out loud, every cycle. Before 2026-10-15 one unverified
    declaration refused the whole cycle; with eleven sets declared on DEV
    ahead of their QA transport, that would have stopped the eight already
    running on QA. A set reading through an unverified parent is left out
    too: its keys would come from a window nobody measured.
    """
    unverified = unverified_deltas()
    runnable: list[IngestSpec] = []
    left_out: dict[str, str] = {}
    for spec in chosen:
        if spec.name in unverified:
            left_out[spec.name] = "; ".join(unverified[spec.name])
            continue
        parents = [p for p in (spec.delta.via if spec.delta else ()) if p in unverified]
        if parents:
            left_out[spec.name] = (
                f"reads through {', '.join(parents)}, whose delta is not verified on this system"
            )
            continue
        runnable.append(spec)
    return runnable, left_out


def specs() -> tuple[IngestSpec, ...]:
    """Every entity set in the discovery snapshot, in a stable order."""
    return tuple(
        IngestSpec(entity_set=es)
        for _, es in sorted(contract().items(), key=lambda item: item[0])
    )


def spec_for(name: str) -> IngestSpec:
    """One spec by entity-set name, case-insensitively.

    Case-insensitive because the set names are CamelCase and nobody types
    ``MaterialPlantSet`` correctly from memory on the first attempt.
    """
    wanted = name.strip().lower()
    for spec in specs():
        if spec.name.lower() == wanted or spec.table == wanted:
            return spec
    known = ", ".join(sorted(s.name for s in specs()))
    raise KeyError(f"Unknown entity set {name!r}. Known sets: {known}")
