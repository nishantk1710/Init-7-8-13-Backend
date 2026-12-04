"""Fill a raw table from one OData set, once, in blocks.

    python -m app.ingest --first-load --set ReservationRequestDetailsSet
    python -m app.ingest --first-load --set ReservationRequestItemSet --block 20000
    python -m app.ingest --first-load --set ReservationRequestItemSet --start-at 340000   # resume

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

WHAT

The set is read in key order -- ``$orderby`` the key, ``$top`` a page,
``$skip`` on: the order the client's own paging uses, because an unordered
pull repeats and loses rows (``client`` docstring) -- and every ``block_rows``
rows are merged into ``raw_<table>`` exactly as a delta merges a window
(``raw_merge.merge``): matched on the key, changed rows updated, new rows
inserted, rows for plants out of scope left out, nothing deleted. So it can be
run again, or resumed from a row (``start_at``), without harm.

At the end the distinct keys read are compared with SAP's ``$count``. Equal
is a complete load. Not equal is reported, and the load is not complete: run
it again -- the merge absorbs what is already there.

Its watermark is not written here. The next cycle finds a table with rows and
no mark, and seeds the mark from the day the merges recorded
(``sweep.seed_marks_from_load_dates``), less a margin.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.core.logging import get_logger
from app.ingest.manifest import IngestSpec
from app.ingest.raw_merge import MERGED, merge, raw_table_for
from app.integrations.sap.client import SapClient

logger = get_logger(__name__)

# Rows merged at a time. Each block is held in memory once as decoded rows and
# once as the staging insert, so this is what bounds the load's footprint.
DEFAULT_BLOCK_ROWS = 20_000


@dataclass
class FirstLoadResult:
    name: str
    table: str
    start_at: int = 0
    read: int = 0
    distinct_keys: int = 0
    sap_count: int | None = None
    blocks: int = 0
    inserted: int = 0
    updated: int = 0
    out_of_scope: int = 0
    without_key: int = 0
    columns_added: list[str] = field(default_factory=list)
    seconds: float = 0.0
    error: str | None = None
    # The row a re-run should start at: the first row not yet merged.
    next_row: int = 0

    @property
    def complete(self) -> bool:
        """Every key SAP counts was read and merged.

        Only a run from row 0 can say so: a resumed run read part of the set.
        """
        return (
            self.error is None
            and self.start_at == 0
            and self.sap_count is not None
            and self.distinct_keys == self.sap_count
        )

    def describe(self) -> str:
        count = "unknown" if self.sap_count is None else f"{self.sap_count:,}"
        text = (
            f"{self.name} -> {self.table}: read {self.read:,} row(s) from row {self.start_at:,} "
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
            text += f". FAILED: {self.error}. Resume with --start-at {self.next_row}"
        elif self.complete:
            text += ". Complete."
        elif self.start_at:
            text += ". Resumed run: completeness is judged by a run from row 0."
        else:
            text += ". NOT complete: the keys read differ from SAP's count -- run it again."
        return text


def first_load(
    spec: IngestSpec,
    *,
    client: SapClient | None = None,
    block_rows: int = DEFAULT_BLOCK_ROWS,
    start_at: int = 0,
    page_size: int | None = None,
    engine=None,
    progress: Callable[[str], None] | None = None,
) -> FirstLoadResult:
    """Read ``spec`` whole in key order and merge it into its raw table in
    blocks. Never raises; the result says what happened."""
    say = progress or logger.info
    target = raw_table_for(spec)
    result = FirstLoadResult(spec.name, target.raw_table if target else spec.raw_table,
                             start_at=start_at, next_row=start_at)
    if target is None:
        result.error = "no raw table holds this set (csv_tables / odata_tables)"
        return result
    if block_rows <= 0:
        result.error = f"block size must be positive, got {block_rows}"
        return result

    client = client or SapClient()
    size = page_size or get_settings().cpi_page_size
    order = list(spec.keys)
    required = spec.required_filter
    started = time.monotonic()

    try:
        result.sap_count = client.count(spec.name, filter=required, allow_unsupported_filter=True)
    except Exception as exc:  # noqa: BLE001 -- the count is a check, not a precondition
        logger.warning("%s: $count failed (%s); completeness cannot be judged", spec.name, exc)
    say(f"{spec.name}: SAP $count {result.sap_count if result.sap_count is not None else 'unknown'}; "
        f"reading {size} rows a page in {', '.join(order)} order from row {start_at:,}, "
        f"merging every {block_rows:,} into {result.table}")

    seen: set[tuple[str, ...]] = set()
    block: list[dict] = []
    block_start = skip = start_at

    def flush() -> bool:
        nonlocal block, block_start
        if not block:
            return True
        merged = merge(spec, block, engine=engine, full=False, source=f"first-load:{spec.name}")
        if merged.status != MERGED:
            result.error = f"merge of rows {block_start:,}-{block_start + len(block) - 1:,} refused: {merged.detail}"
            return False
        result.blocks += 1
        result.inserted += merged.inserted
        result.updated += merged.updated
        result.out_of_scope += merged.rows_out_of_scope
        result.without_key += merged.rows_without_key
        result.columns_added += [c for c in merged.columns_added if c not in result.columns_added]
        say(f"{spec.name}: block {result.blocks}, rows {block_start:,}-{block_start + len(block) - 1:,}: "
            f"{merged.inserted:,} inserted, {merged.updated:,} changed"
            + (f", {merged.rows_out_of_scope:,} out of scope" if merged.rows_out_of_scope else "")
            + f" ({time.monotonic() - started:.0f}s)")
        block_start += len(block)
        result.next_row = block_start
        block = []
        return True

    while True:
        try:
            page = client.read(
                spec.name, filter=required, order_by=order, top=size, skip=skip,
                allow_unsupported_filter=True,
            )
        except Exception as exc:  # noqa: BLE001 -- keep what was read, say where to resume
            _stop(result, f"read at row {skip:,} failed: {type(exc).__name__}: {str(exc)[:200]}", flush)
            break
        rows = page.rows
        before = len(seen)
        for row in rows:
            seen.add(tuple(str(row.get(k, "")) for k in spec.identity_keys))
        if rows and len(seen) == before:
            # A full page of keys already read: SAP is not honouring $skip or
            # $orderby, and paging on would read the same rows forever.
            _stop(result, f"the page at row {skip:,} repeated rows already read; paging is not advancing", flush)
            break
        block.extend(rows)
        result.read += len(rows)
        skip += len(rows)
        last = len(rows) < size
        if (len(block) >= block_rows or last) and not flush():
            break
        if last:
            break

    result.distinct_keys = len(seen)
    result.seconds = time.monotonic() - started
    logger.info("%s", result.describe())
    return result


def _stop(result: FirstLoadResult, why: str, flush: Callable[[], bool]) -> None:
    """End the load on ``why``, keeping the rows already read: they are merged
    first, so a resume starts after them. A refused merge is added to the
    reason rather than replacing it."""
    if flush():
        result.error = why
    else:
        result.error = f"{why}; then {result.error}"
