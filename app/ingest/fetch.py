"""Stage one: pull an entity set from CPI and land it in object storage.

Output layout, under ``INGEST_PREFIX`` inside ``STORAGE_URL``::

    odata/<service>/<EntitySet>/<YYYY-MM-DD>/data.jsonl
    odata/<service>/<EntitySet>/<YYYY-MM-DD>/_manifest.json

JSONL, one object per line, rather than CSV. CSV cannot tell a null from an
empty string and OData returns both; it also needs an agreed escaping
convention for the free-text fields. JSONL needs no dependency, streams a line
at a time, and round-trips what SAP sent without an opinion.

The run manifest is not optional bookkeeping. It carries ``$count``, the
``$orderby`` actually used, whether that ordering had to be degraded, and the
measured duplicate-key count. Those are the facts that say whether the landed
file can be trusted, and they belong next to the bytes rather than only in a
log that rotates.

FULL AND DELTA

``mode="full"`` reads the whole set. ``mode="delta"`` reads only what changed,
by whichever parts ``manifest.DELTAS`` declares for that set -- its own date
window, the keys its parents' windows hand over, or both, unioned. A delta
with no stored watermark, or a parent with none, falls back to a full pull and
says so: the first increment has nothing to be incremental from.

EVERY READ IS CHECKED AGAINST ITS OWN COUNT

The client asks ``$count`` with the same filter before it pages. Fewer rows
than that count is a read that lost rows, full or delta alike: a window of 20
purchase orders that lands 19 is as wrong as a full pull that lands 3,139 of
3,140, and both used to load without a word.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.core.logging import get_logger
from app.core.storage import Storage, get_storage
from app.ingest.manifest import (
    LITERAL_DATETIME,
    LITERAL_DATS,
    LITERAL_DOTTED,
    LITERAL_MONTH,
    IngestSpec,
    spec_for,
    window_measured,
)
from app.ingest.watermarks import as_day, get_watermark, highest, set_watermark
from app.integrations.sap.client import SapClient
from app.integrations.sap.paging import count_duplicate_keys

logger = get_logger(__name__)

DATA_FILE = "data.jsonl"
MANIFEST_FILE = "_manifest.json"

MODE_FULL = "full"
MODE_DELTA = "delta"

# Keys per request when filtering a child by its parents' keys. The filter is a
# chain of `X eq '...' or ...` in a URL query parameter, so the ceiling is URL
# length rather than anything SAP declares. Fifty keys is roughly 1.5 KB of
# filter, which leaves generous headroom under every proxy in the path.
KEY_BATCH = 50


@dataclass
class FetchResult:
    """What one fetch produced, and whether it can be trusted."""

    entity_set: str
    prefix: str
    mode: str = MODE_FULL
    rows: int = 0
    bytes_written: int = 0
    seconds: float = 0.0

    # What SAP's $count said the read(s) would return: the sum across every
    # request, or None where any one could not say. Each read is checked
    # against its own count; the sum can exceed ``rows`` for a set read by its
    # own window AND its parents' keys, because the two overlap and the union
    # keeps one copy. ``stable`` false means the pull lost or repeated rows
    # and the file must not be loaded.
    counted: int | None = None
    stable: bool = True
    duplicate_keys: int = 0
    order_by: tuple[str, ...] = ()
    order_by_degraded: bool = False

    # Delta bookkeeping. ``since`` is the lower bound of this set's own window,
    # ``parent_windows`` the bound each parent was read from, ``parent_keys``
    # how many keys they handed over, and ``watermark`` the day the next run
    # will start from.
    since: str | None = None
    parent_windows: dict[str, str | None] = field(default_factory=dict)
    parent_keys: int | None = None
    watermark: str | None = None
    requests: int = 1

    # The number window (``number_window``): the lowest number it read from,
    # and the rows it brought. None where it did not run.
    number_from: str | None = None
    number_rows: int | None = None

    unknown_properties: list[str] = field(default_factory=list)

    # Recorded here so the loader can create the table in a single pass.
    # Deriving it at load time would mean reading the whole file once to learn
    # its shape and again to insert it -- two downloads of the same blob.
    columns: list[str] = field(default_factory=list)

    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.stable

    @property
    def data_key(self) -> str:
        return f"{self.prefix}/{DATA_FILE}"

    @property
    def is_delta(self) -> bool:
        return self.mode == MODE_DELTA


# --- OData literals ---------------------------------------------------------


def odata_literal(value: Any, edm_type: str) -> str:
    """One value, written the way an OData v2 ``$filter`` expects it.

    Getting this wrong does not produce a clear error. A date written as a
    plain string is a type mismatch SAP reports as HTTP 500, which is
    indistinguishable from the ``$orderby`` defect we already live with.
    """
    if edm_type in ("Edm.DateTime", "Edm.DateTimeOffset"):
        moment = value
        if isinstance(moment, str):
            moment = datetime.fromisoformat(moment)
        if isinstance(moment, datetime):
            # Naive and to the second: SAP rejects a literal carrying an
            # offset, and these fields hold dates rather than instants.
            moment = moment.replace(tzinfo=None, microsecond=0)
            return f"datetime'{moment.isoformat()}'"
        return f"datetime'{moment}'"
    # Everything else travels as a string. Doubling the quote is the OData
    # escape, and SAP keys can genuinely contain one.
    return "'" + str(value).replace("'", "''") + "'"


def delta_literal(mark: Any, literal: str) -> str:
    """A watermark day, written in the shape this delta field's filter accepts.

    The shapes were measured, not inferred (manifest.LITERAL_*): the same SAP
    date takes three different literals on three different sets, and the
    wrong one is either HTTP 400 or -- worse -- HTTP 200 with the whole set.
    """
    day = as_day(mark)
    if day is None:
        raise ValueError(f"watermark {mark!r} is not a date")
    if literal == LITERAL_DATETIME:
        return f"datetime'{day.isoformat()}T00:00:00'"
    if literal == LITERAL_DATS:
        return f"'{day:%Y%m%d}'"
    if literal == LITERAL_DOTTED:
        return f"'{day:%d.%m.%Y}'"
    if literal == LITERAL_MONTH:
        # The month the day falls in: a mark of 2026-09-01 reads 'ge 202609'.
        return f"'{day:%Y%m}'"
    raise ValueError(f"unknown literal shape {literal!r}")


def _edm_type(spec: IngestSpec, property_name: str) -> str:
    found = spec.entity_set.find(property_name)
    return found.type if found else "Edm.String"


def _json_default(value: Any) -> str:
    """Serialise what the envelope decoded but JSON does not know.

    The envelope turns ``Edm.DateTime`` into a real ``datetime`` and decimals
    into ``Decimal``, which is right for callers doing arithmetic and fatal for
    ``json.dumps``. ISO for moments, plain text for the rest: the raw layer is
    text either way, and both forms round-trip unambiguously.
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


