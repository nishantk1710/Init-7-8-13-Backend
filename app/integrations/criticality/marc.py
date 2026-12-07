"""Criticality from the MARC table itself -- ``MAABC`` (code) and ``TMABC`` (text).

VZI keeps each material-plant's criticality on the plant data (MARC) as the ABC indicator:

    A Critical   B Impact   C Normal   D Dormant   I Insurance   K Capital   O Obsolete

``MAABC`` is the letter and ``TMABC`` its description. SAP's December 2026 transport added the
last two (D and K) -- the ZMM065 reports have never carried them. Reading MARC directly means
nobody uploads a monthly report any more: the value is whatever SAP holds today, and it reaches
the table with the nightly MARC refresh.

**Per material-plant**, like every provider here: the same material can carry different tiers at
Black Mountain and Gamsberg. A lookup without a plant is answered only when the material is
unambiguous across plants.

**Blank is Normal** (``parse_abc_indicator``): a MARC row whose code and text are both empty is
SAP saying nothing, which VZI reads as NORMAL. A code that is present but not one of the seven
(``Z``, ``G``, ``X``, ``Y`` in the first delivery) is *not* coerced -- it answers "no tier" with
the reason. There is no fallback to the ZMM065 reports.

**A MARC row that is absent is not Normal.** Only an existing row with nothing in the field is.
Absent answers "no tier", so a material the extract never delivered is never
silently given a service level.

**A delivery without the field is "not loaded", not "all Normal".** The ``n_marc`` view resolves a column SAP did
not deliver to NULL, which row by row looks exactly like "blank in SAP". So MARC criticality counts as loaded only
when at least one row carries an MAABC or TMABC value; until then every answer is "no tier" with :data:`NOT_LOADED`.

**Read once, never filtered in SQL.** On Azure SQL ``n_marc`` is a view that normalises the material number, so a
``WHERE material IN (...)`` cannot use an index: each batch scanned the whole view, and the I07 pipeline's ~68 batches
(67k materials) stalled for over an hour on non-prod (7 Dec 2026). MARC is therefore read whole in one plain query --
the Materials list's approach -- held for :data:`CACHE_SECONDS`, and every lookup is answered from memory.

Reads ``n_marc`` -- the normalise view -- so both the CSV delivery and the workbook load work.
If the delivery has no ``MAABC`` column the view has none either; that is reported as
"not loaded", never as an outage.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.criticality import (
    CriticalityNotConfiguredError,
    CriticalityNotLoadedError,
    CriticalityResult,
    CriticalitySource,
    CriticalityTier,
    parse_abc_indicator,
)
from app.core.db import DatabaseNotConfiguredError, get_sessionmaker
from app.core.logging import get_logger
from app.integrations.criticality.report_parser import material_key
from app.shared.plant_scope import IN_SCOPE_PLANTS

logger = get_logger(__name__)

SOURCE_NAME = "marc"

NOT_LOADED = "MARC criticality (MAABC) not loaded"

def _has_columns(session) -> bool:
    """Whether MARC criticality is loaded: ``n_marc`` has the ABC indicator columns *and* at least one row carries
    a value in them. The view turns an undelivered column into NULL, so the columns existing proves nothing."""
    try:
        columns = {column["name"] for column in inspect(session.get_bind()).get_columns("n_marc")}
    except SQLAlchemyError:
        return False
    if not {"abc_indicator", "abc_indicator_text"} <= columns:
        return False
    statement = (
        select(text("1"))
        .select_from(text("n_marc"))
        .where(
            text(
                "LTRIM(RTRIM(COALESCE(abc_indicator, ''))) <> '' "
                "OR LTRIM(RTRIM(COALESCE(abc_indicator_text, ''))) <> ''"
            )
        )
        .limit(1)
    )
    try:
        return session.execute(statement).first() is not None
    except DBAPIError:
        session.rollback()
        return False


# --- One whole read of MARC, shared by every lookup -----------------------------------------------------------

#: How long a whole read of MARC's criticality is served before it is read again (the Materials list's interval).
CACHE_SECONDS = 10 * 60

#: A plain read of the whole view -- no filter on the material, which the view cannot index.
_ALL_QUERY = """
    SELECT material, plant, abc_indicator, abc_indicator_text
    FROM n_marc
    WHERE material <> '' AND plant <> ''
"""

_Pair = tuple[str | None, str | None]


@dataclass(frozen=True)
class _MarcRead:
    """MARC's code and text per material-plant, as read once."""

    #: ``(material as stored, plant) -> (code, text)``.
    by_material_plant: dict[tuple[str, str], _Pair]
    #: ``material_key(material) -> {plant: (code, text)}``, for lookups by any spelling of the number.
    by_key: dict[str, dict[str, _Pair]]


@dataclass(frozen=True)
class MarcEntry:
    """One material-plant's criticality as MARC states it."""

    #: ``None`` when MARC carries a code the platform does not recognise.
    tier: CriticalityTier | None
    #: MAABC as delivered, ``None`` when blank.
    code: str | None
    #: Both MAABC and TMABC were blank, so the tier is NORMAL by VZI's rule.
    blank_in_sap: bool


_lock = threading.Lock()
_read_cache: _MarcRead | None = None
_entries_cache: dict[tuple[str, str], MarcEntry] | None = None
_expires_at = 0.0


