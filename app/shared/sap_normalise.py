"""The normalise layer: one view per raw SAP table, in ONE vocabulary.

Why this exists
---------------
The raw layer is filled by two loaders that disagree about everything but the
data:

    app.seed          July XLSX workbooks  -> raw_<table>  business labels
                                                           (``material``, ``plant``),
                                                           keys unpadded, ISO dates
    app.ingest (CSV)  SAP CSV extract      -> raw_<table>  SAP field names
                                                           (``MATNR``, ``WERKS``),
                                                           keys zero-padded,
                                                           ``DD.MM.YYYY`` dates

Initiatives 08 and 13 were written against the first shape. On Azure the CSV
extract has replaced it, so every I13 read failed with ``Invalid column name
'material'`` and I08's views could not be built at all.

``app/seed/manifest.py`` always planned a "normalise" step between the raw layer
and the initiatives (translation map + MATNR padding, "NOT YET BUILT"). This is
it, for the tables I07, I08 and I13 read:

    raw_<table>  --(either vocabulary)-->  n_<table>  --> I07 staging, I08 views, I13 queries

``n_<table>`` exposes the WORKBOOK labels -- the names the existing queries
already use -- so no query logic changes; only ``FROM raw_x`` becomes
``FROM n_x``. Which physical column feeds each label is decided when the view is
built, by looking at the table: the label itself if present (workbook load),
else the first SAP field name that exists (CSV load), else NULL. A column SAP
did not deliver is a visible gap, never an outage.

What each kind of column gets, identically for both sources:

    key   leading zeros stripped   ``0000219937`` -> ``219937`` (the workbook form,
                                   and what every app-side id already uses)
    date  ISO ``YYYY-MM-DD`` text  from ``YYYY-MM-DD``, ``DD.MM.YYYY`` or ``YYYYMMDD``;
                                   SAP's zero date becomes NULL; anything else passes
                                   through unchanged
    num   plain decimal text       from the CSV extract's notation, CSV_NUMBER_FORMAT:
                                   ``us`` drops the grouping commas (``2,490.00`` ->
                                   ``2490.00``, ``1.000`` unchanged); ``german`` drops
                                   the grouping dots and makes the comma the point
                                   (``1.234,5`` -> ``1234.5``, ``0,989`` -> ``0.989``).
                                   SAP's trailing minus moved to the front either way
                                   (``12.000-`` -> ``-12.000``). A workbook column is
                                   already plain and only has its minus moved. Which
                                   rule applies is declared -- by the vocabulary the
                                   column resolved through and by the setting -- never
                                   read off a value: ``1,000`` is one in one notation
                                   and a thousand in the other. The extract's notation
                                   has changed once already (``0,989`` in September
                                   2026, ``1.000`` from 9 October), so measure a
                                   delivery before changing the setting.
    text  as loaded

Workbook data is already in that shape, so for it every transform is a no-op.

Initiative 07 reads this layer too, through its staging adapter
(``app/initiatives/i7/adapters/extract.py``) -- the one I07 module that touches
SAP data. The columns only I07 reads are marked where they are declared. MARC's
MRP fields are the exception: the live CSV MARC does not carry them at all, so
I07 takes them from ``odata_material_plant`` (the OData MaterialPlantSet), which
this layer does not read.

Rebuilding
----------
``rebuild_read_layers()`` runs at application start-up (``app.main``, gated by
``NORMALISE_VIEWS_ON_STARTUP``) and, through ``refresh_after_load()``, after
every CSV or workbook load of a table this layer covers -- both loaders drop
and recreate ``raw_<table>``, and a load can change which vocabulary it is in.
The OData delta loader writes ``odata_<table>``, which nothing here reads.
On SQL Server one process rebuilds at a time, under an application lock
(``rebuild_read_layers``). By hand::

    python -m app.shared.sap_normalise create    # build or rebuild
    python -m app.shared.sap_normalise check     # which label reads which column
    python -m app.shared.sap_normalise drop

Both raw loaders are SQL Server only (``app.seed.sqlserver``), where
``DROP TABLE`` under a view is allowed and ``CREATE OR ALTER VIEW`` re-points
it. On Postgres a view blocks ``DROP TABLE`` of the table it reads, so drop
these (and I08's) first -- ``python -m app.initiatives.i8.views drop`` and
``drop`` here -- and ``create`` again after.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import Engine, inspect, text

from app.core.config import get_settings
from app.core.db import get_engine
from app.core.logging import get_logger

# How a CSV-shaped number column is written (CSV_NUMBER_FORMAT), and the
# workbook's "already plain". See the module docstring, ``num``.
FORMAT_US = "us"
FORMAT_GERMAN = "german"
FORMAT_PLAIN = "plain"
CSV_NUMBER_FORMATS = frozenset({FORMAT_US, FORMAT_GERMAN})

logger = get_logger(__name__)

Kind = Literal["key", "date", "num", "text"]


@dataclass(frozen=True)
class Col:
    """One column of a normalise view."""

    label: str
    """The workbook label -- the name the view exposes and every query uses."""

    sap: tuple[str, ...]
    """SAP field names that can carry it, in preference order (CSV headers)."""

    kind: Kind = "text"


def _c(label: str, *sap: str, kind: Kind = "text") -> Col:
    return Col(label, tuple(sap), kind)


# The mapping. Labels are exactly the ones the I08 and I13 queries read; the SAP
# field for each is the standard DDIC field behind the export's column header.
# Where S/4HANA and ECC name a field differently (MSEG's posting date is
# BUDAT_MKPF on S/4), both are listed and whichever the extract carries wins.
TABLES: dict[str, tuple[Col, ...]] = {
    "marc": (
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("mrp_type", "DISMM"),
        # MRP controller: the I13 OAR rule since 20 Oct 2026 (DISPO = OAR).
        # See app/shared/material_scope/policy.py.
        _c("mrp_controller", "DISPO"),
        _c("planned_deliv_time", "PLIFZ", kind="num"),
        _c("procurement_type", "BESKZ"),
        _c("reorder_point", "MINBE", kind="num"),
        # Read by I07's staging. Some MARC deliveries omit the MRP fields
        # (DISMM, PLIFZ, MINBE, EISBE, MABST); I07 takes those from
        # odata_material_plant when raw_marc lacks them. The CSV delivery
        # verified 2026-10-07 carries all of them, EISBE included.
        _c("safety_stock", "EISBE", kind="num"),
        _c("maximum_stock_level", "MABST", kind="num"),
        _c("df_at_plant_level", "LVORM"),
        # SAP's December 2026 transport (QA 4 Dec). VZI uses the ABC indicator
        # as a criticality code, and TMABC carries its text: A Critical,
        # B Impact, C Normal, I Insurance, K Capital, O Obsolete, D Dormant.
        # A change to it does not move Ersda; the nightly refresh reads MARC
        # whole, so a new value reaches the table within a day.
        _c("abc_indicator", "MAABC"),
        _c("abc_indicator_text", "TMABC"),
        # Plant-specific material status ('01' on QA) and the day it took
        # effect -- '00000000' on every row read so far, so NULL here.
        _c("plant_material_status", "MMSTA"),
        _c("plant_status_valid_from", "MMSTD", kind="date"),
    ),
    "mard": (
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("unrestricted", "LABST", kind="num"),
        _c("in_quality_insp", "INSME", kind="num"),
        _c("blocked", "SPEME", kind="num"),
        _c("returns", "RETME", kind="num"),
        _c("reorder_point", "LMINB", kind="num"),
        _c("created_on", "ERSDA", kind="date"),
        # Read by I07's staging.
        _c("stock_in_transfer", "UMLME", kind="num"),
        _c("restricted_use_stock", "EINME", kind="num"),
    ),
    "mseg": (
        _c("material_document", "MBLNR", kind="key"),
        _c("material_doc_year", "MJAHR"),
        _c("material_doc_item", "ZEILE", kind="key"),
        _c("identification", "LINE_ID", kind="key"),
        _c("movement_type", "BWART"),
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("batch", "CHARG"),
        _c("quantity", "MENGE", kind="num"),
        _c("base_unit_of_measure", "MEINS"),
        _c("order", "AUFNR", kind="key"),
        _c("posting_date", "BUDAT_MKPF", "BUDAT", kind="date"),
        _c("reference", "XBLNR_MKPF", "XBLNR"),
        _c("special_stock", "SOBKZ"),
        _c("supplier", "LIFNR", kind="key"),
        _c("vendor", "LIFNR", kind="key"),
        _c("debit_credit_ind", "SHKZG"),
        _c("currency", "WAERS"),
        _c("purchase_order", "EBELN", kind="key"),
        _c("item", "EBELP", kind="key"),
        _c("delivery_completed", "ELIKZ"),
        _c("text", "SGTXT"),
        _c("goods_recipient", "WEMPF"),
        _c("company_code", "BUKRS"),
        _c("reservation", "RSNUM", kind="key"),
        _c("item_no_stock_transfer_reserv", "RSPOS", kind="key"),
        _c("final_issue", "KZEAR"),
        _c("receiving_plant", "UMWRK"),
        _c("receiving_stor_loc", "UMLGO"),
        _c("consumption", "KZVBR"),
        _c("cost_center", "KOSTL", kind="key"),
        _c("amount_in_lc", "DMBTR", kind="num"),
    ),
    "mkpf": (
        _c("material_document", "MBLNR", kind="key"),
        _c("material_doc_year", "MJAHR"),
        _c("document_date", "BLDAT", kind="date"),
        _c("posting_date", "BUDAT", kind="date"),
        _c("reference", "XBLNR"),
    ),
    "resb": (
        _c("reservation", "RSNUM", kind="key"),
        _c("item_no_stock_transfer_reserv", "RSPOS", kind="key"),
        _c("item_deleted", "XLOEK"),
        _c("final_issue", "KZEAR"),
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("batch", "CHARG"),
        _c("special_stock", "SOBKZ"),
        _c("requirement_date", "BDTER", kind="date"),
        # Created on: RKPF-RSDAT for a manual reservation, the order's creation
        # date for an order component (SAP's October transport). NULL where SAP
        # has neither, or an extract without the column. Read by Non-AI
        # detection's go-live cutoff (app.initiatives.i13.act_runner).
        _c("created_on", "CRDAT", kind="date"),
        # Created by: RKPF-USNAM, the SAP user who keyed the reservation in --
        # the requester the Ledger shows for a Non-AI reservation. Asked of SAP
        # in Dec 2026; NULL until the extract carries it (the view resolves a
        # missing column to NULL, and a raw merge that adds it rebuilds the view).
        _c("created_by", "USNAM"),
        # The same user's name and e-mail, looked up by SAP from USNAM
        # (December 2026 transport; on 87% of QA rows, 4 Dec). The e-mail is
        # SAP's, not Entra's: match a person on proxyAddresses or the local
        # part, not on mail alone (blackmountain.co.za vs vedantaresources.co.za).
        _c("created_by_name", "NAME_TEXT"),
        _c("created_by_email", "SMTP_ADDR"),
        _c("requirement_quantity", "BDMNG", kind="num"),
        _c("base_unit_of_measure", "MEINS"),
        _c("debit_credit_ind", "SHKZG"),
        _c("quantity_withdrawn", "ENMNG", kind="num"),
        _c("value_withdrawn", "ENWRT", kind="num"),
        _c("currency", "WAERS"),
        _c("purchase_requisition", "BANFN", kind="key"),
        _c("item_of_requisition", "BNFPO", kind="key"),
        _c("order", "AUFNR", kind="key"),
        _c("movement_type", "BWART"),
        _c("receiving_plant", "UMWRK"),
        _c("receiving_stor_loc", "UMLGO"),
        _c("item_category", "POSTP"),
        _c("text", "SGTXT"),
        _c("purchasing_document", "EBELN", kind="key"),
        _c("item", "EBELP", kind="key"),
        _c("purchasing_group", "EKGRP"),
        _c("goods_recipient", "WEMPF"),
        _c("material_group", "MATKL"),
        _c("vendor", "LIFNR", kind="key"),
        _c("cost_center", "KOSTL", kind="key"),
    ),
    "ekpo": (
        _c("purchasing_document", "EBELN", kind="key"),
        _c("item", "EBELP", kind="key"),
        _c("deletion_indicator", "LOEKZ"),
        _c("last_changed_on", "AEDAT", kind="date"),
        _c("short_text", "TXZ01"),
        _c("material", "MATNR", kind="key"),
        _c("company_code", "BUKRS"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("material_group", "MATKL"),
        _c("order_quantity", "MENGE", kind="num"),
        _c("net_order_price", "NETPR", kind="num"),
        _c("price_unit", "PEINH", kind="num"),
        _c("delivery_completed", "ELIKZ"),
        _c("item_category", "PSTYP"),
        _c("consumption", "KZVBR"),
        _c("base_unit_of_measure", "MEINS"),
        _c("planned_deliv_time", "PLIFZ", kind="num"),
        _c("special_stock", "SOBKZ"),
        _c("purchase_requisition", "BANFN", kind="key"),
        _c("item_of_requisition", "BNFPO", kind="key"),
        _c("material_type", "MTART"),
        _c("requisitioner", "AFNAM"),
        _c("creation_date", "CREATIONDATE", kind="date"),
    ),
    "ekbe": (
        _c("purchasing_document", "EBELN", kind="key"),
        _c("item", "EBELP", kind="key"),
        _c("material_doc_year", "GJAHR"),
        _c("material_document", "BELNR", kind="key"),
        _c("material_doc_item", "BUZEI", kind="key"),
        _c("po_history_category", "BEWTP"),
        _c("movement_type", "BWART"),
        _c("posting_date", "BUDAT", kind="date"),
        _c("quantity", "MENGE", kind="num"),
        _c("currency", "WAERS"),
        _c("debit_credit_ind", "SHKZG"),
        _c("delivery_completed", "ELIKZ"),
        _c("reference", "XBLNR"),
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("batch", "CHARG"),
        _c("document_date", "BLDAT", kind="date"),
        _c("created_by", "ERNAM"),
    ),
    "eban": (
        _c("purchase_requisition", "BANFN", kind="key"),
        _c("item_of_requisition", "BNFPO", kind="key"),
        _c("deletion_indicator", "LOEKZ"),
        _c("purchasing_group", "EKGRP"),
        _c("created_by", "ERNAM"),
        _c("short_text", "TXZ01"),
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("material_group", "MATKL"),
        _c("quantity_requested", "MENGE", kind="num"),
        _c("requisition_date", "BADAT", kind="date"),
        _c("delivery_date", "LFDAT", kind="date"),
        _c("item_category", "PSTYP"),
        _c("consumption", "KZVBR"),
        _c("purchase_order", "EBELN", kind="key"),
        _c("purchase_order_item", "EBELP", kind="key"),
        _c("reservation", "RSNUM", kind="key"),
        _c("special_stock", "SOBKZ"),
        _c("vendor", "LIFNR", kind="key"),
        _c("currency", "WAERS"),
        _c("planned_deliv_time", "PLIFZ", kind="num"),
        # The department code VZI keys into Requisitioner (``10100``,
        # ``40301``). The assistant's department list read it until 21 Oct
        # 2026; it reads ``n_dept_codes`` now. Text, not a key: it is not
        # padded, and some values are names (``BMW``, ``OAR``).
        _c("requisitioner", "AFNAM"),
        # I08's open repair PRs (27-Oct-2026). BSART is labelled as EKKO labels
        # it -- the same field, the same name. STATU says whether the PR has
        # been turned into anything (on the 15-Oct extract's 12,369 80-series
        # PR lines: B 9,874, N 2,346, A 149). MEINS is the PR's unit; the
        # extract carries it (EA on 12,190 of those lines, then H, SET, MGQ).
        _c("purchasing_doc_type", "BSART"),
        _c("processing_status", "STATU"),
        _c("base_unit_of_measure", "MEINS"),
        # Release (approval) state, December 2026 transport. ERDAT is SAP's
        # "changed on", but a release does not move it (QA 4 Dec: released
        # 3 Dec, ERDAT still 3 Nov); FRGDT is the release date. The release
        # steps (FRGC1-8) stay in the raw table only: that work is parked.
        _c("changed_on", "ERDAT", kind="date"),
        _c("release_indicator", "FRGKZ"),
        _c("release_status", "FRGZU"),
        _c("release_group", "FRGGR"),
        _c("release_strategy", "FRGST"),
        _c("release_date", "FRGDT", kind="date"),
    ),
    "mara": (
        _c("material", "MATNR", kind="key"),
        _c("created_on", "ERSDA", kind="date"),
        _c("created_by", "ERNAM"),
        _c("material_type", "MTART"),
        _c("material_group", "MATKL"),
        _c("base_unit_of_measure", "MEINS"),
        _c("division", "SPART"),
        _c("ext_material_group", "EXTWG"),
        # Not a MARA field; the July MARA export carried it joined in. Over CSV
        # it comes from MAKT instead, so here it is NULL there.
        _c("material_description"),
        # Read by I07's staging.
        _c("x_plant_matl_status", "MSTAE"),
        _c("manufacturer", "MFRNR", kind="key"),
        _c("df_at_client_level", "LVORM"),
    ),
    # Read by I07's staging (unit price) and by I08's v_mbew (the coding
    # screen's New Item Price). The live CSV MBEW does carry VERPR -- an earlier
    # delivery did not, and an MBEW without it still resolves moving_price to
    # NULL, a visible gap rather than a zero. valuation_type and price_unit are
    # I08's: 80-series materials are split-valuated, one row per BWTAR, and
    # VERPR is quoted per PEINH units.
    "mbew": (
        _c("material", "MATNR", kind="key"),
        _c("valuation_area", "BWKEY"),
        _c("moving_price", "VERPR", kind="num"),
        _c("valuation_type", "BWTAR"),
        _c("price_unit", "PEINH", kind="num"),
        # LBKUM: the units valued on the row. I08 can read stock per condition
        # from here instead of MCHB (I8_STOCK_CONDITION_SOURCE=MBEW). Measured
        # 26-Oct-2026: it matches MARD on 717 of 730 stocked 80-series parts,
        # and it also counts units the plant owns but has sent to a vendor.
        _c("total_valuated_stock", "LBKUM", kind="num"),
        # The currency VERPR is stated in. Read by I07's staging so a price travels
        # with the currency SAP gave; an MBEW delivery without WAERS resolves to NULL.
        _c("currency", "WAERS"),
    ),
    # Batch stock. I08 reads it for usable vs damaged stock on 80-series parts
    # (27-Oct-2026): they are not batch-managed, but this SAP keeps one MCHB
    # row per condition in CHARG (NEW, REFURBISHD, DAMAGED), and CLABS matches
    # MARD's unrestricted total on all 730 stocked 80-series parts (26-Oct).
    # Labels follow MARD's for the same meaning. LVORM was blank on every
    # in-scope 80-series row of the 15-Oct extract (3,432 rows).
    "mchb": (
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("batch", "CHARG"),
        _c("unrestricted", "CLABS", kind="num"),
        _c("df_at_batch_level", "LVORM"),
    ),
    "makt": (
        _c("material", "MATNR", kind="key"),
        _c("language_key", "SPRAS"),
        _c("material_description", "MAKTX"),
    ),
    "lfa1": (
        _c("vendor", "LIFNR", kind="key"),
        _c("country", "LAND1"),
        _c("name_1", "NAME1"),
        _c("city", "ORT01"),
    ),
    "ekko": (
        _c("purchasing_document", "EBELN", kind="key"),
        _c("company_code", "BUKRS"),
        _c("purchasing_doc_type", "BSART"),
        _c("deletion_indicator", "LOEKZ"),
        _c("created_on", "AEDAT", kind="date"),
        _c("created_by", "ERNAM"),
        _c("supplier", "LIFNR", kind="key"),
        _c("vendor", "LIFNR", kind="key"),
        _c("purchasing_group", "EKGRP"),
        _c("currency", "WAERS"),
        _c("document_date", "BEDAT", kind="date"),
    ),
    # Read by I07's adoption check (app/initiatives/i7/adapters/change_documents.py).
    # object_value stays text, not key: for a MATERIAL change document it is the
    # MATNR padded to 18 characters, and the caller matches it padded.
    "cdhdr": (
        _c("change_doc_object", "OBJECTCLAS"),
        _c("object_value", "OBJECTID"),
        _c("document_number", "CHANGENR"),
        _c("user_name", "USERNAME"),
        _c("date", "UDATE", kind="date"),
        _c("time", "UTIME"),
        _c("transaction_code", "TCODE"),
        _c("change_type", "CHANGE_IND"),
    ),
    "cdpos": (
        _c("change_doc_object", "OBJECTCLAS"),
        _c("object_value", "OBJECTID"),
        _c("document_number", "CHANGENR"),
        _c("table_name", "TABNAME"),
        _c("table_key", "TABKEY"),
        _c("field_name", "FNAME"),
        _c("change_indicator", "CHNGIND"),
        _c("new_value", "VALUE_NEW"),
        _c("old_value", "VALUE_OLD"),
    ),
    # VZI's department list -- plant, 5-digit code, name -- read by the
    # assistant (app/assistant/departments.py). Two spellings, one table:
    # ``Plant Dept Codes 1.XLSX`` as loaded on Azure on 21 Oct (headers with
    # spaces; ``department_code`` as app.seed would name it), and SAP's
    # DepartmentCodeSet field names (WERKS, DEPT_CODE, DEPT_NAME), which a
    # weekly pull writes when it creates the table and which raw_merge also
    # reads here to find the workbook's columns when it merges into them.
    "dept_codes": (
        _c("plant", "Plant", "WERKS"),
        _c("code", "Department code", "department_code", "DEPT_CODE"),
        _c("name", "Department", "DEPT_NAME"),
    ),
    "eket": (
        _c("purchasing_document", "EBELN", kind="key"),
        _c("item", "EBELP", kind="key"),
        _c("schedule_line", "ETENR", kind="key"),
        _c("delivery_date", "EINDT", kind="date"),
        _c("scheduled_quantity", "MENGE", kind="num"),
        _c("qty_delivered", "WEMNG", kind="num"),
        _c("issued_quantity", "WAMNG", kind="num"),
        _c("purchase_requisition", "BANFN", kind="key"),
        _c("item_of_requisition", "BNFPO", kind="key"),
        _c("reservation", "RSNUM", kind="key"),
        _c("batch", "CHARG"),
    ),
    # --- Reservation requests (December 2026 transport; app/ingest/odata_tables.py)
    #
    # Only OData fills these, so the raw columns are SAP's field names as the
    # merge writes them (``Resreqnr`` -> RESREQNR, ``DeptCode`` -> DEPT_CODE).
    # ZMM_RESREQ: one row per request.
    "zmm_resreq": (
        _c("request", "RESREQNR", kind="key"),
        _c("plant", "WERKS"),
        _c("department_code", "DEPT_CODE"),
        _c("cost_center", "KOSTL", kind="key"),
        _c("movement_type", "BWART"),
        _c("storage_location", "LGORT"),
        _c("goods_recipient", "WEMPF"),
        _c("order", "AUFNR", kind="key"),
        _c("receiving_plant", "UMWRK"),
        _c("receiving_stor_loc", "UMLGO"),
        _c("text", "SGTXT"),
        _c("created_on", "CRDAT", kind="date"),
        _c("created_at", "CRTIM"),
        _c("created_by", "CRNAM"),
        _c("changed_on", "CHDAT", kind="date"),
        _c("changed_at", "CHTIM"),
        _c("changed_by", "CHNAM"),
        _c("flag", "IS_FLAG"),
        _c("manual", "MANUAL"),
        _c("share_reference", "SHARE_REFERENCE"),
    ),
    # ZMM_RESREQ_ITM, with the approvals of ZMM_RESAPPR folded in by SAP: per
    # level a status ('A' approved, 'R' rejected, blank pending), approver,
    # date and time; level B is always empty on DEV and QA. ``reservation`` is
    # the RESB document the request became once approved.
    "zmm_resreq_itm": (
        _c("request", "RESREQNR", kind="key"),
        _c("request_item", "RESREQITM", kind="key"),
        _c("material", "MATNR", kind="key"),
        _c("plant", "WERKS"),
        _c("storage_location", "LGORT"),
        _c("batch", "CHARG"),
        _c("quantity_requested", "QTYREQ", kind="num"),
        _c("unit_requested", "UNITREQ"),
        _c("item_value", "ITEMVAL", kind="num"),
        _c("requirement_date", "REQDAT", kind="date"),
        _c("movement_allowed", "XWAOK"),
        _c("reservation", "RSNUM", kind="key"),
        _c("vendor", "LIFNR", kind="key"),
        _c("text", "SGTXT"),
        _c("deleted", "IS_DELETE"),
        _c("approval_b_status", "APPRBSTAT"),
        _c("approval_b_by", "APPRBNAM"),
        _c("approval_b_on", "APPRBDAT", kind="date"),
        _c("approval_b_at", "APPRBTIM"),
        _c("approval_1_status", "APPR1STAT"),
        _c("approval_1_by", "APPR1NAM"),
        _c("approval_1_on", "APPR1DAT", kind="date"),
        _c("approval_1_at", "APPR1TIM"),
        _c("approval_2_status", "APPR2STAT"),
        _c("approval_2_by", "APPR2NAM"),
        _c("approval_2_on", "APPR2DAT", kind="date"),
        _c("approval_2_at", "APPR2TIM"),
        _c("approval_3_status", "APPR3STAT"),
        _c("approval_3_by", "APPR3NAM"),
        _c("approval_3_on", "APPR3DAT", kind="date"),
        _c("approval_3_at", "APPR3TIM"),
        _c("approval_4_status", "APPR4STAT"),
        _c("approval_4_by", "APPR4NAM"),
        _c("approval_4_on", "APPR4DAT", kind="date"),
        _c("approval_4_at", "APPR4TIM"),
    ),
    # ZMM_RESAPPR: who approves which department's requests, at which level.
    # Cost centre and validity are empty on all 409 QA rows: blank validity
    # means always valid.
    "zmm_resappr": (
        _c("approver", "APPRNAM"),
        _c("approval_level", "APPRLEVEL"),
        _c("department_code", "DEPT_CODE"),
        _c("company_code", "BUKRS"),
        _c("cost_center", "KOSTL", kind="key"),
        _c("valid_from", "VALID_START", kind="date"),
        _c("valid_to", "VALID_END", kind="date"),
    ),
    # T16FD: the name of each release code in a release group -- what the
    # steps of a requisition's release strategy (EBAN FRGC1-8) are called.
    "t16fd": (
        _c("client", "MANDT"),
        _c("language_key", "SPRAS"),
        _c("release_group", "FRGGR"),
        _c("release_code", "FRGCO"),
        _c("description", "FRGCT"),
    ),
    # UserDetailsSet: an SAP user ID and the person behind it, one row per
    # user. The ID is kept exactly as SAP sends it (text, not a stripped key):
    # it is matched against ERNAM / USNAM / CRNAM / APPRxNAM as written. The
    # e-mail is SAP's default address (ADR6); placeholder addresses such as
    # x@blackmountain.co.za are passed through here and treated as "no e-mail"
    # by whoever reads them. SAP spells the field smpt_addr.
    "user_details": (
        _c("user_id", "BNAME"),
        _c("first_name", "NAME_FIRST"),
        _c("last_name", "NAME_LAST"),
        _c("full_name", "NAME_TEXT"),
        _c("email", "SMPT_ADDR"),
    ),
    # DOAApprovalSet: the DOA approver matrix. '*' means any. Location BM is
    # plant 1300, GB is plant 1500. SAP's guidance (8 Dec 2026): use primary
    # approvers only, and take departments from ZMM_RESAPPR, not from here.
    "doa_approval": (
        _c("client", "MANDT"),
        _c("location_code", "LOC_CODE"),
        _c("unit_code", "UNIT_CODE"),
        _c("department", "DEPARTMENT"),
        _c("section_name", "SECTION_NAME"),
        _c("employee_grade", "EMP_GRADE"),
        _c("approver", "APPR_ID"),
        _c("is_primary_user", "IS_PRIMARYUSER"),
        _c("approver_name", "APPR_NAME"),
    ),
}

VIEWS: tuple[str, ...] = tuple(f"n_{table}" for table in TABLES)

# The small sets read whole whose rows SAP stops returning are flagged, never
# deleted (app.ingest.sap_removed.FLAG_ONLY_SETS). Their view carries one more
# column, ``in_sap``: 0 for a flagged row, 1 otherwise. A reader choosing an
# owner, an approver or a department reads ``WHERE in_sap = 1``; a name looked
# up for an old document does not. The labels below are the row's identity
# key, in the set's key order (tests/test_sap_removed_flag.py pins it): the
# view rebuilds the tracking table's ``row_key`` from them.
IN_SAP_KEYS: dict[str, tuple[str, ...]] = {
    "doa_approval": ("location_code", "unit_code", "department", "section_name", "employee_grade", "approver"),
    "zmm_resappr": ("approver", "approval_level", "department_code", "company_code"),
    "user_details": ("user_id",),
    "dept_codes": ("plant", "code"),
    "t16fd": ("client", "language_key", "release_group", "release_code"),
}
IN_SAP = "in_sap"
TRACKING_TABLE = "sap_removed_row"


# --- SQL generation ---------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    """Where one label comes from in one database."""

    label: str
    source: str | None
    """The physical column, or None when neither vocabulary has it."""


def resolve(table: str, present: list[str]) -> list[Resolved]:
    """Pick the physical column for every label, given the table's columns.

    Matching is case-insensitive (SQL Server's CSV tables are upper case,
    Postgres folds unquoted names to lower); the returned name is the column's
    real spelling, so it can be quoted exactly.
    """
    by_lower = {name.lower(): name for name in present}
    resolved: list[Resolved] = []
    for col in TABLES[table]:
        source = by_lower.get(col.label.lower())
        if source is None:
            source = next((by_lower[s.lower()] for s in col.sap if s.lower() in by_lower), None)
        resolved.append(Resolved(col.label, source))
    return resolved


class _Dialect:
    """The handful of expressions that differ between Postgres and SQL Server."""

    def __init__(self, name: str, quote) -> None:
        self.mssql = name == "mssql"
        self.quote = quote
        self.text_type = "nvarchar(4000)" if self.mssql else "text"

    def create_view(self, name: str) -> str:
        return f"CREATE OR ALTER VIEW {name} AS" if self.mssql else f"CREATE VIEW {name} AS"

    def concat(self, *parts: str) -> str:
        return " + ".join(parts) if self.mssql else " || ".join(parts)

    def key(self, c: str) -> str:
        t = f"TRIM({c})"
        if self.mssql:
            return f"SUBSTRING({t}, PATINDEX('%[^0]%', {t} + '.'), 4000)"
        return f"LTRIM({t}, '0')"

    def date(self, c: str) -> str:
        t = f"TRIM({c})"
        iso, dmy, dats = (
            ("'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'", "'[0-9][0-9].[0-9][0-9].[0-9][0-9][0-9][0-9]'",
             "'[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'")
            if self.mssql
            else ("'^[0-9]{4}-[0-9]{2}-[0-9]{2}$'", "'^[0-9]{2}\\.[0-9]{2}\\.[0-9]{4}$'", "'^[0-9]{8}$'")
        )
        match = "LIKE" if self.mssql else "~"
        dash = "'-'"

        def part(start: int, length: int) -> str:
            return f"SUBSTRING({t}, {start}, {length})"

        from_dmy = self.concat(part(7, 4), dash, part(4, 2), dash, part(1, 2))
        from_dats = self.concat(part(1, 4), dash, part(5, 2), dash, part(7, 2))
        return (
            f"CASE WHEN {t} {match} {iso} THEN {t} "
            f"WHEN {t} {match} {dmy} AND {t} <> '00.00.0000' THEN {from_dmy} "
            f"WHEN {t} {match} {dats} AND {t} <> '00000000' THEN {from_dats} "
            f"WHEN {t} IN ('00000000', '00.00.0000') THEN NULL "
            f"ELSE {t} END"
        )

    def norm_key(self, c: str) -> str:
        """``sync_rows.norm_key`` in SQL: trimmed, NULL as '', and an all-digit
        value without its leading zeros ('000' is '0'). Unlike ``key``, a value
        with any non-digit is left as it is -- the tracking table's row_key is
        written that way."""
        if self.mssql:
            t = f"TRIM(COALESCE(CAST({c} AS nvarchar(4000)), ''))"
            digits = f"SUBSTRING({t}, PATINDEX('%[^0]%', {t} + '.'), 4000)"
            return (f"CASE WHEN {t} = '' OR {t} LIKE '%[^0-9]%' THEN {t} "
                    f"ELSE COALESCE(NULLIF({digits}, ''), '0') END")
        t = f"TRIM(COALESCE(CAST({c} AS text), ''))"
        return (f"CASE WHEN {t} = '' OR RTRIM({t}, '0123456789') <> '' THEN {t} "
                f"ELSE COALESCE(NULLIF(LTRIM({t}, '0'), ''), '0') END")

    def num(self, c: str, *, fmt: str = FORMAT_PLAIN) -> str:
        t = f"TRIM({c})"
        if fmt == FORMAT_GERMAN:
            # SAP CSV in German notation: "1.234,5" -> "1234.5". Grouping dots
            # out first, then the decimal comma becomes a point -- the order
            # is what keeps "0,989" from turning into 989.
            t = f"REPLACE(REPLACE({t}, '.', ''), ',', '.')"
        elif fmt == FORMAT_US:
            # SAP CSV in US notation: "2,490.00" -> "2490.00". Only the
            # grouping commas go; the point is already the decimal mark.
            t = f"REPLACE({t}, ',', '')"
        elif fmt != FORMAT_PLAIN:
            raise ValueError(f"unknown number format {fmt!r}; one of {sorted(CSV_NUMBER_FORMATS)}")
        length = "LEN" if self.mssql else "LENGTH"
        moved = self.concat("'-'", f"LEFT({t}, {length}({t}) - 1)")
        return f"CASE WHEN {t} LIKE '%-' THEN {moved} ELSE {t} END"


def _dialect(engine: Engine) -> _Dialect:
    return _Dialect(engine.dialect.name, engine.dialect.identifier_preparer.quote)


def _in_sap(table: str, sources: dict[str, str | None], dialect: _Dialect, tracking: bool) -> str:
    """The ``in_sap`` column of a flag-only table: 0 when the tracking table
    holds the row as flagged. 1 for every row while there is no tracking table
    or a key column cannot be found -- nothing can be flagged then."""
    alias = dialect.quote(IN_SAP)
    columns = [sources.get(label) for label in IN_SAP_KEYS[table]]
    if not tracking or any(c is None for c in columns):
        return f"1 AS {alias}"
    parts: list[str] = []
    for column in columns:
        if parts:
            parts.append("'/'")
        parts.append(dialect.norm_key(dialect.quote(column)))
    key = f"LEFT({dialect.concat(*parts)}, 200)"
    return (
        f"CASE WHEN EXISTS (SELECT 1 FROM {TRACKING_TABLE} f WHERE f.raw_table = 'raw_{table}' "
        f"AND f.status = 'flagged' AND f.row_key = {key}) THEN 0 ELSE 1 END AS {alias}"
    )


def view_sql(
    table: str,
    present: list[str] | None,
    dialect: _Dialect,
    *,
    csv_number_format: str | None = None,
    tracking: bool = False,
) -> str:
    """The CREATE VIEW statement for ``n_<table>``.

    ``present`` is the raw table's columns, or None when the table does not
    exist -- then the view has every label, as NULL, and no rows, so a query
    over an extract SAP never delivered (EKKO, EKET) returns nothing instead of
    failing. ``csv_number_format`` is the extract's notation for a CSV-shaped
    number column (``CSV_NUMBER_FORMAT`` when not given). ``tracking`` says
    the tracking table (sap_removed_row) exists, for the ``in_sap`` column of
    a flag-only table (``IN_SAP_KEYS``).
    """
    if csv_number_format is None:
        csv_number_format = get_settings().csv_number_format
    if csv_number_format not in CSV_NUMBER_FORMATS:
        raise ValueError(
            f"CSV_NUMBER_FORMAT={csv_number_format!r} is not one of {sorted(CSV_NUMBER_FORMATS)}"
        )
    name = f"n_{table}"
    cols = TABLES[table]
    if present is None:
        body = ", ".join(f"CAST(NULL AS {dialect.text_type}) AS {dialect.quote(c.label)}" for c in cols)
        if table in IN_SAP_KEYS:
            body += f", 1 AS {dialect.quote(IN_SAP)}"
        return f"{dialect.create_view(name)} SELECT {body} WHERE 1 = 0"

    kinds = {c.label: c.kind for c in cols}
    select: list[str] = []
    for r in resolve(table, present):
        alias = dialect.quote(r.label)
        if r.source is None:
            select.append(f"CAST(NULL AS {dialect.text_type}) AS {alias}")
            continue
        column = dialect.quote(r.source)
        kind = kinds[r.label]
        # The vocabulary a column resolved through IS the declaration of its
        # number format: the workbook label means the July extract, already
        # plain; a SAP field name means the CSV extract, in the notation
        # CSV_NUMBER_FORMAT declares for this deployment. Never decided by
        # looking at values.
        from_csv = r.source.lower() != r.label.lower()
        expression = {
            "key": dialect.key,
            "date": dialect.date,
            "num": lambda c: dialect.num(c, fmt=csv_number_format if from_csv else FORMAT_PLAIN),
            "text": lambda c: c,
        }[kind](column)
        select.append(f"{expression} AS {alias}")
    if table in IN_SAP_KEYS:
        select.append(_in_sap(table, {r.label: r.source for r in resolve(table, present)}, dialect, tracking))
    return f"{dialect.create_view(name)} SELECT {', '.join(select)} FROM raw_{table}"


# --- DDL --------------------------------------------------------------------


def _present(engine: Engine) -> dict[str, list[str] | None]:
    inspector = inspect(engine)
    existing = {name.lower(): name for name in inspector.get_table_names()}
    columns: dict[str, list[str] | None] = {}
    for table in TABLES:
        real = existing.get(f"raw_{table}")
        columns[table] = [c["name"] for c in inspector.get_columns(real)] if real else None
    return columns


def ensure_views(engine: Engine | None = None, tables: list[str] | None = None) -> list[str]:
    """Build (or rebuild) the normalise views. Returns the view names built.

    On Postgres, ``CREATE OR REPLACE VIEW`` cannot change a view's columns, and
    I08's views read these -- so I08's are dropped first and rebuilt after, by
    the caller (``rebuild_read_layers``). SQL Server's ``CREATE OR ALTER`` has
    neither limit.
    """
    engine = engine or get_engine()
    dialect = _dialect(engine)
    present = _present(engine)
    targets = tables or list(TABLES)
    tracking = any(t in IN_SAP_KEYS for t in targets) and inspect(engine).has_table(TRACKING_TABLE)
    with engine.begin() as connection:
        for table in targets:
            if not dialect.mssql:
                connection.execute(text(f"DROP VIEW IF EXISTS n_{table}"))
            connection.execute(text(view_sql(table, present[table], dialect, tracking=tracking)))
    missing = [t for t in targets if present[t] is None]
    logger.info(
        "normalise: %d views ready%s",
        len(targets),
        f" (no raw table, built empty: {', '.join(missing)})" if missing else "",
    )
    return [f"n_{t}" for t in targets]


def drop_views(engine: Engine | None = None) -> None:
    engine = engine or get_engine()
    with engine.begin() as connection:
        for name in reversed(VIEWS):
            connection.execute(text(f"DROP VIEW IF EXISTS {name}"))


def check(engine: Engine | None = None) -> dict[str, list[Resolved] | None]:
    """Which physical column feeds each label, per table. Touches no DDL."""
    engine = engine or get_engine()
    return {
        table: (resolve(table, cols) if cols is not None else None)
        for table, cols in _present(engine).items()
    }


# --- One rebuild at a time ------------------------------------------------------
#
# Start-up and every load rebuild these views, and nothing used to stop two
# rebuilds running at once: two workers or instances starting together, or a
# restart while the nightly full refresh is loading. Each CREATE OR ALTER VIEW
# then waits on the other's schema locks, and the loser fails with a deadlock
# or a timeout in the log while screens wait behind both. The same
# ``sp_getapplock`` the scheduler and the snapshot builds use, under its own name.
#
# Start-up does not queue: whoever holds the lock is rebuilding the same views
# over the same tables, so start-up leaves it to them. A load does queue: a
# rebuild that began before its table was replaced may have read the old
# columns, so it waits its turn and then rebuilds. If the wait runs out it
# rebuilds anyway -- exactly what happened before the lock existed -- rather
# than leave the views behind the table. A lock that cannot be taken at all
# (database unreachable) never stops a rebuild either.

READ_LAYERS_LOCK_NAME = "spares_ai_read_layers"

#: Seconds between attempts while another process's rebuild holds the lock.
READ_LAYERS_POLL_SECONDS = 5.0

#: The longest a load waits for another rebuild before going ahead without the
#: lock. A rebuild is seconds when the database is quiet; one ran past Azure's
#: 230-second start-up probe on a busy day (app.main), so this is generous.
READ_LAYERS_MAX_WAIT_SECONDS = 900.0


def _read_layers_lock(engine: Engine) -> Any | None:
    """The cross-instance lock, or ``None`` where there is none (not SQL Server)."""
    if engine.dialect.name != "mssql":
        return None
    from app.ingest.scheduler import _Lock

    return _Lock(READ_LAYERS_LOCK_NAME)


def _take_read_layers_lock(
    engine: Engine,
    *,
    wait: bool,
    new_lock: Callable[[Engine], Any | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[bool, Any | None]:
    """``(rebuild, held_lock)``. Never raises.

    ``rebuild`` is False only for a caller that does not ``wait`` and found
    the lock taken. ``held_lock`` is the lock to release afterwards, or
    ``None`` when the rebuild goes ahead without one.
    """
    try:
        lock = (new_lock or _read_layers_lock)(engine)
        if lock is None:
            return True, None
        if lock.acquire():
            return True, lock
        if not wait:
            logger.info("normalise: another process is rebuilding the read layers; leaving it to that one")
            return False, None
        logger.info("normalise: waiting for another process's rebuild of the read layers to finish")
        deadline = monotonic() + READ_LAYERS_MAX_WAIT_SECONDS
        while monotonic() < deadline:
            sleep(READ_LAYERS_POLL_SECONDS)
            if lock.acquire():
                return True, lock
        logger.warning(
            "normalise: the read-layers lock is still held after %.0f s; rebuilding without it",
            READ_LAYERS_MAX_WAIT_SECONDS,
        )
        return True, None
    except Exception:  # noqa: BLE001 -- a missing guard must never stop a rebuild
        logger.warning("normalise: could not use the read-layers lock; rebuilding without it", exc_info=True)
        return True, None


def rebuild_read_layers(
    engine: Engine | None = None, *, raise_errors: bool = False, at_start_up: bool = False
) -> bool:
    """Normalise views, then I08's views on top of them, in dependency order.

    What start-up and every CSV load call. By default never raises: a failure
    here must not take the API down -- the affected reads fail on their own,
    loudly, and ``/api/ready`` reports it. The CLI passes ``raise_errors``.
    Returns whether it succeeded.

    One process at a time, on SQL Server (see "One rebuild at a time" above).
    ``at_start_up`` skips -- and reports success -- when another process is
    already rebuilding; every other caller waits its turn.
    """
    from app.initiatives.i8 import views as i8_views

    engine = engine or get_engine()
    rebuild, lock = _take_read_layers_lock(engine, wait=not at_start_up)
    if not rebuild:
        return True
    try:
        # Postgres cannot rebuild a view another view reads; drop I08's first.
        if engine.dialect.name != "mssql":
            i8_views.drop_views(engine, drop_functions=False)
        ensure_views(engine)
        i8_views.ensure_views(engine)
        return True
    except Exception:
        if raise_errors:
            raise
        logger.exception("normalise: rebuilding the read layers failed")
        return False
    finally:
        if lock is not None:
            with contextlib.suppress(Exception):
                lock.release()


def refresh_after_load(table: str) -> bool:
    """Rebuild the read layers after ``raw_<table>`` was (re)created.

    What the CSV and workbook loaders call on success. A table this layer does
    not cover changes nothing here, so it is a no-op that reports success.
    Never raises: the rows are in, and a view that could not be rebuilt is
    logged loudly and retried by the next load or start-up.
    """
    if table.lower() not in TABLES:
        return True
    return rebuild_read_layers()


def main(argv: list[str] | None = None) -> int:
    """``python -m app.shared.sap_normalise create|check|drop``."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m app.shared.sap_normalise")
    parser.add_argument("command", choices=("create", "check", "drop"))
    arguments = parser.parse_args(argv)

    if arguments.command == "create":
        rebuild_read_layers(raise_errors=True)
        print(f"{len(VIEWS)} normalise views and the I08 views rebuilt.")
        return 0
    if arguments.command == "drop":
        drop_views()
        print(f"{len(VIEWS)} normalise views dropped.")
        return 0

    status = 0
    for table, resolved in check().items():
        if resolved is None:
            print(f"n_{table:<6} raw_{table} does not exist -- view is built empty")
            continue
        gaps = [r.label for r in resolved if r.source is None]
        mapped = ", ".join(f"{r.label}<-{r.source}" for r in resolved if r.source and r.source != r.label)
        vocabulary = "SAP field names" if mapped else "workbook labels"
        print(f"n_{table:<6} {vocabulary}; {len(resolved) - len(gaps)}/{len(resolved)} columns")
        if mapped:
            print(f"         {mapped}")
        if gaps:
            status = 1
            print(f"         NOT DELIVERED (NULL): {', '.join(gaps)}")
    return status


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
