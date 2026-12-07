"""Fill a raw table from one OData set, once, in blocks.

    python -m app.ingest --first-load --set ReservationRequestDetailsSet   # one request per day
    python -m app.ingest --first-load --set ReservationRequestItemSet      # by the headers' request numbers
    python -m app.ingest --first-load --set RequestApprovalSet             # paged
    python -m app.ingest --first-load --set PurchaseRequisitionSet --start-at 340000   # resume a paged load

WHY

A set no CSV extract carries gets its table from OData (``odata_tables``). The
small ones -- the department codes, the approval matrix, the release-code names
-- are read whole by the weekly full pull. The reservation requests are not
small: 230,080 headers and 568,018 items on QA (4 Dec 2026). The full pull,
like every OData fetch, holds the whole set in memory and merges it in one
transaction; at that size, on an App Service plan the API and the other
environment share, that is a memory spike and a long-held transaction, and a
scheduled cycle that failed would try again every hour. So those sets wait
(``sweep.awaiting_first_load``) until this has filled their table.

It is also the way to bring a CSV-route table's newer columns to rows the
nightly refresh does not reach: the refresh re-reads twelve months of
requisitions and reservations, and this reads the whole set.

THREE WAYS TO READ A SET WHOLE

**Paged** (the default): ``$orderby`` the key, ``$top`` a page, ``$skip`` on --
the order the client's own paging uses, because an unordered pull repeats and
loses rows (``client`` docstring).

**One request per day** (``ByDay``) and **by the parent's keys**
(``ByParentKeys``), for the sets whose paging SAP does not serve. Measured on
QA, 4 Dec 2026: 60,000 rows of ReservationRequestDetailsSet paged in 5,000s
came back as 47,864 distinct requests ordered by Resreqnr and 44,064
unordered -- ``$skip`` does not page this set, ordered or not. Nor does a date
RANGE filter: ``Crdat ge X and Crdat lt Y`` answers the whole set. What does
work is a single condition: ``Crdat eq <day>`` (and ``ge``/``lt`` alone), and
for the items ``Resreqnr eq ...`` in a chain of fifty (delta_support.csv,
HONOURED on DEV and QA). Each such request is read in ONE page, no ``$skip``
at all, and a page that comes back full is refused rather than trusted.

Every block of ``block_rows`` rows is merged into ``raw_<table>`` exactly as a
delta merges a window (``raw_merge.merge``): matched on the key, changed rows
updated, new rows inserted, rows for plants out of scope left out, nothing
deleted. So any load can be run again without harm.

At the end the distinct keys read are compared with SAP's ``$count`` (paged,
by day). Equal is a complete load. By the parent's keys there is no count to
compare -- the parent's table decides which documents are wanted -- so that
load is complete when every key was read in an unclipped page.

Its watermark is not written here. The next cycle finds a table with rows and
no mark, and seeds the mark from the day the merges recorded
(``sweep.seed_marks_from_load_dates``), less a margin.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from app.core.config import get_settings
from app.core.logging import get_logger
from app.ingest.fetch import KEY_BATCH, SINGLE_PAGE_TOP, combine, delta_literal, odata_literal
from app.ingest.manifest import LITERAL_DATETIME, IngestSpec, spec_for
from app.ingest.raw_merge import MERGED, merge, raw_table_for, sap_field
from app.integrations.sap.client import SapClient

logger = get_logger(__name__)

# Rows merged at a time. Each block is held in memory once as decoded rows and
# once as the staging insert, so this is what bounds the load's footprint.
DEFAULT_BLOCK_ROWS = 20_000

# The one page a by-day or by-key request is read in -- the same bound the
# delta uses for these sets (fetch.SINGLE_PAGE_TOP). A page that comes back
# this full may have been clipped, so it is refused, not trusted.
SINGLE_READ_TOP = SINGLE_PAGE_TOP

MODE_PAGED = "paged"
MODE_BY_DAY = "by day"
MODE_BY_PARENT_KEYS = "by parent keys"


@dataclass(frozen=True)
class ByDay:
    """Read with one ``field eq <day>`` request per day, ``first_day`` to today."""

    field: str
    first_day: date


@dataclass(frozen=True)
class ByParentKeys:
    """Read for every ``key`` value in ``parent``'s raw table, fifty to a request."""

    parent: str
    key: str


