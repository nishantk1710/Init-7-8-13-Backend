"""Reads for "AI on the day". Plain SQL over the ``n_*`` views, read only for
the reservations and materials being sized, never the whole history.

The views convert every row before their WHERE can test it, and prod holds
movements from 2013, so each read goes through the raw table first: the view's
own expressions over only the raw rows whose key is wanted
(:func:`_fetch_prefiltered`, from the AI-savings replay, c5877b3). Same rows,
seconds instead of minutes. Falls back to the plain view read if the raw form
cannot be built.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import bindparam, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.initiatives.i13.movements import ISSUE_TYPES, REVERSAL_OF
from app.initiatives.i13.non_ai_suggestion.asof import PoLine, PoState, StockMove, line_created_on
from app.initiatives.i13.non_ai_suggestion.compute import DayInputs, Line
from app.shared.plant_scope import sql_predicate
from app.shared.sql_lists import fetch_in_chunks

Key = tuple[str, str]

logger = get_logger(__name__)

#: PO goods-receipt movement types: taken from EKBE, so their MSEG lines are
#: skipped when the PO line is loaded.
GR_TYPES = frozenset({"101", "102", "122", "123", "161", "162"})
_ISSUE_AND_REVERSAL = ISSUE_TYPES | {rev for rev, base in REVERSAL_OF.items() if base in ISSUE_TYPES}

_RESB = """
    SELECT reservation, item_no_stock_transfer_reserv, material, plant, requirement_date, created_on,
           requirement_quantity, base_unit_of_measure, item_deleted, debit_credit_ind
    FROM n_resb
    WHERE reservation IN :reservations
"""

_MARD = f"""
    SELECT material, plant, unrestricted
    FROM n_mard
    WHERE material IN :materials AND {sql_predicate("plant")} AND unrestricted <> ''
"""

_MSEG = f"""
    SELECT m.material, m.plant, m.movement_type, m.quantity, m.debit_credit_ind, m.special_stock,
           m.purchase_order, m.item, m.reservation, m.item_no_stock_transfer_reserv, h.posting_date
    FROM n_mseg m
    JOIN n_mkpf h
      ON m.material_document = h.material_document
     AND m.material_doc_year = h.material_doc_year
    WHERE m.material IN :materials AND {sql_predicate("m.plant")} AND h.posting_date <> ''
"""
#: Added when the caller knows the earliest posting date it needs: the view's
#: dates are ISO text, so the comparison is a plain string one on both dialects.
_MSEG_SINCE = " AND h.posting_date >= :since"

_EKPO = f"""
    SELECT p.purchasing_document, p.item, p.material, p.plant, p.order_quantity,
           p.delivery_completed, p.deletion_indicator, p.creation_date,
           p.purchase_requisition, p.item_of_requisition
    FROM n_ekpo p
    WHERE p.material IN :materials AND {sql_predicate("p.plant")} AND p.purchasing_document <> ''
"""

_EBAN = """
    SELECT purchase_requisition, item_of_requisition, requisition_date
    FROM n_eban
    WHERE purchase_requisition IN :prs
"""

#: EKKO is read on its own and matched in Python: joined in SQL, both sides
#: are trimmed keys with no index, and 6,130 EKPO lines took 26 minutes on prod.
_EKKO = """
    SELECT purchasing_document, purchasing_doc_type, created_on
    FROM n_ekko
    WHERE purchasing_document IN :pos
"""

_EKKO_ALL = """
    SELECT purchasing_document, purchasing_doc_type, created_on
    FROM n_ekko
"""

#: The same reads without the number list: ``_fetch_via_ekpo`` limits them
#: on the server to the documents of these materials' EKPO lines, in one query.
_EBAN_ALL = """
    SELECT purchase_requisition, item_of_requisition, requisition_date
    FROM n_eban
"""

_EKBE_ALL = """
    SELECT purchasing_document, item, movement_type, quantity, debit_credit_ind, posting_date
    FROM n_ekbe
    WHERE po_history_category = 'E' AND posting_date <> ''
