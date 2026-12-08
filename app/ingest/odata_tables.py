"""Raw tables no CSV extract fills: the OData set is their only route from SAP.

Every other ``raw_<table>`` is built by the CSV full pull and kept current by
merging OData into it (``csv_tables`` and ``raw_merge``). The sets here have no
CSV table behind them, so an OData read both creates the raw table, the first
time, and keeps it current after that -- by the same merge: matched on the key,
changed rows updated, new rows inserted, nothing deleted and nothing replaced
wholesale. The small reference sets are read whole weekly (``ODATA_FULL_PULL_SETS``);
the large ones are filled once by ``--first-load`` and then kept current by their
delta (``manifest.DELTAS``) and the open-documents re-read (``open_docs``).

A table the merge creates gets bounded key columns and an index over the key
(``raw_merge``), so every later merge seeks rather than scanning the table.

The table name is the one the normalise layer already reads
(``app.shared.sap_normalise.TABLES``), so a pull lands where the screens look.
A table that was loaded another way first -- ``raw_dept_codes`` from VZI's
workbook on 21 Oct 2026 -- is merged into in its own column names: the
normalise mapping lists every spelling a column has had, and the merge uses
it (``raw_merge.resolve``).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OdataTable:
    """One OData set and the raw table it alone fills."""

    entity_set: str

    table: str
    """The normalise layer's name for it: ``raw_<table>`` read through ``n_<table>``."""

    plant_property: str | None = None
    """The set's plant property, when only in-scope plants belong in the table.

    The set answers for every plant of the SAP client; the platform serves two
    (``app.shared.plant_scope``). Rows for the others are left out when merged
    rather than stored and filtered by every reader."""

    first_load: bool = False
    """Too big to read whole inside a scheduled cycle.

    A delta finding an empty table normally pulls the set in full to build
    its baseline (``sweep``). For a set of hundreds of thousands of rows that
    is one read held in memory and one merge transaction, retried every hour
    until it fits -- so these sets wait instead, and say so each cycle, until
    ``python -m app.ingest --first-load --set NAME`` has filled the table in
    blocks (``app.ingest.first_load``)."""

    note: str = ""

    @property
    def raw_table(self) -> str:
        return f"raw_{self.table}"

    @property
    def sap_table(self) -> str:
        """For messages that name the table the way the CSV route does."""
        return self.table.upper()


ODATA_TABLES: tuple[OdataTable, ...] = (
    # VZI's department list -- plant, department code, name -- exposed by SAP
    # on DEV and QA from 22-23 Oct 2026 (ZMM_KPI02_ADD_SRV, key Werks +
    # DeptCode). Until then it came from "Plant Dept Codes 1.XLSX", loaded into
    # raw_dept_codes by hand on 21 Oct; the pull merges into that same table,
    # so the assistant's department list (app/assistant/departments.py) is
    # unchanged in shape and stays current without another upload. QA answers
    # 379 codes across 13 plants, 119 of them at 1300 and 1500 -- exactly the
    # workbook's count.
    OdataTable(
        "DepartmentCodeSet", "dept_codes", plant_property="Werks",
        note="plant department codes; replaces the workbook upload",
    ),
    # --- SAP's December 2026 transport (QA 4 Dec 2026) ----------------------
    #
    # VZI's reservation request flow, the approval matrix behind it, and the
    # release-code names behind a requisition's approval steps. None has a CSV
    # table on our side: DEV's CSV extract of ZMM_RESREQ / ZMM_RESAPPR reaches
    # nonprod's receiver, which is a QA-backed database, and ZMM_RESREQ_ITM
    # never delivered at all (5 attempts, 30 Nov - 1 Dec). OData reads every
    # one of them in full (measured on QA 4 Dec: 230,080 headers and 568,018
    # items read at every depth without an error).
    #
    # ZMM_RESREQ: one row per reservation request (RR10xxxxxx). Werks is
    # honoured as a filter on QA; scope is still applied here, like every set.
    OdataTable(
        "ReservationRequestDetailsSet", "zmm_resreq", plant_property="Werks", first_load=True,
        note="reservation request headers (ZMM_RESREQ)",
    ),
    # ZMM_RESREQ_ITM with the approvals of ZMM_RESAPPR folded in (Appr1..4
    # status, approver, date, time) and the reservation it became (Rsnum).
    # No plant or date filter works on it (HTTP 500), so it is read by the
    # header's request number and scoped by its own Werks here.
    OdataTable(
        "ReservationRequestItemSet", "zmm_resreq_itm", plant_property="Werks", first_load=True,
        note="reservation request items with their approvals (ZMM_RESREQ_ITM)",
    ),
    # The approval matrix: approver, level 1-4, department, company code.
    # No plant on it; 409 rows on QA, read whole weekly.
    OdataTable(
        "RequestApprovalSet", "zmm_resappr",
        note="reservation request approval matrix (ZMM_RESAPPR)",
    ),
    # Release-code names (T16FD): what step BO, AA, SX ... of a requisition's
    # release strategy is called. 495 rows on QA, English only; read whole
    # weekly.
    OdataTable(
        "ReleaseCodeDescriptionSet", "t16fd",
        note="release code descriptions (T16FD)",
    ),
    # --- SAP's second December 2026 transport (QA 8 Dec 2026) ---------------
    #
    # Who a user ID is: SAP joins USR21 -> ADRP (names) -> ADR6 (default
    # e-mail) itself and sends one row per user, keyed on the user ID (BNAME)
    # that ERNAM, USNAM, CRNAM, APPR1-4NAM and APPRNAM all hold. 2,165 users on
    # QA. Some users carry an SAP placeholder address (x@blackmountain.co.za
    # and the like): a reader treats those as no e-mail. Read whole weekly.
    OdataTable(
        "UserDetailsSet", "user_details",
        note="SAP user names and e-mail (USR21 / ADRP / ADR6)",
    ),
    # The DOA approver matrix (ZGNT_VZI_APRDOA): approver by location, unit,
    # department, section and employee grade, with a primary-user flag. No
    # plant: location BM is plant 1300 and GB is 1500 (SAP, 8 Dec 2026).
    # Departments come from ZMM_RESAPPR, not from here. 236 rows on QA; read
    # whole weekly.
    OdataTable(
        "DOAApprovalSet", "doa_approval",
        note="DOA approver matrix (ZGNT_VZI_APRDOA)",
    ),
)

BY_ENTITY_SET: dict[str, OdataTable] = {t.entity_set: t for t in ODATA_TABLES}