# --- Paths ------------------------------------------------------------------


def prefix_for(spec: IngestSpec, *, run_date: date, root: str) -> str:
    """Where this run's files live.

    Dated, so a re-fetch never overwrites yesterday's evidence and a disputed
    number can be traced to the bytes behind it.
    """
    return f"{root.strip('/')}/{spec.service}/{spec.name}/{run_date:%Y-%m-%d}"


# --- Reading ----------------------------------------------------------------


@dataclass
class _Read:
    """One logical read -- a window, a run of key batches, or the whole set --
    and the evidence that it is complete."""

    rows: list[dict] = field(default_factory=list)
    expected: int | None = 0
    duplicate_keys: int = 0
    truncated: bool = False
    order_by: tuple[str, ...] = ()
    order_by_degraded: bool = False
    unknown_properties: list[str] = field(default_factory=list)
    requests: int = 0

    def absorb(self, extract: Any) -> None:
        """Add one request's extract. Pessimistic: degraded anywhere means
        degraded, and the counts add up -- a chunked read is only as
        trustworthy as its worst chunk."""
        self.rows.extend(extract.rows)
        expected = getattr(extract, "expected", None)
        self.expected = None if self.expected is None or expected is None else self.expected + expected
        self.duplicate_keys += extract.duplicate_keys
        self.truncated = self.truncated or bool(getattr(extract, "truncated", False))
        self.order_by = tuple(extract.order_by or ()) or self.order_by
        self.order_by_degraded = self.order_by_degraded or bool(extract.order_by_degraded)
        self.unknown_properties = sorted(set(self.unknown_properties) | set(extract.unknown_properties or []))
        self.requests += 1

    def shortfall(self) -> str | None:
        """Why this read cannot be trusted to hold every row, or None."""
        if self.truncated:
            return (
                f"stopped at the safety row limit after {len(self.rows)} row(s); "
                "the file would look complete and not be."
            )
        if self.expected is not None and len(self.rows) < self.expected:
            return (
                f"read {len(self.rows)} row(s) against a $count of {self.expected}. "
                "Rows were lost in paging; the file would look complete and not be."
            )
        return None


def combine(*clauses: str | None) -> str | None:
    """Join predicates with ``and``, skipping the empty ones.

    Parenthesised because a required filter and a delta window are written
    independently and either could contain an ``or`` -- unbracketed, SAP's
    precedence would quietly widen the result.
    """
    present = [c for c in clauses if c]
    if not present:
        return None
    if len(present) == 1:
        return present[0]
    return " and ".join(f"({c})" for c in present)


# The most rows one request may return, for a set SAP does not page
# (manifest.UNPAGEABLE). Such a set is read in single requests, never with
# $skip, and a request that comes back this full may have been clipped -- it
# is refused rather than trusted.
SINGLE_PAGE_TOP = 5_000


@dataclass
class _Page:
    """One request read in a single page, in the shape ``_Read.absorb`` takes."""

    rows: list[dict]
    expected: int | None
    duplicate_keys: int
    unknown_properties: list[str]
    truncated: bool = False
    order_by: tuple[str, ...] = ()
    order_by_degraded: bool = False


def _single_page(client: SapClient, spec: IngestSpec, expression: str | None, label: str) -> _Page:
    """``expression``'s rows in ONE request. Raises if the page came back full."""
    page = client.read(spec.name, filter=expression, top=SINGLE_PAGE_TOP, allow_unsupported_filter=True)
    if len(page.rows) >= SINGLE_PAGE_TOP:
        raise ValueError(
            f"{spec.name}: {label} returned {len(page.rows):,} rows, a full page. SAP does not "
            "page this set, so a larger read cannot be trusted to hold every row."
        )
    return _Page(page.rows, len(page.rows), count_duplicate_keys(page.rows, spec.identity_keys),
                 list(page.unknown_properties or []))


def _read_window_unpaged(client: SapClient, spec: IngestSpec, since: str) -> _Read:
    """The window of a set SAP does not page: one request when it fits a page,
    one request per day when it does not (plus one for anything dated after
    today), each in a single page. A date RANGE is no way out: on these sets
    ``field ge X and field lt Y`` answers the whole set."""
    delta = spec.delta
    assert delta is not None and delta.field is not None
    required = spec.required_filter
    expression = window_filter(spec, since)
    read = _Read()
    counted = client.count(spec.name, filter=expression, allow_unsupported_filter=True)
    if counted is not None and counted < SINGLE_PAGE_TOP:
        logger.info("%s: delta $filter=%s (%d row(s), one request)", spec.name, expression, counted)
        read.absorb(_single_page(client, spec, expression, f"the window from {since}"))
        return read
    first = as_day(since)
    today = datetime.now(timezone.utc).date()
    if first is None:
        raise ValueError(f"{spec.name}: window start {since!r} is not a day")
    logger.info("%s: window from %s holds %s row(s), more than one request takes; reading it day by day",
                spec.name, first, counted if counted is not None else "an unknown number of")
    day = first
    while day <= today:
        clause = combine(required, f"{delta.field} eq {delta_literal(day, delta.literal)}")
        read.absorb(_single_page(client, spec, clause, str(day)))
        day += timedelta(days=1)
    later = combine(required, f"{delta.field} ge {delta_literal(today + timedelta(days=1), delta.literal)}")
    if client.count(spec.name, filter=later, allow_unsupported_filter=True):
        read.absorb(_single_page(client, spec, later, f"after {today}"))
    read.duplicate_keys = count_duplicate_keys(read.rows, spec.identity_keys)
    return read


def _read_whole(client: SapClient, spec: IngestSpec) -> _Read:
    """Every row a set will give us, honouring any predicate it demands."""
    if not spec.pageable:
        raise ValueError(
            f"SAP does not page {spec.name}, so a full pull would lose and repeat rows. "
            f"Fill it with: python -m app.ingest --first-load --set {spec.name}"
        )
    required = spec.required_filter
    read = _Read()
    if required:
        # allow_unsupported_filter because this predicate exists to satisfy
        # SAP, not to narrow the result. Whether the service honours it or
        # ignores it, what comes back is a superset of what we need, and the
        # alternative to sending it is HTTP 400.
        logger.info("%s: required $filter=%s", spec.name, required)
        read.absorb(client.read_all(spec.name, filter=required, allow_unsupported_filter=True))
    else:
        read.absorb(client.read_all(spec.name, allow_unfiltered_large_set=True))
    return read