# Sets whose ``$skip`` paging SAP does not serve, and how they are read instead
# (module docstring). QA's earliest request is dated 2013-10-31; anything
# earlier is counted first and read in one request, so a wrong guess here
# costs a request, not rows.
READ_BY: dict[str, ByDay | ByParentKeys] = {
    "ReservationRequestDetailsSet": ByDay("Crdat", date(2013, 1, 1)),
    "ReservationRequestItemSet": ByParentKeys("ReservationRequestDetailsSet", "Resreqnr"),
}


@dataclass
class FirstLoadResult:
    name: str
    table: str
    mode: str = MODE_PAGED
    start_at: int = 0
    read: int = 0
    distinct_keys: int = 0
    sap_count: int | None = None
    requests: int = 0
    blocks: int = 0
    inserted: int = 0
    updated: int = 0
    out_of_scope: int = 0
    without_key: int = 0
    columns_added: list[str] = field(default_factory=list)
    seconds: float = 0.0
    error: str | None = None
    # The row a re-run should start at: the first row not yet merged (paged).
    next_row: int = 0

    @property
    def complete(self) -> bool:
        """Every row SAP holds for what this load reads was read and merged.

        Paged and by day: the distinct keys read equal SAP's ``$count``, and a
        paged run must have started at row 0 (a resumed run read part of the
        set). By the parent's keys: every key read without an error.
        """
        if self.error is not None:
            return False
        if self.mode == MODE_BY_PARENT_KEYS:
            return True
        return self.start_at == 0 and self.sap_count is not None and self.distinct_keys == self.sap_count

    def describe(self) -> str:
        count = "unknown" if self.sap_count is None else f"{self.sap_count:,}"
        where = f"from row {self.start_at:,}" if self.mode == MODE_PAGED else f"{self.mode}, {self.requests:,} request(s)"
        text = (
            f"{self.name} -> {self.table}: read {self.read:,} row(s) {where} "
            f"({self.distinct_keys:,} distinct keys; SAP $count {count}) in {self.blocks} block(s), "
            f"{self.seconds:.0f}s; inserted {self.inserted:,}, changed {self.updated:,}"
        )
        if self.out_of_scope:
            text += f", {self.out_of_scope:,} out-of-scope row(s) left out"
        if self.without_key:
            text += f", {self.without_key:,} row(s) without a key skipped"
        if self.columns_added:
            text += f", added {', '.join(self.columns_added)}"
        if self.error:
            text += f". FAILED: {self.error}."
            text += (f" Resume with --start-at {self.next_row}" if self.mode == MODE_PAGED
                     else " Run it again: what was merged stays, and the merge absorbs it.")
        elif self.complete:
            text += ". Complete."
        elif self.start_at:
            text += ". Resumed run: completeness is judged by a run from row 0."
        else:
            text += ". NOT complete: the keys read differ from SAP's count -- run it again."
        return text


class _Blocks:
    """Rows collected and merged every ``block_rows``; distinct keys counted."""

    def __init__(self, spec: IngestSpec, result: FirstLoadResult, *, engine, block_rows: int,
                 say: Callable[[str], None], started: float) -> None:
        self.spec, self.result, self.engine = spec, result, engine
        self.block_rows, self.say, self.started = block_rows, say, started
        self.rows: list[dict] = []
        self.seen: set[tuple[str, ...]] = set()
        self.block_start = result.start_at

    def add(self, rows: list[dict]) -> bool:
        """Take one request's rows. False when a merge was refused."""
        for row in rows:
            self.seen.add(tuple(str(row.get(k, "")) for k in self.spec.identity_keys))
        self.rows.extend(rows)
        self.result.read += len(rows)
        self.result.distinct_keys = len(self.seen)
        if len(self.rows) >= self.block_rows:
            return self.flush()
        return True

    def flush(self) -> bool:
        if not self.rows:
            return True
        spec, result = self.spec, self.result
        first, last = self.block_start, self.block_start + len(self.rows) - 1
        merged = merge(spec, self.rows, engine=self.engine, full=False, source=f"first-load:{spec.name}")
        if merged.status != MERGED:
            result.error = f"merge of rows {first:,}-{last:,} refused: {merged.detail}"
            return False
        result.blocks += 1
        result.inserted += merged.inserted
        result.updated += merged.updated
        result.out_of_scope += merged.rows_out_of_scope
        result.without_key += merged.rows_without_key
        result.columns_added += [c for c in merged.columns_added if c not in result.columns_added]
        self.say(f"{spec.name}: block {result.blocks}, rows {first:,}-{last:,}: "
                 f"{merged.inserted:,} inserted, {merged.updated:,} changed"
                 + (f", {merged.rows_out_of_scope:,} out of scope" if merged.rows_out_of_scope else "")
                 + f" ({time.monotonic() - self.started:.0f}s)")
        self.block_start += len(self.rows)
        result.next_row = self.block_start
        self.rows = []
        return True

    def stop(self, why: str) -> None:
        """End the load on ``why``, keeping the rows already read: they are
        merged first. A refused merge is added to the reason, not lost."""
        if self.flush():
            self.result.error = why
        else:
            self.result.error = f"{why}; then {self.result.error}"