"""

_EKBE = """
    SELECT purchasing_document, item, movement_type, quantity, debit_credit_ind, posting_date
    FROM n_ekbe
    WHERE po_history_category = 'E' AND posting_date <> '' AND purchasing_document IN :pos
"""


def as_date(raw: Any) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def as_decimal(raw: Any) -> Decimal | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return Decimal(str(raw).strip())
    except InvalidOperation:
        return None


def clean(raw: Any) -> str:
    return "" if raw is None else str(raw).strip()


def signed(quantity: Decimal, shkzg: Any, movement_type: str) -> Decimal:
    """+ into stock (SHKZG S), - out (H). Without SHKZG, from the movement type."""
    flag = clean(shkzg).upper()
    if flag == "S":
        return quantity
    if flag == "H":
        return -quantity
    if movement_type in REVERSAL_OF:
        return -quantity if REVERSAL_OF[movement_type] in GR_TYPES else quantity
    return -quantity if movement_type in ISSUE_TYPES else quantity


# --- which reservations ------------------------------------------------------


def non_ai_keys(db: Session) -> list[Key]:
    """Every reservation item detection has raised a Non-AI (NO_PLAN) exception
    for, open or since resolved: OAR, made since go-live, with no assistant
    plan. The same population as the Non-AI card, without re-deriving it."""
    from app.initiatives.i13.act.domain import ExceptionType
    from app.models.i13_act_exception import ActExceptionRecord

    rows = db.execute(
        select(ActExceptionRecord.reservation_number, ActExceptionRecord.reservation_item).where(
            ActExceptionRecord.exception_type == ExceptionType.NO_PLAN.value,
            ActExceptionRecord.reservation_number.is_not(None),
            ActExceptionRecord.reservation_item.is_not(None),
        )
    ).all()
    return sorted({(clean(r[0]), clean(r[1])) for r in rows if clean(r[0]) and clean(r[1])})


def reservation_lines(db: Session, keys: Iterable[Key]) -> dict[Key, Line]:
    """RESB for these reservation items. Deleted items (XLOEK), receipts and
    zero quantities are left out: there is nothing to size."""
    wanted = set(keys)
    numbers = sorted({number for number, _ in wanted})
    out: dict[Key, Line] = {}
    for r in _fetch_prefiltered(db, _RESB, "resb", "reservation", "reservations", numbers, 10):
        key = (clean(r["reservation"]), clean(r["item_no_stock_transfer_reserv"]))
        if key not in wanted:
            continue
        if clean(r["item_deleted"]).upper() == "X" or clean(r["debit_credit_ind"]).upper() == "S":
            continue
        quantity = as_decimal(r["requirement_quantity"]) or Decimal("0")
        if quantity <= 0:
            continue
        out[key] = Line(
            reservation_number=key[0],
            reservation_item=key[1],
            material=clean(r["material"]),
            plant=clean(r["plant"]),
            created_on=as_date(r["created_on"]),
            requirement_date=as_date(r["requirement_date"]),
            reserved_quantity=quantity,
            unit=clean(r["base_unit_of_measure"]) or None,
        )
    return out


# --- stock, movements and PO lines per material ----------------------------------


def _po_lines(db: Session, materials: list[str]) -> tuple[dict[Key, list[PoLine]], set[Key]]:
    settings = get_settings()
    non_order = settings.i13_non_order_doc_type_set
    respect_closed = settings.i13_open_po_respect_closed
    lines = _fetch_prefiltered(db, _EKPO, "ekpo", "material", "materials", materials, 18)

    prs = sorted({clean(r["purchase_requisition"]) for r in lines if clean(r["purchase_requisition"])})
    requisition_dates: dict[Key, date] = {}
    if prs:
        wanted_prs = set(prs)
        found = _fetch_via_ekpo(db, _EBAN_ALL, "eban", "purchase_requisition", "purchase_requisition", materials)
        if found is None:
            found = _fetch_prefiltered(db, _EBAN, "eban", "purchase_requisition", "prs", prs, 10)
        for r in found:
            if clean(r["purchase_requisition"]) not in wanted_prs:
                continue
            when = as_date(r["requisition_date"])
            if when is not None:
                requisition_dates[(clean(r["purchase_requisition"]), clean(r["item_of_requisition"]))] = when

    pos = sorted({clean(r["purchasing_document"]) for r in lines})
    headers: dict[str, Any] = {}
    if pos:
        wanted_pos = set(pos)
        found = _fetch_via_ekpo(db, _EKKO_ALL, "ekko", "purchasing_document", "purchasing_document", materials)
        if found is None:
            found = _fetch_prefiltered(db, _EKKO, "ekko", "purchasing_document", "pos", pos, 10)
        headers = {clean(r["purchasing_document"]): r for r in found if clean(r["purchasing_document"]) in wanted_pos}
    receipts: dict[Key, list[tuple[date, Decimal]]] = defaultdict(list)
    if pos:
        found = _fetch_via_ekpo(db, _EKBE_ALL, "ekbe", "purchasing_document", "purchasing_document", materials)
        if found is None:
            found = _fetch_prefiltered(db, _EKBE, "ekbe", "purchasing_document", "pos", pos, 10)
        for r in found:
            if clean(r["purchasing_document"]) not in wanted_pos:
                continue
            posted, qty = as_date(r["posting_date"]), as_decimal(r["quantity"])
            if posted is None or qty is None:
                continue
            receipts[(clean(r["purchasing_document"]), clean(r["item"]))].append(
                (posted, signed(qty, r["debit_credit_ind"], clean(r["movement_type"])))
            )

    by_key: dict[Key, list[PoLine]] = defaultdict(list)
    loaded: set[Key] = set()
    for r in lines:
        line = (clean(r["purchasing_document"]), clean(r["item"]))
        loaded.add(line)
        header = headers.get(line[0]) or {}
        ordered = as_decimal(r["order_quantity"])
        state = PoState.OPEN
        # The live rule, po_lines.po_line_state.
        if respect_closed:
            if clean(header.get("purchasing_doc_type")).upper() in non_order or ordered == Decimal("0"):
                state = PoState.NOT_AN_ORDER
            elif clean(r["deletion_indicator"]) or clean(r["delivery_completed"]).upper() == "X":
                state = PoState.CLOSED
        requisition = (clean(r["purchase_requisition"]), clean(r["item_of_requisition"]))
        by_key[(clean(r["material"]), clean(r["plant"]))].append(
            PoLine(
                po_number=line[0],
                po_item=line[1],
                # EKPO-AEDAT is a last-changed date, so it is never used.
                created_on=line_created_on(
                    as_date(r["creation_date"]), as_date(header.get("created_on")), requisition_dates.get(requisition)
                ),
                ordered=ordered or Decimal("0"),
                state=state,
                receipts=receipts.get(line, []),
            )
        )
    return by_key, loaded


def day_inputs(db: Session, keys: set[Key], *, since: date | None = None) -> dict[Key, DayInputs]:
    """Today's stock, the movements, and the PO lines of these (material, plant)s.

    ``since``: read only movements posted on or after it (MSEG has every
    movement ever, and a busy material has years of them). PO lines are never
    limited -- an old order can still be open on the day."""
    materials = sorted({material for material, _ in keys})
    if not materials:
        return {}
    stock: dict[Key, Decimal] = {}
    for r in _fetch_prefiltered(db, _MARD, "mard", "material", "materials", materials, 18):
        key = (clean(r["material"]), clean(r["plant"]))
        stock[key] = stock.get(key, Decimal("0")) + (as_decimal(r["unrestricted"]) or Decimal("0"))

    po_lines, loaded = _po_lines(db, materials)

    moves: dict[Key, list[StockMove]] = defaultdict(list)
    issues: dict[Key, list[dict[str, Any]]] = defaultdict(list)
    mseg = (_MSEG + _MSEG_SINCE, {"since": since.isoformat()}) if since else (_MSEG, None)
    for r in _fetch_prefiltered(db, mseg[0], "mseg", "material", "materials", materials, 18, params=mseg[1]):
        key = (clean(r["material"]), clean(r["plant"]))
        if key not in keys:
            continue
        posted, qty = as_date(r["posting_date"]), as_decimal(r["quantity"])
        if posted is None or qty is None:
            continue
        movement_type = clean(r["movement_type"])
        if movement_type in _ISSUE_AND_REVERSAL:
            issues[key].append({
                "Matnr": key[0], "Werks": key[1], "Bwart": movement_type, "Menge": qty, "BudatMkpf": posted,
                "Rsnum": clean(r["reservation"]), "Rspos": clean(r["item_no_stock_transfer_reserv"]),
            })
        if clean(r["special_stock"]):
            continue  # consignment / project / sales-order stock is not in MARD-LABST
        if movement_type in GR_TYPES and (clean(r["purchase_order"]), clean(r["item"])) in loaded:
            continue  # counted from EKBE
        moves[key].append(StockMove(posted, signed(qty, r["debit_credit_ind"], movement_type), movement_type))

    for key, lines in po_lines.items():
        if key in keys:
            moves[key].extend(StockMove(posted, qty, "EKBE") for line in lines for posted, qty in line.receipts)

    return {
        key: DayInputs(
            current_stock=stock.get(key),
            stock_moves=moves.get(key, []),
            po_lines=po_lines.get(key, []),
            issue_rows=issues.get(key, []),
        )
        for key in keys
    }


# --- the raw prefilter -----------------------------------------------------------

#: Values per prefiltered query: each value goes in up to three times (raw
#: spellings) plus once for the view, and SQL Server takes at most 2,100.
PREFILTER_CHUNK = 400


def _raw_spellings(values: Iterable[str], width: int) -> list[str]:
    """A key as the view shows it (no leading zeros) and as SAP may have
    written it raw: zero-padded to ``width`` (MATNR 18 / 40, EBELN 10)."""
    out: set[str] = set()
    for v in values:
        out.add(v)
        if v.isdigit():
            out.add(v.zfill(width))
            if width == 18:
                out.add(v.zfill(40))
    return sorted(out)


def _raw_parts(db: Session, table: str):
    """``(view body, label -> raw column, quote)`` for ``raw_<table>``, or None."""
    from sqlalchemy import inspect

    from app.shared import sap_normalise as sn

    engine = db.get_bind()
    inspector = inspect(engine)
    real = {n.lower(): n for n in inspector.get_table_names()}.get(f"raw_{table}")
    if real is None:
        return None
    present = [c["name"] for c in inspector.get_columns(real)]
    source = {r.label: r.source for r in sn.resolve(table, present)}
    dialect = sn._dialect(engine)
    view = sn.view_sql(table, present, dialect)
    return view[view.index(" SELECT ") + 1 :], source, dialect.quote


def _view_over_raw(db: Session, table: str, label: str, param: str) -> str | None:
    parts = _raw_parts(db, table)
    if parts is None or parts[1].get(label) is None:
        return None
    body, source, quote = parts
    return f"({body} WHERE LTRIM(RTRIM({quote(source[label])})) IN :{param})"


def _mkpf_for_mseg(db: Session, param: str) -> str | None:
    """``n_mkpf`` for only the documents of the MSEG lines whose raw MATNR is in ``:param``."""
    mkpf, mseg = _raw_parts(db, "mkpf"), _raw_parts(db, "mseg")
    if mkpf is None or mseg is None:
        return None
    (body, mkpf_src, quote), (_, mseg_src, _) = mkpf, mseg
    doc_h, doc_m, matnr = mkpf_src.get("material_document"), mseg_src.get("material_document"), mseg_src.get("material")
    if not (doc_h and doc_m and matnr):
        return None
    return (
        f"({body} WHERE {quote(doc_h)} IN (SELECT {quote(doc_m)} FROM raw_mseg "
        f"WHERE LTRIM(RTRIM({quote(matnr)})) IN :{param}))"
    )


def _restricted_by_ekpo(db: Session, table: str, key_label: str, ekpo_label: str, param: str) -> str | None:
    """``n_<table>`` for only the rows whose ``key_label`` is the ``ekpo_label``
    of an EKPO line whose raw MATNR is in ``:param``. Like ``_mkpf_for_mseg``:
    a list of PO or PR numbers would need one full scan per 400 of them."""
    child, ekpo = _raw_parts(db, table), _raw_parts(db, "ekpo")
    if child is None or ekpo is None:
        return None
    (body, source, quote), (_, ekpo_source, _) = child, ekpo
    key, parent_key, matnr = source.get(key_label), ekpo_source.get(ekpo_label), ekpo_source.get("material")
    if not (key and parent_key and matnr):
        return None
    return (
        f"({body} WHERE {quote(key)} IN (SELECT {quote(parent_key)} FROM raw_ekpo "
        f"WHERE LTRIM(RTRIM({quote(matnr)})) IN :{param}))"
    )


def _fetch_via_ekpo(
    db: Session, sql: str, table: str, key_label: str, ekpo_label: str, materials: list[str]
) -> list[Any] | None:
    """The rows of ``sql`` (over ``n_<table>``, no number list) for the EKPO
    documents of ``materials``: one query per 400 materials. None when the raw
    tables are not there or the read fails -- the caller then reads by number.
    The caller still keeps only the numbers it wants."""
    began = time.monotonic()
    try:
        sub = _restricted_by_ekpo(db, table, key_label, ekpo_label, "raw_materials")
    except Exception as exc:  # noqa: BLE001 -- the read by number still works
        logger.warning("AI on the day: EKPO-limited %s unavailable (%s)", table, exc)
        return None
    if not sub:
        return None
    statement = text(sql.replace(f"FROM n_{table}", f"FROM {sub} n_{table}", 1)).bindparams(
        bindparam("raw_materials", expanding=True)
    )
    rows: list[Any] = []
    try:
        for i in range(0, len(materials), PREFILTER_CHUNK):
            spellings = _raw_spellings(materials[i : i + PREFILTER_CHUNK], 18)
            rows += db.execute(statement, {"raw_materials": spellings}).mappings().all()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        if "1222" in str(exc):
            raise
        logger.warning("AI on the day: EKPO-limited %s read failed (%s); reading by number", table, exc)
        return None
    logger.info("AI on the day: %s %d rows in %.1f s", table.upper(), len(rows), time.monotonic() - began)
    return rows


def _fetch_prefiltered(
    db: Session, sql: str, table: str, label: str, name: str, values: list[str], width: int,
    params: dict[str, Any] | None = None,
) -> list[Any]:
    """``fetch_in_chunks(db, sql, name, values, params)`` through the raw prefilter."""
    if not values:
        return []
    began = time.monotonic()
    try:
        sub = _view_over_raw(db, table, label, f"raw_{name}")
    except Exception as exc:  # noqa: BLE001 -- the plain read still works
        logger.warning("AI on the day: raw prefilter for %s unavailable (%s)", table, exc)
        sub = None
    found = re.search(rf"FROM n_{table}\b(?:\s+(?!WHERE\b|JOIN\b|LEFT\b)(\w+))?", sql) if sub else None
    if found:
        alias = found.group(1) or f"n_{table}"
        fast = sql[: found.start()] + f"FROM {sub} {alias}" + sql[found.end() :]
        if table == "mseg" and "JOIN n_mkpf h" in fast:
            headers = _mkpf_for_mseg(db, f"raw_{name}")
            if headers:
                fast = fast.replace("JOIN n_mkpf h", f"JOIN {headers} h", 1)
        statement = text(fast).bindparams(bindparam(name, expanding=True), bindparam(f"raw_{name}", expanding=True))
        try:
            rows: list[Any] = []
            for i in range(0, len(values), PREFILTER_CHUNK):
                chunk = values[i : i + PREFILTER_CHUNK]
                rows += db.execute(
                    statement, {**(params or {}), name: chunk, f"raw_{name}": _raw_spellings(chunk, width)}
                ).mappings().all()
            logger.info("AI on the day: %s %d rows in %.1f s", table.upper(), len(rows), time.monotonic() - began)
            return rows
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            if "1222" in str(exc):  # a lock timeout is not a reason to read the slow way
                raise
            logger.warning("AI on the day: raw-prefiltered %s read failed (%s); using the view", table, exc)
    rows = fetch_in_chunks(db, sql, name, values, params)
    logger.info("AI on the day: %s %d rows in %.1f s (view)", table.upper(), len(rows), time.monotonic() - began)
    return rows