def window_filter(spec: IngestSpec, since: str) -> str:
    """``field ge <since>`` in the set's measured literal shape, plus any
    predicate the set demands."""
    delta = spec.delta
    if delta is None or not delta.direct:
        raise ValueError(f"{spec.name} has no window of its own")
    return combine(spec.required_filter, f"{delta.field} ge {delta_literal(since, delta.literal)}") or ""


def _read_direct(client: SapClient, spec: IngestSpec, since: str) -> _Read:
    """A set's own window: every row whose delta date is on or after ``since``.

    The client's own guard still runs on the window (it refuses a property
    measured IGNORED or HTTP 500), as a backstop behind check_delta_filters.
    A required predicate is let through it: that predicate exists to satisfy
    SAP, not to narrow the result. So is a window the delta probe measured
    HONOURED in this exact literal (``manifest.window_measured``): the guard's
    evidence is an impossible WORD, which a re-typed date can answer with
    HTTP 500 while honouring every real day.
    """
    if not spec.pageable:
        return _read_window_unpaged(client, spec, since)
    expression = window_filter(spec, since)
    logger.info("%s: delta $filter=%s", spec.name, expression)
    read = _Read()
    read.absorb(
        client.read_all(
            spec.name, filter=expression,
            allow_unsupported_filter=bool(spec.required_filter) or window_measured(spec),
        )
    )
    return read


def _read_keys(
    client: SapClient, spec: IngestSpec, keys: list[str], *, key_property: str | None = None
) -> _Read:
    """Every row of this set belonging to one of ``keys``, fifty at a time.

    By the delta's ``via_key`` -- the property a parent hands keys over on --
    unless the caller names ``key_property`` itself: the refresh re-reads a
    set's open rows by the set's own key (``refresh.OPEN_ROWS``).
    """
    delta = spec.delta
    via_key = key_property or (delta.via_key if delta else None) or ""
    edm = _edm_type(spec, via_key)
    read = _Read()
    for start in range(0, len(keys), KEY_BATCH):
        chunk = keys[start : start + KEY_BATCH]
        clause = combine(
            spec.required_filter,
            " or ".join(f"{via_key} eq {odata_literal(key, edm)}" for key in chunk),
        )
        if not spec.pageable:
            # Fifty documents' rows in one request, never paged (UNPAGEABLE).
            read.absorb(_single_page(client, spec, clause, f"{via_key} {chunk[0]}..{chunk[-1]}"))
            continue
        read.absorb(
            client.read_all(
                spec.name, filter=clause, allow_unsupported_filter=bool(spec.required_filter)
            )
        )

    # Counted across the chunks, not per request. The keys are distinct, so
    # the same row arriving from two chunks means SAP returned a row for a key
    # it was not asked for -- no single request would notice.
    read.duplicate_keys = count_duplicate_keys(read.rows, spec.identity_keys)
    logger.info(
        "%s: %d row(s) for %d %s value(s) in %d request(s)",
        spec.name, len(read.rows), len(keys), via_key, read.requests,
    )
    return read


class WindowReads:
    """One sweep's window reads, each taken against SAP once.

    The same window used to be read up to three times a cycle: a parent's own
    fetch read it, and ``collect_parent_keys`` read it again for every
    ``via_key`` a child needed (GoodsMovementItemSet: its fetch, then once for
    Matnr, then once for Rsnum). The rows are identical by construction -- the
    sweep resolves every window once, up front, before anything is fetched --
    so the read is cached by (set, window) and the keys are extracted from the
    cached rows.

    Scoped to one sweep, never longer: a cached read held across cycles would
    hand children yesterday's keys. Thread-safe because a parallel sweep
    (CPI_FETCH_CONCURRENCY) shares it; two threads racing a cold entry read
    twice and keep one, which costs a request, never a row.
    """

    def __init__(self) -> None:
        self._reads: dict[tuple[str, str], _Read] = {}
        self._lock = threading.Lock()

    def read_direct(self, client: SapClient, spec: IngestSpec, since: str) -> _Read:
        key = (spec.name, since)
        with self._lock:
            cached = self._reads.get(key)
        if cached is not None:
            logger.info(
                "%s: window from %s already read this sweep; reusing its %d row(s)",
                spec.name, since, len(cached.rows),
            )
            return cached
        read = _read_direct(client, spec, since)
        with self._lock:
            return self._reads.setdefault(key, read)


def _row_digest(row: dict) -> str:
    """One row, as a stable fingerprint. Content, not identity: a parent row
    UPDATED in place (EKPO's Aedat window re-serves the changed item) must
    look new, or its children would never be re-read for the change."""
    return hashlib.sha1(
        json.dumps(row, sort_keys=True, separators=(",", ":"), default=_json_default).encode("utf-8")
    ).hexdigest()


class ParentWindowMemory:
    """Parent rows whose keys were handed over AND whose children all loaded.

    A delta window is a day, so until the mark moves the same parent rows come
    back every cycle, and every cycle used to re-read every child for the same
    keys -- on PRD that is hundreds of purchase orders and materials re-read
    hourly, all day, for nothing. This remembers, per (parent, via_key), the
    rows already handed over in THIS window whose consumers all fetched and
    loaded; only rows not yet settled hand keys over again.

    What makes the skip safe, point by point:

    * **Content, not key.** A row is remembered by a digest of its values
      (``_row_digest``), so a parent row that changed again -- same key, new
      values -- is a new row and its key is handed over again. Only a row SAP
      re-served byte-for-byte is skipped, and a byte-identical parent row is
      the same hand-over the children already acted on.
    * **Settled only.** Rows are remembered (``settle``) only after every
      child that consumes this (parent, via_key) fetched AND loaded -- the
      same bar the watermarks use. A failed child discards the batch and the
      next cycle re-hands everything not previously settled.
    * **One window.** The memory is keyed to the window it was read from and
      resets the moment the mark moves: nothing learned about one window says
      anything about the next.
    * **Per process, in memory.** A restart, or the other worker winning the
      lock, starts cold and simply re-reads -- the failure mode is the old
      behaviour, never a skipped row.
    """

    def __init__(self) -> None:
        self._settled: dict[tuple[str, str], tuple[str, frozenset[str]]] = {}
        self._pending: dict[tuple[str, str], tuple[str, frozenset[str]]] = {}
        self._lock = threading.Lock()

    def begin(self, parent: str, via_key: str, since: str, rows: list[dict]) -> list[dict]:
        """The rows of this window read not yet settled. Call once per sweep
        per (parent, via_key); the full window becomes the pending batch, so a
        later ``settle`` also lets rows that left the window fall away."""
        key = (parent, via_key)
        with self._lock:
            settled_since, settled = self._settled.get(key, ("", frozenset()))
            if settled_since != since:
                settled = frozenset()  # the window moved; a new slate
            digests = {id(row): _row_digest(row) for row in rows}
            self._pending[key] = (since, frozenset(digests.values()))
            return [row for row in rows if digests[id(row)] not in settled]

    def settle(self, parent: str, via_key: str) -> None:
        """Every consumer of this hand-over fetched and loaded: remember it."""
        with self._lock:
            pending = self._pending.pop((parent, via_key), None)
            if pending is not None:
                self._settled[(parent, via_key)] = pending

    def discard(self, parent: str, via_key: str) -> None:
        """A consumer did not settle: forget the batch, re-hand it next cycle."""
        with self._lock:
            self._pending.pop((parent, via_key), None)