def _marc(session: Session) -> _MarcRead | None:
    """The whole of MARC's criticality, read once per :data:`CACHE_SECONDS`. ``None`` when MARC carries none."""
    global _read_cache, _entries_cache, _expires_at
    with _lock:
        if _read_cache is not None and time.monotonic() < _expires_at:
            return _read_cache
        if not _has_columns(session):
            return None
        try:
            rows = session.execute(text(_ALL_QUERY)).all()
        except DBAPIError as exc:
            session.rollback()
            raise CriticalityNotConfiguredError(f"MARC criticality unreadable: {exc}") from exc
        by_material_plant: dict[tuple[str, str], _Pair] = {}
        by_key: dict[str, dict[str, _Pair]] = {}
        for material, plant, code, label in rows:
            stored, plant_code = (material or "").strip(), (plant or "").strip()
            pair = ((code or "").strip().upper() or None, (label or "").strip() or None)
            by_material_plant.setdefault((stored, plant_code), pair)
            by_key.setdefault(material_key(stored), {}).setdefault(plant_code, pair)
        _read_cache = _MarcRead(by_material_plant=by_material_plant, by_key=by_key)
        _entries_cache, _expires_at = None, time.monotonic() + CACHE_SECONDS
        logger.info("MARC criticality read: %d material-plants", len(by_material_plant))
        return _read_cache


def _entry(pair: _Pair) -> MarcEntry:
    code, label = pair
    return MarcEntry(tier=parse_abc_indicator(code, label), code=code, blank_in_sap=code is None and label is None)


def all_entries(db: Session) -> dict[tuple[str, str], MarcEntry]:
    """``(material, plant) -> MarcEntry`` for every MARC row at the platform's plants, by the same rule as
    :class:`MarcCriticalitySource` and from the same single read.

    Raises :class:`CriticalityNotLoadedError` when MARC carries no criticality at all.
    """
    global _entries_cache
    read = _marc(db)
    if read is None:
        raise CriticalityNotLoadedError(NOT_LOADED)
    with _lock:
        if _entries_cache is None or _read_cache is not read:
            _entries_cache = {
                key: _entry(pair) for key, pair in read.by_material_plant.items() if key[1] in IN_SCOPE_PLANTS
            }
        return _entries_cache


def clear_cache() -> None:
    global _read_cache, _entries_cache, _expires_at
    with _lock:
        _read_cache, _entries_cache, _expires_at = None, None, 0.0


class MarcCriticalitySource(CriticalitySource):
    """Reads ``n_marc.abc_indicator`` / ``abc_indicator_text``. Read-only."""

    name = SOURCE_NAME

    def get(self, sap_material_number: str, sap_plant_code: str | None = None) -> CriticalityResult:
        key = (sap_material_number, sap_plant_code)
        return self.get_many([key])[key]

    def get_many(
        self, keys: Iterable[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], CriticalityResult]:
        wanted = list(dict.fromkeys(keys))
        if not wanted:
            return {}

        read: _MarcRead | None = None
        if any((key[0] or "").strip() for key in wanted):
            with self._session() as session:
                read = _marc(session)
        loaded = read is not None

        results: dict[tuple[str, str | None], CriticalityResult] = {}
        for key in wanted:
            material = (key[0] or "").strip()
            plant = (key[1] or "").strip() or None
            if not material:
                results[key] = CriticalityResult(
                    sap_material_number=key[0],
                    sap_plant_code=key[1],
                    tier=None,
                    source=self.name,
                    reason="no material number given",
                )
                continue

            stored = material_key(material)
            pair: tuple[str | None, str | None] | None = None
            if not loaded:
                reason: str | None = NOT_LOADED
            elif plant is not None:
                pair = read.by_key.get(stored, {}).get(plant)
                reason = None if pair is not None else f"{material} not present at plant {plant} in MARC"
            else:
                pairs = set(read.by_key.get(stored, {}).values())
                tiers = {parse_abc_indicator(*p) for p in pairs}
                if not pairs:
                    reason = f"{material} not present in MARC"
                elif len(tiers) == 1:
                    pair, reason = next(iter(pairs)), None
                else:
                    labels = sorted(t.value if t else "unrecognised" for t in tiers)
                    reason = (
                        f"{material} carries differing tiers across plants ({', '.join(labels)}); "
                        "pass a plant to resolve it"
                    )

            tier = None
            if pair is not None:
                tier = parse_abc_indicator(*pair)
                if tier is None:
                    reason = f"unrecognised MARC criticality code {pair[0] or pair[1]!r}"
                    logger.warning("MARC criticality %r for material %s is not a known tier.", pair[0] or pair[1], material)

            results[key] = CriticalityResult(
                sap_material_number=material,
                sap_plant_code=plant,
                tier=tier,
                source=self.name,
                reason=reason,
            )
        return results

    def check_connection(self) -> None:
        with self._session() as session:
            if not _has_columns(session):
                raise CriticalityNotLoadedError(
                    "MARC criticality is not loaded: no MARC row carries MAABC / TMABC. "
                    "The MARC delivery must include them."
                )

    def _session(self):
        try:
            return get_sessionmaker()()
        except DatabaseNotConfiguredError as exc:
            raise CriticalityNotConfiguredError(
                "Criticality needs the database that holds MARC. Set DATABASE_URL."
            ) from exc
        except SQLAlchemyError as exc:  # pragma: no cover - driver-level failure
            raise CriticalityNotConfiguredError(f"MARC source unusable: {exc}") from exc