def first_load(
    spec: IngestSpec,
    *,
    client: SapClient | None = None,
    block_rows: int = DEFAULT_BLOCK_ROWS,
    start_at: int = 0,
    page_size: int | None = None,
    engine=None,
    progress: Callable[[str], None] | None = None,
    today: date | None = None,
) -> FirstLoadResult:
    """Read ``spec`` whole and merge it into its raw table in blocks. Never
    raises; the result says what happened."""
    say = progress or logger.info
    target = raw_table_for(spec)
    how = READ_BY.get(spec.name)
    mode = MODE_PAGED if how is None else (MODE_BY_DAY if isinstance(how, ByDay) else MODE_BY_PARENT_KEYS)
    result = FirstLoadResult(spec.name, target.raw_table if target else spec.raw_table, mode=mode,
                             start_at=start_at, next_row=start_at)
    if target is None:
        result.error = "no raw table holds this set (csv_tables / odata_tables)"
        return result
    if block_rows <= 0:
        result.error = f"block size must be positive, got {block_rows}"
        return result
    if start_at and mode != MODE_PAGED:
        result.error = f"--start-at resumes a paged load; this set is read {mode} -- run it again from the start"
        return result

    client = client or SapClient()
    started = time.monotonic()
    blocks = _Blocks(spec, result, engine=engine, block_rows=block_rows, say=say, started=started)
    try:
        if isinstance(how, ByDay):
            _by_day(spec, how, client, blocks, today or datetime.now(timezone.utc).date(), say)
        elif isinstance(how, ByParentKeys):
            _by_parent_keys(spec, how, client, blocks, engine, say)
        else:
            _paged(spec, client, blocks, page_size or get_settings().cpi_page_size, start_at, say)
    except Exception as exc:  # noqa: BLE001 -- never raises; what was read is kept
        blocks.stop(f"{type(exc).__name__}: {str(exc)[:200]}")
    if result.error is None:
        blocks.flush()  # the last, part-filled block; a refusal is recorded on the result
    result.seconds = time.monotonic() - started
    logger.info("%s", result.describe())
    return result


# --- Paged ---------------------------------------------------------------------------------


def _paged(spec: IngestSpec, client, blocks: _Blocks, size: int, start_at: int, say) -> None:
    result, order, required = blocks.result, list(spec.keys), spec.required_filter
    result.sap_count = _count(client, spec, required)
    say(f"{spec.name}: SAP $count {_shown(result.sap_count)}; reading {size} rows a page in "
        f"{', '.join(order)} order from row {start_at:,}, merging every {blocks.block_rows:,} into {result.table}")
    skip = start_at
    while True:
        try:
            page = client.read(spec.name, filter=required, order_by=order, top=size, skip=skip,
                               allow_unsupported_filter=True)
        except Exception as exc:  # noqa: BLE001 -- keep what was read, say where to resume
            blocks.stop(f"read at row {skip:,} failed: {type(exc).__name__}: {str(exc)[:200]}")
            return
        result.requests += 1
        rows = page.rows
        new = {tuple(str(r.get(k, "")) for k in spec.identity_keys) for r in rows} - blocks.seen
        if rows and not new:
            # A full page of keys already read: SAP is not honouring $skip or
            # $orderby, and paging on would read the same rows forever.
            blocks.stop(f"the page at row {skip:,} repeated rows already read; paging is not advancing")
            return
        skip += len(rows)
        if not blocks.add(rows):
            return
        if len(rows) < size:
            return


# --- One request per day --------------------------------------------------------------------