def has_window(parent: IngestSpec) -> bool:
    """Whether this set can be read by a date, i.e. can hand keys to a child.

    Public because the CLI asks the same question twice: once to skip
    collecting keys it cannot collect, and once so ``--list`` does not print a
    derived delta that cannot run.
    """
    return parent.delta is not None and parent.delta.direct


def _keys_from_rows(rows: list[dict], via_key: str) -> list[str]:
    """Distinct ``via_key`` values worth asking a child for, in row order."""
    seen: dict[str, None] = {}
    for row in rows:
        value = row.get(via_key)
        if value in (None, ""):
            continue
        key = str(value)
        if key.strip("0 ") == "":
            # SAP's initial value for a numeric key: a movement line with no
            # reservation carries Rsnum '0000000000'. Not a key -- a child
            # asked for it answers nothing, one request per fifty, every run.
            continue
        seen.setdefault(key, None)
    return list(seen)


def collect_parent_keys(
    client: SapClient,
    parent_name: str,
    via_key: str,
    since: str | None,
    *,
    window_reads: WindowReads | None = None,
    memory: ParentWindowMemory | None = None,
) -> list[str]:
    """Distinct values of ``via_key`` in the parent's own delta window.

    Exposed rather than private so a sweep can read a parent once and hand the
    same keys to every child: POHistorySet hands keys to EKPO and EKET, and
    reading it once per child would be pure waste.

    ``window_reads`` reuses a window this sweep already read -- the parent's
    own fetch, or another via_key's collection -- instead of reading it again.
    ``memory`` drops the rows a previous cycle of the same window already
    handed over and settled (``ParentWindowMemory``); both default to off, and
    off is exactly the old behaviour.
    """
    parent = spec_for(parent_name)
    if not has_window(parent):
        # Callers that route through fetch_set never reach this -- it degrades
        # such a child to a full pull instead. Kept as a guard for a direct
        # call, because the alternative is silently reading the parent whole
        # and calling the result an increment.
        raise ValueError(
            f"{parent.name} is the parent of a derived delta but has no window "
            "of its own, so there is no window to read it by."
        )
    if since is None:
        # The same mistake from the other side. The CLI once passed its
        # --since here unresolved, read every purchase order ever made, and
        # then asked for their items fifty keys at a time -- the whole child
        # set in sixty requests, reported as a delta.
        raise ValueError(
            f"{parent.name} has no watermark, so there is no window to read it "
            "by. A child with no window is a full pull, not a read of its "
            "whole parent."
        )

    if window_reads is not None:
        read = window_reads.read_direct(client, parent, since)
    else:
        read = _read_direct(client, parent, since)
    shortfall = read.shortfall()
    if shortfall:
        # A parent window that lost rows hands over too few keys, and the
        # child would land an increment missing exactly those purchase orders.
        raise ValueError(f"{parent.name} window: {shortfall}")
    rows = read.rows
    if memory is not None:
        kept = memory.begin(parent_name, via_key, since, rows)
        if len(kept) < len(rows):
            logger.info(
                "%s: %d of %d window row(s) already handed over on %s and "
                "settled in an earlier cycle; handing over the other %d",
                parent_name, len(rows) - len(kept), len(rows), via_key, len(kept),
            )
        rows = kept
    return _keys_from_rows(rows, via_key)


def fetch_order(chosen) -> list[IngestSpec]:
    """Parents before the sets that read through them.

    Not needed for correctness -- keys come from each parent's own window,
    read separately -- but it puts the windows that decide everything else at
    the top of the log.
    """
    parents = {p for s in chosen if s.delta for p in s.delta.via}
    return sorted(chosen, key=lambda s: (s.name not in parents, s.name))


def window_start(spec: IngestSpec, mark: Any, *, today: date | None = None) -> Any:
    """Where a set's own window starts, given its stored mark.

    The mark itself, unless the set declares a look-back (``Delta.lookback_days``):
    then the earlier of the mark and today less that many days, as an ISO day.
    A set without a look-back gets its mark back untouched, in whatever shape
    it came, so nothing changes for it. No mark stays no mark -- a look-back
    widens a window, it does not invent one.
    """
    delta = spec.delta
    lookback = delta.lookback_days if delta is not None else 0
    if not lookback or mark is None:
        return mark
    day = as_day(mark)
    if day is None:
        return mark
    floor = (today or datetime.now(timezone.utc).date()) - timedelta(days=lookback)
    if floor < day:
        logger.info(
            "%s: window reaches back %d day(s), to %s, behind its mark %s",
            spec.name, lookback, floor.isoformat(), day.isoformat(),
        )
        day = floor
    return day.isoformat()


