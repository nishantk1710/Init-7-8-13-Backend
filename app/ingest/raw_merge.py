"""Merge OData rows into the raw table the CSV full pull created.

    CSV full pull   ->  raw_<table>   the baseline: every column, SAP field names
    OData delta     ->  raw_<table>   the same table, updated in place  (this module)
                    ->  odata_<table> as before; nothing here changes that

WHY THE SAME TABLE

The initiatives read ``raw_<table>`` (through the ``n_<table>`` views). A delta
that lands anywhere else keeps a table fresh that nobody looks at. So the rows
an OData read returns -- an increment since the watermark, or a whole set used
as enrichment -- go into the table the pages read, and the watermark then means
what it says: the pages are current to it.

WHAT MAKES THAT SAFE

The OData row is NARROW and in OData's vocabulary; the raw table is WIDE and in
SAP's. EKPO over OData is 20 properties named ``Ebeln``, ``Aedat``; over CSV it
is 277 columns named ``EBELN``, ``AEDAT``. So:

* Existing rows are UPDATED column by column -- only the columns the OData set
  carries. Deleting and re-inserting would null the other 257. And only the
  rows where one of those values actually differs (compared exactly, so a
  change of letter case counts): a row a read brings back unchanged is left
  as it is, so re-reading a window or a whole set rewrites nothing.
* New rows are INSERTED with those columns filled and the rest NULL, until the
  next full pull fills them. That is the nature of a narrow delta and the
  reason the nightly full refresh exists.
* Rows are matched on the set's identity key, mapped to the table's columns,
  exactly. The incoming batch is reduced to one row per key first, so a chunked
  read that returned a row twice cannot insert it twice, and a second run of
  the same delta updates every row to itself and inserts nothing.
* A fetch marked unstable (duplicate keys measured across chunks) is refused,
  as it is for ``odata_<table>``.

THE VOCABULARY

An OData property maps to the SAP field behind it by name -- ``Ebeln`` is
``EBELN``, ``BudatMkpf`` is ``BUDAT_MKPF`` -- which is the CSV column name. A
table the workbook fallback filled instead carries labels (``purchasing_document``),
and ``app.shared.sap_normalise`` records which label each SAP field feeds, so the
same property resolves there too. Which vocabulary a table is in is read off its
key columns; every other property follows it. A property the table has no column
for at all gets one added (text, nullable) rather than being dropped -- the
``n_<table>`` view falls back to the SAP field name, so it becomes readable at
once.

Values are shaped to the vocabulary too. SAP serialises a DATS as local midnight;
the envelope decodes that to 22:00 UTC the evening before, so the calendar day
is the NEAREST one, not the UTC one. A CSV-shaped table gets ``DD.MM.YYYY``, a
workbook-shaped one ``YYYY-MM-DD``; both are what the normalise view expects.
Booleans become SAP's ``X``/blank. Numbers are written as text, as every raw
column is, exactly as OData sends them: a decimal point, no grouping, a leading
minus (``12.500``, ``-5``, ``0.989``). The normalise view reads a CSV-shaped
number column in the extract's declared notation (``CSV_NUMBER_FORMAT``: us
drops grouping commas, german drops grouping dots and makes the comma the
point), and the plain shape survives both rules unchanged. Until 2026-10-15
this module wrote the German shape (``12,500``, ``5,000-``) to match the
view's then-fixed German rule, while the 9 October delivery was US-shaped
(``803.70``, ``2,490.00``) -- two shapes in every column a delta touched; the
rows written that way were rewritten. A number column -- the view's own
declaration, ``sap_normalise.TABLES`` kind ``num``, never a guess from the
value -- is only trimmed: SAP pads a string-typed amount with spaces
(``'      79.00'``).

WHAT IS REFUSED, AND WHY

* No raw table yet: nothing to merge into. The CSV full pull builds it and sets
  the watermark; a delta before that has no baseline and is skipped, not failed.
  (A set with no CSV route creates its own table instead -- see below.)
* A key column the table lacks: rows cannot be matched, and inserting them
  unmatched is how duplicates start.
* A whole set most of whose rows match nothing in the table. A full pull
  merged into the table built from the same set should find itself there;
  if it does not, the routes spell a key differently and the insert would
  double the table. Rolled back whole.

A KEY THE CSV LEFT BLANK is filled from OData when exactly one incoming row
can be its owner (EKBE's GJAHR, blank on a fifth of the CSV rows), so the row
is updated in place instead of gaining a twin.

A MATERIAL NUMBER is written as the raw tables hold it -- without the leading
zeros OData pads it with (``external_material_number``) -- so an OData row
finds its CSV row instead of landing beside it as a twin.

A KEY SAP LEAVES BLANK ON PURPOSE is different: MBEW's valuation type is
empty for every material valued as a whole. Those rows are kept and matched
blank to blank, never "repaired" (``manifest.BLANK_ALLOWED_KEYS``).

A SET NO CSV EXTRACT CARRIES (``odata_tables``: the department codes, the
reservation requests, the approval matrix, the release-code names) has its
raw table created by its first merge -- key columns bounded and indexed
(``owned_table``) -- holds only in-scope plants where it has a plant, and is
merged into whatever column names a hand load gave it first.

WHAT IT TELLS THE SNAPSHOTS

A merge that changed anything leaves an ``ingestion_run`` row for the raw
table. The I13 snapshot and the I08 register rebuild when those move, and
until 2026-10-07 only a CSV load moved them -- a delta reached the pages the
next day, or at the next restart.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import Column, Engine, MetaData, Table, Unicode, UnicodeText, inspect, text

from app.core.db import get_engine
from app.core.logging import get_logger
from app.core.storage import Storage, get_storage
from app.ingest.csv_tables import CSV_TABLES, CsvTable
from app.ingest.manifest import IngestSpec
from app.ingest.odata_tables import BY_ENTITY_SET as ODATA_TABLES_BY_SET
from app.ingest.odata_tables import OdataTable
from app.seed.sqlserver import quote

logger = get_logger(__name__)

STAGING_SUFFIX = "__odata_stg"

VOCAB_SAP = "sap"            # CSV-shaped: SAP field names, DD.MM.YYYY
VOCAB_WORKBOOK = "workbook"  # seed/fallback-shaped: labels, YYYY-MM-DD

SKIPPED = "skipped"
MERGED = "merged"
REFUSED = "refused"


@dataclass
class MergeResult:
    table: str
    status: str
    # Rows whose values actually differ from what the table held. Not the
    # rows matched: an hourly window re-reads its boundary day, and every
    # re-read row matches without changing anything.
    updated: int = 0
    inserted: int = 0
    matched: int = 0
    keys_repaired: int = 0
    columns_added: list[str] = field(default_factory=list)
    rows_without_key: int = 0
    # Rows for plants the platform does not serve, left out of a table that
    # holds only in-scope plants (odata_tables.OdataTable.plant_property).
    rows_out_of_scope: int = 0
    # The table did not exist and this merge created it: a set no CSV extract
    # carries is created by its own first pull.
    created: bool = False
    vocabulary: str | None = None
    detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in (MERGED, SKIPPED)

    @property
    def changed_anything(self) -> bool:
        return bool(self.updated or self.inserted or self.keys_repaired or self.columns_added or self.created)


# --- Names ------------------------------------------------------------------


def raw_table_for(spec: IngestSpec) -> CsvTable | OdataTable | None:
    """The raw table holding the same data as this OData set, if any.

    The CSV route's table for nearly every set; for a set no CSV extract
    carries, the table its own full pull fills (``odata_tables``).
    """
    for table in CSV_TABLES:
        if table.entity_set == spec.name:
            return table
    return ODATA_TABLES_BY_SET.get(spec.name)


_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def sap_field(odata_property: str) -> str:
    """``Ebeln`` -> ``EBELN``, ``BudatMkpf`` -> ``BUDAT_MKPF``, ``Txz01`` -> ``TXZ01``.

    Gateway names an OData property from the ABAP field by CamelCasing at the
    underscores; this is the inverse, and it is what the CSV header calls the
    same column.
    """
    return _CAMEL_BOUNDARY.sub("_", odata_property).upper()


def _labels_for(table: str, field_name: str) -> list[str]:
    """Workbook labels that this SAP field feeds, from the normalise mapping."""
    from app.shared.sap_normalise import TABLES

    return [col.label for col in TABLES.get(table, ()) if field_name in col.sap]


def _aliases_for(table: str, field_name: str) -> list[str]:
    """Other raw spellings the normalise mapping lists beside this SAP field.

    The column names a table loaded some other way carries for the same data
    -- ``raw_dept_codes`` from VZI's workbook has ``Department code`` where a
    pull would write ``DEPT_CODE``. Used only for tables the OData set alone
    fills (``odata_tables``); a CSV-route table resolves exactly as before.
    """
    from app.shared.sap_normalise import TABLES

    return [name for col in TABLES.get(table, ()) if field_name in col.sap for name in col.sap if name != field_name]


def _is_number(table: str, field_name: str) -> bool:
    """Whether the normalise view reads this SAP field as a number."""
    from app.shared.sap_normalise import TABLES

    return any(col.kind == "num" for col in TABLES.get(table, ()) if field_name in col.sap)


@dataclass(frozen=True)
class Resolved:
    prop: str
    column: str          # the table's column, with the table's spelling
    edm_type: str
    is_key: bool
    added: bool = False
    # The view parses this column as a number, so it is written as OData
    # sent it, trimmed (shape()).
    numeric: bool = False


def resolve(
    spec: IngestSpec, table: str, present: list[str], *, aliases: bool = False
) -> tuple[str | None, list[Resolved], list[str]]:
    """Map each OData property to a column of the raw table.

    Returns ``(vocabulary, resolved, missing_keys)``. The vocabulary is decided
    by the key columns: all of them must resolve, and the names they resolve to
    say whether the table is CSV-shaped or workbook-shaped. Every other
    property prefers that vocabulary and is added under its SAP field name when
    the table has neither spelling.

    ``aliases`` also accepts the other spellings the normalise mapping lists
    for a field (``_aliases_for``), after the SAP name and the label. For the
    tables only an OData set fills, which may have been loaded by hand first.
    """
    by_lower = {c.lower(): c for c in present}
    keys = set(spec.identity_keys)
    types = {p.name: p.type for p in spec.entity_set.properties}

    def find(candidates: list[str]) -> str | None:
        for candidate in candidates:
            hit = by_lower.get(candidate.lower())
            if hit is not None:
                return hit
        return None

    # 1. Keys decide the vocabulary.
    vocabulary: str | None = None
    missing_keys: list[str] = []
    key_hits: dict[str, str] = {}
    for prop in spec.identity_keys:
        sap = sap_field(prop)
        labels = _labels_for(table, sap)
        if (hit := find([sap])) is not None:
            key_hits[prop] = hit
            vocabulary = vocabulary or VOCAB_SAP
        elif (hit := find(labels)) is not None:
            key_hits[prop] = hit
            vocabulary = vocabulary or VOCAB_WORKBOOK
        elif aliases and (hit := find(_aliases_for(table, sap))) is not None:
            key_hits[prop] = hit
            vocabulary = vocabulary or VOCAB_WORKBOOK
        else:
            missing_keys.append(prop)
    if missing_keys:
        return vocabulary, [], missing_keys

    # 2. Everything else follows it.
    resolved: list[Resolved] = []
    for prop in (p.name for p in spec.entity_set.properties):
        sap = sap_field(prop)
        labels = _labels_for(table, sap)
        order = [sap, *labels] if vocabulary == VOCAB_SAP else [*labels, sap]
        if prop in key_hits:
            resolved.append(Resolved(prop, key_hits[prop], types.get(prop, "Edm.String"), True))
            continue
        numeric = _is_number(table, sap)
        hit = find(order)
        if hit is None and aliases:
            hit = find(_aliases_for(table, sap))
        if hit is not None:
            resolved.append(Resolved(prop, hit, types.get(prop, "Edm.String"), False, numeric=numeric))
        else:
            resolved.append(Resolved(prop, sap, types.get(prop, "Edm.String"), False, added=True, numeric=numeric))
    return vocabulary, resolved, []


# --- Values -----------------------------------------------------------------


def _nearest_day(moment: datetime) -> date:
    """SAP serialises a DATS as local midnight; decoded to UTC that is up to a
    few hours either side of the day. Rounding to the nearest midnight gives
    the calendar day back for any zone within twelve hours of UTC."""
    if moment.tzinfo is not None:
        moment = moment.replace(tzinfo=None)
    return (moment + timedelta(hours=12)).date()


# SAP keeps a numeric material number zero-padded to 18 internally and shows it
# without the zeros. OData sends the internal form ('000000000011251001'); the
# CSV extract and the workbooks carry the external one ('11251001'), and so does
# every raw table (measured on nonprod 23 Oct 2026: raw_mara, raw_marc, raw_mbew,
# raw_mard all 10 or 8 characters). Matched one against the other, nothing
# matched -- MBEW's weekly pull refused 0 of 130,368 -- and an hourly increment
# inserted a padded twin beside the CSV row instead of updating it (raw_mard
# held 8 such twins). So a material number is written the way the raw tables
# hold it: an all-digit value without its leading zeros (SAP's MATN1 output),
# anything else -- an alphanumeric material -- unchanged. Nothing downstream
# sees a difference: every n_<table> view reads MATNR as a key and strips the
# zeros anyway. Gate pass's Zzmatnr is left alone until its CSV form is measured.
MATERIAL_NUMBER_PROPERTIES = frozenset({"Matnr"})


def external_material_number(value: str | None) -> str | None:
    """``'000000000011251001'`` -> ``'11251001'``; non-numeric values unchanged."""
    if isinstance(value, str) and value.isdigit():
        return value.lstrip("0") or "0"
    return value


# The opposite case: a purchase requisition number. OData sends it the way
# SAP's ALPHA conversion displays it -- '70' for requisition 0000000070 --
# while the CSV extract, and so every raw table, holds the internal
# zero-padded form. Invisible on the ten-digit numbers PRD issues
# (1000326785 is the same both ways); on QA's 6,211 requisitions numbered
# below 10,000 a whole read inserted a short-keyed twin beside every one of
# them (nonprod, 4 Dec 2026). So an all-digit requisition number is written
# padded to its ten characters, wherever a set carries it -- as the key of
# EBAN, and as the reference on RESB, EKPO and EKET -- and matched that way.
PADDED_NUMBER_PROPERTIES: dict[str, int] = {"Banfn": 10}


def internal_number(value: str | None, width: int) -> str | None:
    """``'70'`` -> ``'0000000070'`` for ``width`` 10; non-numeric values unchanged."""
    if isinstance(value, str) and value.isdigit() and len(value) < width:
        return value.zfill(width)
    return value


def shape(value: Any, edm_type: str, vocabulary: str, *, numeric: bool = False) -> str | None:
    """One OData value as the raw table's text, in the table's vocabulary.

    ``numeric`` says the view reads the column as a number. The value is then
    written as OData sent it -- decimal point, no grouping, leading minus --
    and only trimmed; see the module docstring.
    """
    if value is None:
        return None
    if numeric:
        return format(value, "f") if isinstance(value, Decimal) else str(value).strip()
    # A decoded datetime is a date whatever the contract declares: SAP re-typed
    # several DATS fields to Edm.String in the 2026-10 transport, and a value
    # the envelope had already decoded must not then be written as a timestamp.
    if edm_type in ("Edm.DateTime", "Edm.DateTimeOffset") or isinstance(value, (datetime, date)):
        if isinstance(value, datetime):
            day = _nearest_day(value)
        elif isinstance(value, date):
            day = value
        else:
            raw = str(value).strip()
            if not raw:
                return None
            try:
                day = _nearest_day(datetime.fromisoformat(raw))
            except ValueError:
                return raw  # not a date we understand; kept verbatim, never guessed
        return f"{day:%d.%m.%Y}" if vocabulary == VOCAB_SAP else day.isoformat()
    if edm_type == "Edm.Boolean" or isinstance(value, bool):
        truthy = value is True or str(value).strip().lower() in ("true", "x", "1")
        return "X" if truthy else ""
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


# --- The merge ----------------------------------------------------------------


def _table_exists(engine: Engine, table: str) -> bool:
    return inspect(engine).has_table(table)


def staging_type(raw_type: Any) -> Any:
    """The staging column type for a raw column of type ``raw_type``.

    The raw column's own width where it has one -- the key columns the CSV
    load indexes (``csv_load``, KEY INDEX) -- and unbounded text otherwise,
    which is every column of a table built before that index existed. The
    same type on both sides of the key match is what lets SQL Server seek the
    index rather than read the whole table. ``None`` (no raw column yet) is
    unbounded too.
    """
    length = getattr(raw_type, "length", None)
    return Unicode(length) if isinstance(length, int) and length > 0 else UnicodeText


def owned_table(table: str, columns: list[str], key_columns: list[str]) -> Table:
    """A raw table only an OData set fills, as its first merge creates it.

    Every column unbounded text, as the CSV route builds its tables -- except
    the key: bounded to what an index may hold (``key_column_chars``) and
    indexed in key order, as the CSV load indexes its tables (``csv_load``,
    KEY INDEX). Every later merge matches on that key; unindexed, each one
    reads the whole table, which is how the MCHB merge on nonprod stalled
    (25 Nov 2026). Not unique, for the same reason the CSV load's index is
    not: a key repeated by SAP must not refuse the merge.
    """
    from sqlalchemy import Index

    from app.seed.sqlserver import key_column_chars

    width = key_column_chars(len(key_columns))
    keyed = set(key_columns)
    created = Table(
        table, MetaData(),
        *[Column(c, Unicode(width) if c in keyed else UnicodeText) for c in columns],
    )
    if key_columns:
        Index(f"ix_{table}_key", *[created.c[c] for c in key_columns])
    return created


def _column_type_sql(engine: Engine) -> str:
    return "nvarchar(max)" if engine.dialect.name == "mssql" else "TEXT"


def _add_column_sql(engine: Engine, table: str, column: str) -> str:
    keyword = "ADD" if engine.dialect.name == "mssql" else "ADD COLUMN"
    return f"ALTER TABLE {quote(table)} {keyword} {quote(column)} {_column_type_sql(engine)} NULL"


def _key_match(key_columns: list[str], blankable: frozenset[str], s: str, t: str) -> str:
    """The key equality between two row sources, ``s`` and ``t``.

    A blank-allowed key column (``manifest.BLANK_ALLOWED_KEYS``) matches blank
    to blank: the CSV route writes an empty field as '', a workbook load as
    NULL, and the two must find each other.
    """
    parts = []
    for k in key_columns:
        if k in blankable:
            parts.append(f"COALESCE({s}.{quote(k)}, '') = COALESCE({t}.{quote(k)}, '')")
        else:
            parts.append(f"{s}.{quote(k)} = {t}.{quote(k)}")
    return " AND ".join(parts)


# SQL Server compares text under the column's collation, which here ignores
# letter case: 'Main store' = 'MAIN STORE'. A value SAP re-cased is a change,
# so the comparison that decides what to write uses a binary collation.
EXACT_COLLATION = "Latin1_General_100_BIN2"


def _differs(columns: list[str], s: str, t: str, engine: Engine) -> str:
    """SQL that is true when row ``s`` holds a value row ``t`` does not.

    NULL-safe -- EXCEPT treats two NULLs as equal, where ``<>`` would call them
    unknown -- and exact, under a binary collation on SQL Server (SQLite
    compares binary already).
    """
    collate = f" COLLATE {EXACT_COLLATION}" if engine.dialect.name == "mssql" else ""
    s_cols = ", ".join(f"{s}.{quote(c)}{collate}" for c in columns)
    t_cols = ", ".join(f"{t}.{quote(c)}{collate}" for c in columns)
    return f"EXISTS (SELECT {s_cols} EXCEPT SELECT {t_cols})"


def merge(
    spec: IngestSpec,
    rows: list[dict[str, Any]],
    *,
    engine: Engine | None = None,
    full: bool = False,
    source: str | None = None,
) -> MergeResult:
    """Upsert OData rows into ``raw_<table>``. Never raises; the result says.

    ``full`` says the rows are a whole set rather than a window, which arms
    the guard against a key mismatch (``FULL_MERGE_NEW_ROW_LIMIT``). ``source``
    names the landed file for the audit row a merge that changed something
    leaves in ``ingestion_run``.

    Nothing is replaced or deleted: rows are matched on the key, a matched row
    is written only when one of its values differs, and the rest are new.
    """
    target_spec = raw_table_for(spec)
    if target_spec is None:
        return MergeResult(spec.raw_table, SKIPPED, detail="no raw table holds this set")
    table = target_spec.raw_table
    # A table only this set fills: created by its first pull, and merged into
    # whatever spelling a hand load gave its columns.
    owned = isinstance(target_spec, OdataTable)
    engine = engine or get_engine()

    try:
        exists = _table_exists(engine, table)
        if not exists and not owned:
            return MergeResult(
                table, SKIPPED,
                detail=f"{table} does not exist yet; the CSV full pull creates it "
                       "(python -m app.ingest --csv-pull --csv-load --table "
                       f"{target_spec.sap_table})",
            )
        # A table created here gets the SAP field names -- the vocabulary the
        # CSV route uses, and one the normalise mapping lists.
        raw_columns = inspect(engine).get_columns(table) if exists else []
        raw_types = {c["name"]: c["type"] for c in raw_columns}
        present = (
            [c["name"] for c in raw_columns] if exists
            else [sap_field(p.name) for p in spec.entity_set.properties]
        )
        vocabulary, resolved, missing_keys = resolve(spec, target_spec.table, present, aliases=owned)
        if missing_keys:
            return MergeResult(
                table, REFUSED, vocabulary=vocabulary,
                detail=f"{table} has no column for key(s) {', '.join(missing_keys)}; "
                       "rows cannot be matched, and unmatched inserts are how "
                       "duplicates start",
            )
        assert vocabulary is not None

        out_of_scope = 0
        if owned and target_spec.plant_property:
            from app.shared.plant_scope import is_in_scope

            prop = target_spec.plant_property
            kept = [row for row in rows if is_in_scope(None if row.get(prop) is None else str(row.get(prop)))]
            out_of_scope = len(rows) - len(kept)
            rows = kept

        keys = [r for r in resolved if r.is_key]
        # Key columns where blank is a value (manifest.BLANK_ALLOWED_KEYS):
        # kept, written as '', and matched blank to blank.
        blankable = frozenset(k.column for k in keys if k.prop in spec.blank_allowed_keys)
        by_key: dict[tuple, dict[str, str | None]] = {}
        without_key = 0
        for row in rows:
            values = {
                r.column: shape(row.get(r.prop), r.edm_type, vocabulary, numeric=r.numeric) for r in resolved
            }
            for r in resolved:
                if r.prop in MATERIAL_NUMBER_PROPERTIES:
                    values[r.column] = external_material_number(values[r.column])
                elif r.prop in PADDED_NUMBER_PROPERTIES:
                    values[r.column] = internal_number(values[r.column], PADDED_NUMBER_PROPERTIES[r.prop])
            for column in blankable:
                if _blank(values[column]):
                    values[column] = ""
            if any(values[k.column] in (None, "") for k in keys if k.column not in blankable):
                without_key += 1
                continue
            # Last one wins: a chunked read can hand back the same row twice.
            by_key[tuple(values[k.column] for k in keys)] = values

        if not by_key:
            return MergeResult(table, MERGED, vocabulary=vocabulary, rows_without_key=without_key,
                               rows_out_of_scope=out_of_scope, detail="no rows with a complete key")

        columns = [r.column for r in resolved]
        key_columns = [r.column for r in keys]
        added = [r.column for r in resolved if r.added]
        staging = f"{table}{STAGING_SUFFIX}"
        target = quote(table)
        stage_name = quote(staging)
        match = _key_match(key_columns, blankable, "s", "t")

        with engine.begin() as conn:
            if not exists:
                created = owned_table(table, present, key_columns)
                created.create(conn)
                # Staged at the same widths, so the key match seeks the index.
                raw_types = {c.name: c.type for c in created.columns}
            for column in added:
                conn.execute(text(_add_column_sql(engine, table, column)))

            meta = MetaData()
            stage = Table(staging, meta, *[Column(c, staging_type(raw_types.get(c))) for c in columns])
            stage.drop(conn, checkfirst=True)
            stage.create(conn)
            conn.execute(stage.insert(), list(by_key.values()))

            # 1. Keys the CSV left blank, filled from OData where exactly one
            #    incoming row can be theirs. Before the exact match below, so
            #    a repaired row is then updated in place rather than inserted
            #    a second time beside its blank-keyed twin.
            repaired = _repair_blank_keys(conn, table, key_columns, staging, blankable) if exists else 0

            unmatched = conn.execute(text(
                f"SELECT COUNT(*) FROM {stage_name} s "
                f"WHERE NOT EXISTS (SELECT 1 FROM {target} t WHERE {match})"
            )).scalar() or 0

            # 2. The guard. A whole set merged into a table built from the
            #    same set should find nearly every row already there: the new
            #    ones are only what SAP created since the CSV extract. Most
            #    rows "new" means the two routes spell a key differently, and
            #    inserting them would put every one of those rows in the
            #    table twice. Refused, and rolled back, before anything moves.
            if full and unmatched > _new_row_limit(len(by_key)):
                existing = conn.execute(text(f"SELECT COUNT(*) FROM {target}")).scalar() or 0
                if existing:
                    raise _GuardRefusal(
                        f"{unmatched} of {len(by_key)} incoming row(s) match no row of "
                        f"{table} ({existing} rows) on {', '.join(key_columns)}. A whole "
                        "set should find nearly all of itself already there, so the two "
                        "routes most likely write a key differently -- inserting would "
                        "duplicate those rows. Compare a few keys from both before "
                        "merging; nothing was changed."
                    )

            # 3. Only what actually changes is written. A matched row whose
            #    values all equal the table's is left alone; the rest take the
            #    incoming values. Compared NULL-safely with EXCEPT, and exactly
            #    (``_differs``): a change of letter case is a change. The count
            #    of rows written is also what decides whether the snapshots
            #    over this table rebuild, so a window re-read every hour, or a
            #    weekly re-read of an unchanged set, writes and rebuilds nothing.
            non_key = [c for c in columns if c not in key_columns]
            changed = 0
            if non_key:
                if engine.dialect.name == "mssql":
                    # One join. The portable form below runs one correlated
                    # lookup per column, which SQL Server plans as one join
                    # per column -- twenty-five of them for MSEG.
                    assignments = ", ".join(f"t.{quote(c)} = s.{quote(c)}" for c in non_key)
                    changed = conn.execute(text(
                        f"UPDATE t SET {assignments} FROM {target} t "
                        f"INNER JOIN {stage_name} s ON {match} "
                        f"WHERE {_differs(non_key, 's', 't', engine)}"
                    )).rowcount
                else:
                    on = _key_match(key_columns, blankable, "s", target)
                    assignments = ", ".join(
                        f"{quote(c)} = (SELECT s.{quote(c)} FROM {stage_name} s WHERE {on})"
                        for c in non_key
                    )
                    changed = conn.execute(text(
                        f"UPDATE {target} SET {assignments} "
                        f"WHERE EXISTS (SELECT 1 FROM {stage_name} s WHERE {on} "
                        f"AND {_differs(non_key, 's', target, engine)})"
                    )).rowcount
            matched = len(by_key) - unmatched

            # 4. The rest are new.
            column_list = ", ".join(quote(c) for c in columns)
            inserted = conn.execute(text(
                f"INSERT INTO {target} ({column_list}) "
                f"SELECT {column_list} FROM {stage_name} s "
                f"WHERE NOT EXISTS (SELECT 1 FROM {target} t WHERE {match})"
            )).rowcount
            stage.drop(conn)

        if added or not exists:
            # The n_<table> view resolves columns when it is built; a column
            # -- or a table -- that did not exist then is invisible until it
            # is rebuilt.
            from app.shared import sap_normalise

            sap_normalise.refresh_after_load(target_spec.table)

        result = MergeResult(
            table, MERGED, updated=max(changed, 0), inserted=max(inserted, 0),
            matched=max(matched, 0), keys_repaired=repaired,
            columns_added=added, rows_without_key=without_key, rows_out_of_scope=out_of_scope,
            created=not exists, vocabulary=vocabulary,
        )
        logger.info(
            "%s: %d row(s) changed (%d matched), %d inserted into %s (%s vocabulary%s%s%s%s%s)",
            spec.name, result.updated, result.matched, result.inserted, table, vocabulary,
            "; table created by this pull" if result.created else "",
            f"; {repaired} blank key(s) filled from OData" if repaired else "",
            f"; added {', '.join(added)}" if added else "",
            f"; {without_key} row(s) without a key skipped" if without_key else "",
            f"; {out_of_scope} row(s) for out-of-scope plants left out" if out_of_scope else "",
        )
        if result.changed_anything:
            _record_merge(engine, table, source or f"odata:{spec.name}")
        return result
    except _GuardRefusal as exc:
        logger.error("%s: merge into %s refused -- %s", spec.name, table, exc)
        _drop_staging(engine, f"{table}{STAGING_SUFFIX}", f"{table}{LOOSE_SUFFIX}")
        return MergeResult(table, REFUSED, detail=str(exc))
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        logger.error("%s: merge into %s failed -- %s", spec.name, table, detail)
        _drop_staging(engine, f"{table}{STAGING_SUFFIX}", f"{table}{LOOSE_SUFFIX}")
        return MergeResult(table, REFUSED, detail=detail)


def _drop_staging(engine: Engine, *tables: str) -> None:
    """Remove the scratch tables a failed merge may have left. Best effort.

    The rollback removes them on SQL Server, where DDL is transactional; not
    every driver does, and a stale staging table would be reused as-is by
    nothing but would sit in the schema looking like data.
    """
    for name in tables:
        try:
            with engine.begin() as conn:
                Table(name, MetaData()).drop(conn, checkfirst=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not drop %s after a failed merge (%s)", name, exc)


class _GuardRefusal(Exception):
    """A merge refused on evidence, rolled back with everything before it."""


# A whole-set merge may bring this many rows the table does not have yet --
# whatever SAP created between the CSV extract and the OData read -- before
# the guard calls it a key mismatch. Absolute for small sets, relative for
# large ones: 50 rows, or 2% of the set.
FULL_MERGE_NEW_ROW_LIMIT = 50
FULL_MERGE_NEW_ROW_SHARE = 0.02


def _new_row_limit(incoming: int) -> int:
    return max(FULL_MERGE_NEW_ROW_LIMIT, int(incoming * FULL_MERGE_NEW_ROW_SHARE))


def _blank(value: Any) -> bool:
    return value is None or str(value).strip() == ""


LOOSE_SUFFIX = "__odata_loose"


def _repair_blank_keys(
    conn, table: str, key_columns: list[str], staging: str, blankable: frozenset[str] = frozenset()
) -> int:
    """Fill key columns the CSV left blank, from the OData row that is theirs.

    ``blankable`` names key columns where blank is a real value
    (``manifest.BLANK_ALLOWED_KEYS``, MBEW's BWTAR): never repaired, and
    matched blank to blank like everywhere else in the merge.

    Measured 2026-10-06: EKBE's CSV extract leaves GJAHR -- one of its seven
    key fields -- blank on 20% of rows, while OData fills it. Matched exactly,
    every such receipt looks new, and the merge inserts it a second time
    beside its blank-keyed twin. I13 would count those goods receipts twice.

    A blank-keyed row is repaired only when it is unambiguous both ways: one
    incoming row agrees with it on every key field it does have, and that
    incoming row agrees with no other blank-keyed row. Anything else is left
    alone -- an unrepaired row costs a duplicate the next CSV load removes; a
    wrong repair would graft one receipt's year onto another.

    The candidates are found in SQL, from the staging table: the incoming keys
    the table does not hold exactly ("loose"), then only the blank-keyed rows
    that agree with one of those on every field they do have. Until 2026-10-13
    this read every key of the table into the process -- 3.66 million rows,
    seven columns, for EKBE, on every increment -- which on the App Service
    is the memory the worker does not have. What comes back now is bounded
    by the increment, and the decision on it is unchanged.
    """
    repairable = [k for k in key_columns if k not in blankable]
    if not repairable:
        return 0
    target = quote(table)
    stage = quote(staging)
    loose_name = f"{table}{LOOSE_SUFFIX}"
    loose_table = quote(loose_name)
    exact = _key_match(key_columns, blankable, "t", "s")
    s_keys = ", ".join(f"s.{quote(k)}" for k in key_columns)
    t_keys = ", ".join(f"t.{quote(k)}" for k in key_columns)
    key_list = ", ".join(quote(k) for k in key_columns)

    # 1. Incoming keys the table does not hold exactly.
    loose_rows = conn.execute(text(
        f"SELECT DISTINCT {s_keys} FROM {stage} s "
        f"WHERE NOT EXISTS (SELECT 1 FROM {target} t WHERE {exact})"
    )).fetchall()
    loose = [tuple(row) for row in loose_rows]
    if not loose:
        return 0

    # 2. Blank-keyed rows that agree with one of them on every key field they
    #    do have. Through a scratch table of the loose keys, so the comparison
    #    runs in the database rather than over every row in the process.
    scratch = Table(loose_name, MetaData(), *[Column(c, UnicodeText) for c in key_columns])
    scratch.drop(conn, checkfirst=True)
    scratch.create(conn)
    conn.execute(scratch.insert(), [dict(zip(key_columns, key)) for key in loose])
    blanks_sql = " OR ".join(f"t.{quote(k)} IS NULL OR t.{quote(k)} = ''" for k in repairable)
    agree = " AND ".join(
        f"COALESCE(t.{quote(k)}, '') = COALESCE(l.{quote(k)}, '')" if k in blankable
        else f"(t.{quote(k)} = l.{quote(k)} OR t.{quote(k)} IS NULL OR t.{quote(k)} = '')"
        for k in key_columns
    )
    try:
        blank_rows = conn.execute(text(
            f"SELECT {t_keys} FROM {target} t WHERE ({blanks_sql}) "
            f"AND EXISTS (SELECT 1 FROM {loose_table} l WHERE {agree})"
        )).fetchall()
    finally:
        scratch.drop(conn)
    if not blank_rows:
        return 0

    def settled(row) -> tuple:
        # A blank-allowed column's blank is a value: '' whether stored as ''
        # or NULL, so it compares like any other known field.
        return tuple("" if key_columns[i] in blankable and _blank(v) else v for i, v in enumerate(row))

    loose = [settled(key) for key in loose]

    # Two blank-keyed rows identical on every key field cannot be told apart
    # by an UPDATE; repairing them would give both the same key.
    copies: dict[tuple, int] = {}
    for row in blank_rows:
        copies[settled(row)] = copies.get(settled(row), 0) + 1

    # Index the unmatched incoming keys by each blank pattern's known fields.
    by_pattern: dict[tuple[int, ...], dict[tuple, list[tuple]]] = {}
    candidates: dict[tuple, list[tuple]] = {}
    for row in copies:
        known = tuple(i for i, value in enumerate(row) if not _blank(value) or key_columns[i] in blankable)
        index = by_pattern.get(known)
        if index is None:
            index = {}
            for key in loose:
                index.setdefault(tuple(key[i] for i in known), []).append(key)
            by_pattern[known] = index
        candidates[row] = index.get(tuple(row[i] for i in known), [])

    claimed: dict[tuple, int] = {}
    for row, found in candidates.items():
        for key in found:
            claimed[key] = claimed.get(key, 0) + copies[row]

    repairs = []
    for row, found in candidates.items():
        if copies[row] == 1 and len(found) == 1 and claimed[found[0]] == 1:
            repairs.append((row, found[0]))
    if not repairs:
        return 0

    repaired = 0
    for row, key in repairs:
        sets, wheres, params = [], [], {}
        for i, column in enumerate(key_columns):
            if column in blankable:
                wheres.append(f"COALESCE({quote(column)}, '') = :w{i}")
                params[f"w{i}"] = row[i]
            elif _blank(row[i]):
                sets.append(f"{quote(column)} = :v{i}")
                wheres.append(f"({quote(column)} IS NULL OR {quote(column)} = '')")
                params[f"v{i}"] = key[i]
            else:
                wheres.append(f"{quote(column)} = :w{i}")
                params[f"w{i}"] = row[i]
        repaired += conn.execute(
            text(f"UPDATE {quote(table)} SET {', '.join(sets)} WHERE {' AND '.join(wheres)}"),
            params,
        ).rowcount
    logger.warning(
        "%s: %d row(s) had blank key field(s) in the CSV extract and took them "
        "from OData; %d blank-keyed row(s) left alone as ambiguous or unmatched",
        table, repaired, len(blank_rows) - len(repairs),
    )
    return repaired


def _record_merge(engine: Engine, table: str, source: str) -> None:
    """Leave an ``ingestion_run`` row saying ``table`` changed. Best effort.

    What the I13 snapshot and the I08 register watch to decide whether to
    rebuild. Without it they watched only the CSV loads, so a delta that
    landed new goods receipts at 10:00 reached the screens at midnight (I13,
    whose fingerprint includes the date) or at the next restart (I08).

    The row count is the table's, after the merge -- the I13 data-sources page
    shows the latest succeeded run per table, and "23 rows" for a 68,618-row
    table would be a lie told by an audit row.
    """
    from app.models.ingestion import IngestionRun

    try:
        with engine.begin() as conn:
            rows = conn.execute(text(f"SELECT COUNT(*) FROM {quote(table)}")).scalar() or 0
            now = datetime.now(timezone.utc)
            conn.execute(
                IngestionRun.__table__.insert().values(
                    source_file=source[:255],
                    target_table=table,
                    row_count=rows,
                    status="succeeded",
                    started_at=now,
                    finished_at=now,
                )
            )
    except Exception as exc:  # the rows are in; only the signal is lost
        logger.warning("%s: merged, but the ingestion_run row could not be written (%s)", table, exc)


def merge_landed(
    spec: IngestSpec,
    prefix: str,
    *,
    storage: Storage | None = None,
    engine: Engine | None = None,
) -> MergeResult:
    """Merge a landed fetch (``<prefix>/data.jsonl``) into ``raw_<table>``.

    Refuses a fetch its own manifest marks unusable, exactly as the
    ``odata_<table>`` load does: rows were lost or repeated in paging, and
    a merge would carry that into the table the pages read. A full pull is
    merged with the key-mismatch guard armed (see ``merge``).
    """
    from app.ingest.fetch import DATA_FILE, read_manifest

    storage = storage or get_storage()
    try:
        manifest = read_manifest(storage, prefix)
    except Exception as exc:
        return MergeResult(spec.raw_table, REFUSED, detail=f"could not read the manifest at {prefix}: {exc}")
    if not manifest.get("usable", False):
        return MergeResult(
            spec.raw_table, REFUSED,
            detail=f"the fetch at {prefix} is marked unusable "
                   f"(duplicate_keys={manifest.get('duplicate_keys')}, error={manifest.get('error')!r})",
        )
    if manifest.get("rows") == 0:
        # An empty window. The Data Lake writes no object for an empty upload,
        # so the data file may not exist -- and there is nothing to read from
        # it either way. Merged, with nothing changed: the mark may advance.
        target_spec = raw_table_for(spec)
        return MergeResult(
            target_spec.raw_table if target_spec else spec.raw_table, MERGED,
            detail="the fetch carried no rows",
        )
    rows: list[dict[str, Any]] = []
    with storage.open_read(f"{prefix}/{manifest.get('data_file', DATA_FILE)}") as source:
        for raw in source:
            line = raw.decode("utf-8").strip()
            if line:
                rows.append(json.loads(line))
    full = manifest.get("load_strategy", "replace") == "replace"
    return merge(spec, rows, engine=engine, full=full, source=f"odata:{prefix}")