def _by_day(spec: IngestSpec, how: ByDay, client, blocks: _Blocks, today: date, say) -> None:
    result, required = blocks.result, spec.required_filter
    literal = spec.delta.literal if spec.delta is not None and spec.delta.field == how.field else LITERAL_DATETIME
    result.sap_count = _count(client, spec, required)
    say(f"{spec.name}: SAP $count {_shown(result.sap_count)}; reading one request per day of {how.field}, "
        f"{how.first_day} to {today}, merging every {blocks.block_rows:,} into {result.table}")

    def one(expression: str, label: str) -> bool:
        page = client.read(spec.name, filter=combine(required, expression), top=SINGLE_READ_TOP,
                           allow_unsupported_filter=True)
        result.requests += 1
        if len(page.rows) >= SINGLE_READ_TOP:
            blocks.stop(f"{label} returned {len(page.rows):,} rows, a full page that may be clipped")
            return False
        return blocks.add(page.rows)

    # Rows dated before the first day, and after today: each side read in one
    # request when there are any, so no row is lost to a wrong first_day.
    before = _count(client, spec, combine(required, f"{how.field} lt {delta_literal(how.first_day, literal)}"))
    if before and not one(f"{how.field} lt {delta_literal(how.first_day, literal)}", f"before {how.first_day}"):
        return
    for day in _days(how.first_day, today):
        if not one(f"{how.field} eq {delta_literal(day, literal)}", str(day)):
            return
        if day.month == 1 and day.day == 1:
            say(f"{spec.name}: {day.year} reached; {result.read:,} rows read, "
                f"{result.distinct_keys:,} distinct ({result.requests:,} requests)")
    after = today + timedelta(days=1)
    later = _count(client, spec, combine(required, f"{how.field} ge {delta_literal(after, literal)}"))
    if later:
        one(f"{how.field} ge {delta_literal(after, literal)}", f"after {today}")


def _days(first: date, last: date) -> Iterator[date]:
    day = first
    while day <= last:
        yield day
        day += timedelta(days=1)


# --- By the parent's keys ----------------------------------------------------------------------


def _by_parent_keys(spec: IngestSpec, how: ByParentKeys, client, blocks: _Blocks, engine, say) -> None:
    from sqlalchemy import text

    from app.core.db import get_engine
    from app.ingest.refresh import pad_key
    from app.seed.sqlserver import quote

    result, required = blocks.result, spec.required_filter
    parent = spec_for(how.parent)
    parent_table = raw_table_for(parent)
    if parent_table is None:
        blocks.stop(f"{how.parent} has no raw table to take {how.key} values from")
        return
    column = sap_field(how.key)
    with (engine or get_engine()).connect() as connection:
        values = [r[0] for r in connection.execute(text(
            f"SELECT DISTINCT {quote(column)} FROM {quote(parent_table.raw_table)} "
            f"WHERE {quote(column)} IS NOT NULL AND LTRIM({quote(column)}) <> ''"
        ))]
    keys = sorted({pad_key(v, spec, how.key) for v in values})
    if not keys:
        blocks.stop(f"{parent_table.raw_table} holds no {how.key} values: load {how.parent} first")
        return
    edm = (spec.entity_set.find(how.key).type if spec.entity_set.find(how.key) else "Edm.String")
    say(f"{spec.name}: reading the rows of {len(keys):,} {how.key} value(s) from {parent_table.raw_table}, "
        f"{KEY_BATCH} to a request, merging every {blocks.block_rows:,} into {result.table}")
    for start in range(0, len(keys), KEY_BATCH):
        chunk = keys[start:start + KEY_BATCH]
        expression = combine(required, " or ".join(f"{how.key} eq {odata_literal(k, edm)}" for k in chunk))
        page = client.read(spec.name, filter=expression, top=SINGLE_READ_TOP, allow_unsupported_filter=True)
        result.requests += 1
        if len(page.rows) >= SINGLE_READ_TOP:
            blocks.stop(f"{how.key} values {chunk[0]}..{chunk[-1]} returned a full page that may be clipped")
            return
        if not blocks.add(page.rows):
            return
        if result.requests % 500 == 0:
            say(f"{spec.name}: {start + len(chunk):,} of {len(keys):,} {how.key} value(s) read, "
                f"{result.read:,} rows ({result.requests:,} requests)")


# --- Helpers ---------------------------------------------------------------------------------------


def _count(client, spec: IngestSpec, expression: str | None) -> int | None:
    try:
        return client.count(spec.name, filter=expression, allow_unsupported_filter=True)
    except Exception as exc:  # noqa: BLE001 -- the count is a check, not a precondition
        logger.warning("%s: $count failed (%s); completeness cannot be judged", spec.name, exc)
        return None


def _shown(value: int | None) -> str:
    return "unknown" if value is None else f"{value:,}"