def resolve_windows(chosen, *, since: str | None = None) -> dict[str, str | None]:
    """The lower bound of every window this sweep will read, taken once.

    Keyed by the set that OWNS the window: each chosen set with a date of its
    own, and every parent a chosen set reads through -- included even when
    the parent is not in ``chosen``, because the child still needs its keys.

    Taken up front, before any fetch, on purpose. A parent fetched first
    advances its own mark; children resolving the mark afterwards would start
    from the new one and miss everything changed between the two.
    """
    owners: dict[str, IngestSpec] = {}
    for spec in chosen:
        delta = spec.delta
        if delta is None:
            continue
        if delta.direct:
            owners.setdefault(spec.name, spec)
        for parent_name in delta.via:
            parent = spec_for(parent_name)
            if has_window(parent):
                owners.setdefault(parent.name, parent)

    windows: dict[str, str | None] = {}
    for name, owner in owners.items():
        # An explicit --since is taken as given; a stored mark is reached
        # back by the set's look-back, if it has one.
        mark = since or window_start(owner, get_watermark(name, owner.delta.field or ""))  # type: ignore[union-attr]
        day = as_day(mark)
        windows[name] = day.isoformat() if day else None
    return windows


def _union(spec: IngestSpec, *reads: _Read) -> list[dict]:
    """Rows from several reads, one per identity key.

    The parts overlap by design -- an item changed today is in EKPO's own
    window AND in the purchase order its new goods receipt hands over -- so
    a row read twice is the same row, not a paging loss. Later reads win;
    they are seconds apart.
    """
    keys = spec.identity_keys
    merged: dict[tuple, dict] = {}
    keyless: list[dict] = []
    for read in reads:
        for row in read.rows:
            identity = tuple(row.get(k) for k in keys)
            if not keys or None in identity:
                keyless.append(row)
            else:
                merged[identity] = row
    return list(merged.values()) + keyless


# --- The number window -------------------------------------------------------
#
# A row with no date is outside every date window, and a row nobody has issued
# against is outside every parent's keys: an undated new reservation reached
# no route at all (PRD, 15 Dec 2026: 24 of them, 19 Nov - 11 Dec). Its number
# does reach it. SAP hands out a set's numbers upwards from one range, so every
# document created since the last cycle is numbered near the top of the ones
# we already hold. The window reads every row numbered at or above the highest
# number in our table less a span (``DELTA_NUMBER_WINDOW``), whatever its date.
#
# An addition to the delta, never a replacement: the set's own window, its
# parents' keys and its mark are exactly as before. A window that cannot be
# sized or read cleanly is skipped with a warning and the rest of the read
# lands as it would have without it.

# The most rows one number window may hold. Measured on PRD 15 Dec 2026: the
# 10,000 reservation numbers below our highest held 3,062 rows. A count far
# above that is either a span set much too wide or SAP no longer honouring the
# filter -- which answers the whole set (993,308 rows), every hour.
NUMBER_WINDOW_MAX_ROWS = 25_000


def highest_number(spec: IngestSpec, key_property: str, *, engine=None) -> int | None:
    """The highest numeric ``key_property`` in this set's table, or None when
    the set has no table or the table no number. Raises on a database error."""
    from sqlalchemy import text

    from app.core.db import get_engine
    from app.ingest.raw_merge import raw_table_for, sap_field
    from app.seed.sqlserver import quote

    target = raw_table_for(spec)
    if target is None:
        return None
    # TRY_CAST: a padded '0002079234' and an unpadded '2079234' are the same
    # number, and anything that is not a number is left out.
    sql = f"SELECT MAX(TRY_CAST([{sap_field(key_property)}] AS bigint)) FROM {quote(target.raw_table)}"
    engine = engine or get_engine()
    with engine.connect() as connection:
        value = connection.execute(text(sql)).scalar()
    return int(value) if value else None


def number_window_start(spec: IngestSpec, highest: int, span: int) -> str:
    """The lowest number the window reads, as OData spells the key: zero-padded
    to the property's declared length (``Rsnum`` '0002069234')."""
    from app.ingest.refresh import pad_key

    key_property = spec.delta.number_key if spec.delta is not None else None
    if not key_property:
        raise ValueError(f"{spec.name} declares no number key")
    return pad_key(str(max(highest - span, 1)), spec, key_property)


def _read_number_window(client: SapClient, spec: IngestSpec, span: int, result: FetchResult) -> _Read | None:
    """Every row numbered at or above our highest number less ``span``, or
    None when the window is not read this cycle (said in the log). Raises
    nothing: this is an addition, and its failure must not cost the read it
    was added to."""
    delta = spec.delta
    key_property = delta.number_key if delta is not None else None
    if not key_property or span <= 0:
        return None
    try:
        if not spec.pageable:
            logger.warning("%s: SAP does not page this set; the number window is not read", spec.name)
            return None
        highest = highest_number(spec, key_property)
        if highest is None:
            logger.warning("%s: no %s in our table to start a number window from; not read this cycle",
                           spec.name, key_property)
            return None
        start = number_window_start(spec, highest, span)
        expression = combine(
            spec.required_filter, f"{key_property} ge {odata_literal(start, _edm_type(spec, key_property))}"
        ) or ""
        counted = client.count(spec.name, filter=expression, allow_unsupported_filter=True)
        if counted is None:
            logger.warning("%s: SAP gave no $count for %s, so the number window cannot be sized; "
                           "not read this cycle", spec.name, expression)
            return None
        if counted > NUMBER_WINDOW_MAX_ROWS:
            logger.warning(
                "%s: number window %s holds %d row(s), above the %d it is sized for -- the span is "
                "too wide or SAP is not honouring the filter; not read this cycle",
                spec.name, expression, counted, NUMBER_WINDOW_MAX_ROWS,
            )
            return None
        logger.info("%s: number window $filter=%s (%d row(s); highest held %d, span %d)",
                    spec.name, expression, counted, highest, span)
        read = _Read()
        read.absorb(client.read_all(spec.name, filter=expression, allow_unsupported_filter=True))
    except Exception as exc:
        logger.warning("%s: number window not read this cycle -- %s: %s", spec.name, type(exc).__name__, exc)
        return None

    # Checked here, not with the other reads: a short or repeated number
    # window is dropped, where the same defect in the set's own window
    # condemns the whole file.
    read.duplicate_keys = count_duplicate_keys(read.rows, spec.identity_keys)
    problem = read.shortfall() or (
        f"{read.duplicate_keys} duplicate key(s)" if read.duplicate_keys else None
    )
    if problem:
        logger.warning("%s: number window dropped this cycle -- %s", spec.name, problem)
        return None
    result.number_from = start
    result.number_rows = len(read.rows)
    return read


# --- The fetch ---------------------------------------------------------------


