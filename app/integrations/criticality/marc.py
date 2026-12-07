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

Reads ``n_marc`` -- the normalise view -- so both the CSV delivery and the workbook load work.
If the delivery has no ``MAABC`` column the view has none either; that is reported as
"not loaded", never as an outage.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.core.criticality import (
    CriticalityNotConfiguredError,
    CriticalityNotLoadedError,
    CriticalityResult,
    CriticalitySource,
    parse_abc_indicator,
)
from app.core.db import DatabaseNotConfiguredError, get_sessionmaker
from app.core.logging import get_logger
from app.integrations.criticality.report_parser import material_key

logger = get_logger(__name__)

SOURCE_NAME = "marc"

NOT_LOADED = "MARC criticality (MAABC) not loaded"

#: Materials per round trip; SQL Server refuses a statement with more than 2,100 parameters.
_MANY_CHUNK = 1000


def _has_columns(session) -> bool:
    """Whether ``n_marc`` carries the ABC indicator at all. A missing view or column reads as not loaded."""
    try:
        columns = {column["name"] for column in inspect(session.get_bind()).get_columns("n_marc")}
    except SQLAlchemyError:
        return False
    return {"abc_indicator", "abc_indicator_text"} <= columns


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

        materials = sorted({material_key(key[0]) for key in wanted if (key[0] or "").strip()})
        # (material, plant) -> (code, text) of that plant's MARC row; and every distinct pair per material for the
        # plant-less ambiguity rule.
        by_material_plant: dict[tuple[str, str], tuple[str | None, str | None]] = {}
        by_material: dict[str, set[tuple[str | None, str | None]]] = {}
        loaded = True
        if materials:
            with self._session() as session:
                loaded = _has_columns(session)
                if loaded:
                    for start in range(0, len(materials), _MANY_CHUNK):
                        chunk = materials[start : start + _MANY_CHUNK]
                        names = {f"m{i}": value for i, value in enumerate(chunk)}
                        statement = text(
                            "SELECT material, plant, abc_indicator, abc_indicator_text FROM n_marc "
                            f"WHERE material IN ({', '.join(':' + name for name in names)})"
                        )
                        try:
                            rows = session.execute(statement, names).all()
                        except DBAPIError as exc:
                            session.rollback()
                            raise CriticalityNotConfiguredError(f"MARC criticality unreadable: {exc}") from exc
                        for stored, plant_code, code, label in rows:
                            pair = ((code or "").strip() or None, (label or "").strip() or None)
                            by_material_plant.setdefault((stored, (plant_code or "").strip()), pair)
                            by_material.setdefault(stored, set()).add(pair)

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
                pair = by_material_plant.get((stored, plant))
                reason = None if pair is not None else f"{material} not present at plant {plant} in MARC"
            else:
                pairs = by_material.get(stored, set())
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
                    "MARC criticality is not loaded: n_marc has no abc_indicator / abc_indicator_text. "
                    "The MARC delivery must include MAABC and TMABC."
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