def _fetch_keys_only(
    spec: IngestSpec,
    *,
    client: SapClient,
    storage: Storage,
    run_date: date,
    prefix: str,
    started: float,
    extra_keys: tuple[str, list[str]] | None,
) -> FetchResult:
    """``fetch_set(..., keys_only=True)``: the rows of ``extra_keys`` and
    nothing else, landed as an increment. Never raises; never touches a mark.

    The same evidence as any other read: duplicates across the key batches
    mark the file unusable, and the loader then refuses it.
    """
    result = FetchResult(entity_set=spec.name, prefix=prefix, mode=MODE_DELTA)
    key_property, values = extra_keys if extra_keys is not None else ("", [])
    try:
        if not key_property:
            raise ValueError("a by-key read needs the property to read by")
        if values:
            read = _read_keys(client, spec, list(values), key_property=key_property)
        else:
            read = _Read(expected=0)
            logger.info("%s: no %s value(s) to re-read", spec.name, key_property)
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        result.seconds = time.monotonic() - started
        logger.error("%s: fetch failed -- %s", spec.name, result.error)
        return result

    rows = read.rows
    result.rows = len(rows)
    result.requests = read.requests
    result.counted = read.expected
    result.order_by = read.order_by
    result.order_by_degraded = read.order_by_degraded
    result.unknown_properties = list(read.unknown_properties)
    result.columns = columns_of(spec, rows)
    result.duplicate_keys = read.duplicate_keys
    result.stable = result.duplicate_keys == 0
    shortfall = read.shortfall()
    if shortfall:
        result.stable = False
        result.error = shortfall

    try:
        result.bytes_written = _write_jsonl(storage, result.data_key, rows)
        _write_manifest(storage, prefix, spec, result, run_date)
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        logger.error("%s: fetched %d rows but could not land them -- %s", spec.name, result.rows, result.error)
        return result
    finally:
        result.seconds = time.monotonic() - started

    if not result.stable:
        logger.error(
            "%s: %d row(s), %d duplicate key(s)%s -- the by-key read lost rows. "
            "Landed at %s and marked unstable; it must not be loaded.",
            spec.name, result.rows, result.duplicate_keys,
            f"; {result.error}" if result.error else "", prefix,
        )
    logger.info(
        "%s: %d rows for %d %s value(s), %d bytes -> %s (%.1fs, by key)",
        spec.name, result.rows, len(values), key_property, result.bytes_written,
        result.data_key, result.seconds,
    )
    return result


def _fetch_where(
    spec: IngestSpec,
    *,
    client: SapClient,
    storage: Storage,
    run_date: date,
    prefix: str,
    started: float,
    where: str,
) -> FetchResult:
    """``fetch_set(..., where=...)``: the rows ``where`` selects and nothing
    else, landed as an increment. Never raises; never touches a mark.

    For a filter the manifest declares measured (``Delta.undated_filter``):
    sent past the client's guard like a measured window, with the same
    evidence -- $count against the rows read, and duplicate keys -- deciding
    whether the file may be loaded.
    """
    result = FetchResult(entity_set=spec.name, prefix=prefix, mode=MODE_DELTA)
    try:
        if not spec.pageable:
            raise ValueError("SAP does not page this set, so a filtered read cannot be trusted whole")
        expression = combine(spec.required_filter, where) or ""
        logger.info("%s: $filter=%s", spec.name, expression)
        read = _Read()
        read.absorb(client.read_all(spec.name, filter=expression, allow_unsupported_filter=True))
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        result.seconds = time.monotonic() - started
        logger.error("%s: fetch failed -- %s", spec.name, result.error)
        return result

    rows = read.rows
    result.rows = len(rows)
    result.requests = read.requests
    result.counted = read.expected
    result.order_by = read.order_by
    result.order_by_degraded = read.order_by_degraded
    result.unknown_properties = list(read.unknown_properties)
    result.columns = columns_of(spec, rows)
    result.duplicate_keys = count_duplicate_keys(rows, spec.identity_keys)
    result.stable = result.duplicate_keys == 0
    shortfall = read.shortfall()
    if shortfall:
        result.stable = False
        result.error = shortfall

    try:
        result.bytes_written = _write_jsonl(storage, result.data_key, rows)
        _write_manifest(storage, prefix, spec, result, run_date)
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        logger.error("%s: fetched %d rows but could not land them -- %s", spec.name, result.rows, result.error)
        return result
    finally:
        result.seconds = time.monotonic() - started

    if not result.stable:
        logger.error(
            "%s: %d row(s), %d duplicate key(s)%s -- the read lost rows. "
            "Landed at %s and marked unstable; it must not be loaded.",
            spec.name, result.rows, result.duplicate_keys,
            f"; {result.error}" if result.error else "", prefix,
        )
    logger.info(
        "%s: %d rows where %s, %d bytes -> %s (%.1fs)",
        spec.name, result.rows, where, result.bytes_written, result.data_key, result.seconds,
    )
    return result


def fetch_set(
    spec: IngestSpec,
    *,
    root: str,
    client: SapClient | None = None,
    storage: Storage | None = None,
    run_date: date | None = None,
    mode: str = MODE_FULL,
    since: str | None = None,
    parent_keys: list[str] | None = None,
    advance_watermark: bool = True,
    window_reads: WindowReads | None = None,
    extra_keys: tuple[str, list[str]] | None = None,
    keys_only: bool = False,
    number_window: int = 0,
    where: str | None = None,
) -> FetchResult:
    """Pull one entity set and land it. Never raises -- failures are returned.

    Returned rather than raised because ``--all`` must not stop at set 7 of 21:
    one service defect should cost that set, not the sweep.

    In delta mode, ``since`` is the lower bound of the set's own window (or,
    for a set with only parents, of every parent's); ``parent_keys`` is the
    union of the keys the parents' windows handed over, when the caller has
    already read them -- a sweep does, once per parent. Left None, both are
    resolved here from the watermark table. ``window_reads`` is the sweep's
    window cache: this set's own window read lands there, where the children
    that read keys through this set find it instead of reading it again.
    ``extra_keys`` is ``(property, values)``: rows of this set whose
    ``property`` is one of ``values``, read fifty at a time and unioned with
    the window -- how the refresh (``app.ingest.refresh``) brings back rows
    older than its window that are still open in the table. Delta mode only;
    a whole read has them already.

    ``keys_only`` reads ``extra_keys`` and nothing else: no window of its own,
    no parents, no watermark looked at or moved. Landed as an increment, so
    the load merges it. How the open-documents re-read
    (``app.ingest.open_docs``) and the sync audit (``app.ingest.sync_audit``)
    read rows by key, whatever their date. Off by default: every other caller
    reads exactly as before.

    ``number_window`` is a span of document numbers: for a set that declares
    a ``Delta.number_key``, a delta read also takes every row numbered at or
    above the highest number in our table less this span, dated or not (see
    "The number window" above). Zero, the default, reads nothing more; only
    the hourly sweep passes it.

    ``where`` reads the rows that filter selects and nothing else, landed as
    an increment like ``keys_only`` and never touching a mark: how the
    refresh reads a set's rows with no date (``Delta.undated_filter``),
    which no window returns. Only for a filter the manifest declares.
    """
    client = client or SapClient()
    storage = storage or get_storage()
    run_date = run_date or datetime.now(timezone.utc).date()
    prefix = prefix_for(spec, run_date=run_date, root=root)
    started = time.monotonic()

    if keys_only:
        return _fetch_keys_only(
            spec, client=client, storage=storage, run_date=run_date, prefix=prefix,
            started=started, extra_keys=extra_keys,
        )
    if where is not None:
        return _fetch_where(
            spec, client=client, storage=storage, run_date=run_date, prefix=prefix,
            started=started, where=where,
        )

    delta = spec.delta if mode == MODE_DELTA else None
    if mode == MODE_DELTA and delta is None:
        logger.info("%s: no delta declared, so this runs as a full pull.", spec.name)
        mode = MODE_FULL

    # The field this set's mark is measured on, whatever mode the read ends up
    # in. A full pull of a set that has a date of its own -- asked for, or
    # forced because there is no mark yet -- reads every row, and the latest
    # day seen is exactly where the next increment should start.
    mark_field = spec.delta.field if spec.delta is not None else None

    result = FetchResult(entity_set=spec.name, prefix=prefix, mode=mode)

    def go_full(reason: str) -> None:
        # The first increment has nothing to be incremental from. A FULL pull,
        # and marked as one: the file replaces the table rather than merging
        # into one that may not exist, and the short-read check applies.
        nonlocal delta, mode
        logger.info("%s: %s, so this delta run is a full pull.", spec.name, reason)
        delta = None
        result.mode = mode = MODE_FULL

    try:
        if delta is not None and delta.direct:
            result.since = since or window_start(spec, get_watermark(spec.name, delta.field or ""), today=run_date)
            if result.since is None:
                go_full("no watermark yet")
        elif delta is not None:
            result.since = since

        if delta is not None and delta.derived and parent_keys is None:
            for parent_name in delta.via:
                parent = spec_for(parent_name)
                window = None
                if has_window(parent):
                    # A set with only parents takes --since for all of them;
                    # one with a window of its own keeps --since for that.
                    window = (since if not delta.direct else None) or get_watermark(
                        parent.name, parent.delta.field or ""  # type: ignore[union-attr]
                    )
                result.parent_windows[parent.name] = window
            missing = [name for name, window in result.parent_windows.items() if window is None]
            if missing:
                # A parent with no mark (or no date at all) has no window, and
                # reading it whole to collect keys would be the whole child set
                # fifty keys at a time, slower than the full pull it pretends
                # to improve on.
                go_full(f"parent {', '.join(missing)} has no window to read keys by")
            else:
                keys: dict[str, None] = {}
                for parent_name, window in result.parent_windows.items():
                    for key in collect_parent_keys(
                        client, parent_name, delta.via_key or "", window,
                        window_reads=window_reads,
                    ):
                        keys.setdefault(key, None)
                parent_keys = list(keys)

        reads: list[_Read] = []
        if delta is None:
            reads.append(_read_whole(client, spec))
        else:
            if delta.direct:
                since_day = result.since or ""
                if window_reads is not None:
                    reads.append(window_reads.read_direct(client, spec, since_day))
                else:
                    reads.append(_read_direct(client, spec, since_day))
            if delta.derived:
                result.parent_keys = len(parent_keys or [])
                if parent_keys:
                    reads.append(_read_keys(client, spec, parent_keys))
                else:
                    logger.info(
                        "%s: %s handed over no changed %s, so there is nothing "
                        "to re-read through them.",
                        spec.name, ", ".join(delta.via), delta.via_key,
                    )
            if number_window > 0 and delta.direct and delta.number_key:
                # After the own window, which stays reads[0]: the mark is
                # measured on that read alone.
                numbered = _read_number_window(client, spec, number_window, result)
                if numbered is not None:
                    reads.append(numbered)
            if extra_keys is not None and extra_keys[1]:
                key_property, values = extra_keys
                logger.info(
                    "%s: re-reading %d row(s) by %s outside the window",
                    spec.name, len(values), key_property,
                )
                reads.append(_read_keys(client, spec, list(values), key_property=key_property))
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        result.seconds = time.monotonic() - started
        logger.error("%s: fetch failed -- %s", spec.name, result.error)
        return result

    rows = _union(spec, *reads) if len(reads) > 1 else (reads[0].rows if reads else [])
    result.rows = len(rows)
    result.requests = sum(r.requests for r in reads)
    expected = [r.expected for r in reads]
    result.counted = None if any(e is None for e in expected) else sum(e or 0 for e in expected)
    result.order_by = next((r.order_by for r in reads if r.order_by), ())
    result.order_by_degraded = any(r.order_by_degraded for r in reads)
    result.unknown_properties = sorted({p for r in reads for p in r.unknown_properties})
    result.columns = columns_of(spec, rows)

    # Duplicates are counted within each read, never across the union: the
    # parts of a delta overlap by design (see _union), while two copies of one
    # row inside a single read are direct evidence of rows lost in paging.
    #
    # identity_keys, not keys: CDPOS's declared key repeats once per field
    # changed in a document, so counting against it would condemn every correct
    # pull of that set as corrupt.
    result.duplicate_keys = sum(
        r.duplicate_keys if r.requests > 1 else count_duplicate_keys(r.rows, spec.identity_keys)
        for r in reads
    )
    result.stable = result.duplicate_keys == 0

    # A read that returns FEWER rows than SAP's own count for the same filter
    # lost rows, and until 2026-10-07 nothing caught it: the check compared
    # against a flag that only said whether $count had answered, so it fired
    # on an empty file and on nothing else, and deltas were exempt outright.
    #
    # POHistorySet was the live example -- 0 rows against a $count of 3,881 on
    # every sweep in late September. That would have landed an empty file,
    # passed the duplicate check perfectly, and told I13 that EKBE has no
    # goods receipts.
    for read in reads:
        shortfall = read.shortfall()
        if shortfall:
            result.stable = False
            result.error = shortfall
            break

    # Where the next increment would start, for a set with a date of its own.
    # Computed before the manifest is written so the file carries it; written
    # to the watermark table further down, and only past a successful landing.
    #
    # From the set's OWN window only, never from the rows its parents handed
    # over: those carry their own, older dates. On 2026-10-16 MARD's window
    # held nothing and the two rows MSEG's keys brought in were materials
    # created on 15 September, so the mark would have moved back a month --
    # and a material created in 2013 that moves today would have moved it
    # back thirteen years, to a window the next cycle reads whole every hour.
    # And never behind the window this read started from, whatever the rows
    # say: a mark only moves forward.
    if result.ok and mark_field is not None:
        own = reads[0].rows if (delta is not None and delta.direct) else rows
        candidate = highest(own, mark_field) if own else None
        floor = as_day(result.since)
        # A look-back (or a hand-given --since) starts the window behind the
        # stored mark on purpose; the mark itself still only moves forward.
        if spec.delta is not None and spec.delta.lookback_days:
            stored = as_day(get_watermark(spec.name, mark_field))
            if stored is not None and (floor is None or stored > floor):
                floor = stored
        if candidate is not None and floor is not None and date.fromisoformat(candidate) < floor:
            candidate = floor.isoformat()
        result.watermark = candidate

    try:
        result.bytes_written = _write_jsonl(storage, result.data_key, rows)
        _write_manifest(storage, prefix, spec, result, run_date)
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        logger.error(
            "%s: fetched %d rows but could not land them -- %s",
            spec.name, result.rows, result.error,
        )
        return result
    finally:
        result.seconds = time.monotonic() - started

    if not result.stable:
        # Landed anyway. The file is evidence of the defect, and deleting it
        # would leave nothing to diagnose; the manifest marks it unusable and
        # the loader refuses it.
        logger.error(
            "%s: %d row(s), %d duplicate key(s)%s -- the pull lost rows. "
            "Landed at %s and marked unstable; it must not be loaded.",
            spec.name, result.rows, result.duplicate_keys,
            f"; {result.error}" if result.error else "", prefix,
        )
    elif result.order_by_degraded:
        logger.warning(
            "%s: SAP refused the full key ordering; used %s. No rows lost this "
            "time, but that ordering is not unique.",
            spec.name, ", ".join(result.order_by),
        )

    # The candidate was recorded before the manifest was written (above), so
    # the file says where the next increment would start. Written to the
    # watermark table only now, past a successful landing, and only if this
    # call is trusted to. A sweep says no: it advances the mark itself, after
    # the rows are loaded and only once every child read through this set
    # has succeeded too.
    if advance_watermark and result.ok and result.watermark and mark_field:
        set_watermark(spec.name, mark_field, result.watermark, result.rows)
    elif result.watermark and mark_field:
        logger.info(
            "%s: watermark candidate %s=%s (not advanced here)",
            spec.name, mark_field, result.watermark,
        )

    logger.info(
        "%s: %d rows, %d bytes -> %s (%.1fs, %s)",
        spec.name, result.rows, result.bytes_written, result.data_key,
        result.seconds, result.mode,
    )
    return result


def columns_of(spec: IngestSpec, rows: list[dict]) -> list[str]:
    """Column order for the target table.

    Declared properties first, in the order the contract lists them, so the
    table reads the way SAP describes the entity rather than the way a dict
    happened to serialise. Anything present in the data but not in the contract
    is appended -- that is drift, and dropping it silently is how a new field
    goes unnoticed for a month.
    """
    declared = [p.name for p in spec.entity_set.properties]
    seen = set(declared)
    extra = [k for row in rows for k in row if k not in seen and not seen.add(k)]
    present = {k for row in rows for k in row}
    if extra:
        logger.warning(
            "%s: %d column(s) in the data but not in the contract: %s",
            spec.name, len(extra), ", ".join(sorted(extra)),
        )
    # Declared-but-absent columns are kept. The table then matches the contract
    # whether or not a given pull happened to return every field, which keeps
    # the shape stable across runs.
    missing = [name for name in declared if name not in present]
    if missing and rows:
        logger.info(
            "%s: %d declared column(s) absent from this pull: %s",
            spec.name, len(missing), ", ".join(missing),
        )
    return declared + extra


def _write_jsonl(storage: Storage, key: str, rows: list[dict]) -> int:
    """Write one JSON object per line. Returns bytes written.

    Encoded a row at a time rather than joined into one string: the largest set
    is modest today but the whole point of a streaming sink is not having to
    revisit this when it is not.
    """
    written = 0
    with storage.open_write(key) as sink:
        for row in rows:
            line = json.dumps(
                row, ensure_ascii=False, separators=(",", ":"), default=_json_default
            )
            encoded = (line + "\n").encode("utf-8")
            sink.write(encoded)
            written += len(encoded)
    return written


def _write_manifest(
    storage: Storage,
    prefix: str,
    spec: IngestSpec,
    result: FetchResult,
    run_date: date,
) -> None:
    delta = spec.delta
    payload = {
        "entity_set": spec.name,
        "service": spec.service,
        "target_table": spec.raw_table,
        "keys": list(spec.keys),
        # Provenance. These two tables hold MATERIAL-class change documents
        # rather than every change document in the client, and a reader who
        # does not know that will draw the wrong conclusion from a count.
        "required_filter": spec.required_filter,
        # What an increment was read by, so a disputed row can be traced to
        # the window that brought it in.
        "delta": (
            {
                "field": delta.field,
                "literal": delta.literal,
                "via": list(delta.via),
                "via_key": delta.via_key,
            }
            if delta is not None and result.is_delta
            else None
        ),
        "run_date": run_date.isoformat(),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "data_file": DATA_FILE,
        **{k: v for k, v in asdict(result).items() if k != "prefix"},
        # Spelled out rather than inferred by a reader: "can this file be
        # loaded" is the question the manifest exists to answer.
        "usable": result.ok,
        # And how: a delta file merges into the table, a full one replaces it.
        "load_strategy": "merge" if result.is_delta else "replace",
    }
    body = json.dumps(payload, indent=2, default=_json_default).encode("utf-8")
    with storage.open_write(f"{prefix}/{MANIFEST_FILE}") as sink:
        sink.write(body)


def read_manifest(storage: Storage, prefix: str) -> dict:
    """The run manifest for a landed fetch."""
    with storage.open_read(f"{prefix}/{MANIFEST_FILE}") as source:
        return json.loads(source.read().decode("utf-8"))
