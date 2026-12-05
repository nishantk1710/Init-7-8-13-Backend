"""What SAP holds NOW for a material-plant's MRP type (DISMM), reorder point (MINBE) and max stock (MABST).

Read for the SAP adoption check from our copy of MARC, which the nightly OData refresh re-reads whole
(``MaterialPlantSet``). Resolved exactly the way staging resolves the same three fields
(``extract._stage_material_plants``): from ``n_marc``, and for a field ``raw_marc`` has no column for, from
``odata_material_plant`` -- so the adoption check and the recommendation's "current SAP" figures never read one
material-plant differently. Safety stock (EISBE) is not read: it is not part of adoption.

The one place the adoption check names raw tables (``tests/i7/test_boundaries.py``).
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.initiatives.i7.adapters.extract import MRP_FIELDS_FROM_ODATA, ODATA_MATERIAL_PLANT, _columns, _marc_gaps
from app.initiatives.i7.adapters.validation import clean
from app.normalise.matnr import pad

#: ``n_marc`` label -> the key it is returned under.
_LABELS: dict[str, str] = {
    "mrp_type": "mrp_type",
    "reorder_point": "minbe",
    "maximum_stock_level": "mabst",
}


class PlanningValuesReader:
    """Reads current MARC planning values one material-plant at a time, for one session.

    Which fields need the OData fallback depends on ``raw_marc``'s columns, not on the row, so it is decided once.
    """

    def __init__(self, session: Session) -> None:
        self._session = session
        self._gaps: set[str] | None = None
        self._odata_columns: dict[str, str] | None = None

    def _gap_labels(self) -> set[str]:
        if self._gaps is None:
            self._gaps = {label for label in _marc_gaps(self._session) if label in _LABELS}
        return self._gaps

    def _odata(self) -> dict[str, str]:
        if self._odata_columns is None:
            self._odata_columns = {name.lower(): name for name in (_columns(self._session, ODATA_MATERIAL_PLANT) or [])}
        return self._odata_columns

    def current(self, material: str, plant: str) -> dict[str, str | None] | None:
        """``{"mrp_type", "minbe", "mabst"}`` as SAP holds them now (text, blank as ``None``), or ``None`` when MARC
        has no row for the material-plant."""
        row = self._session.execute(
            text(
                "SELECT mrp_type, reorder_point, maximum_stock_level FROM n_marc "
                "WHERE material = :material AND plant = :plant"
            ),
            {"material": material, "plant": plant},
        ).mappings().first()
        if row is None:
            return None
        values = {key: clean(row[label]) for label, key in _LABELS.items()}
        gaps = self._gap_labels()
        if gaps:
            values.update(self._from_odata(material, plant, gaps))
        return values

    def _from_odata(self, material: str, plant: str, labels: set[str]) -> dict[str, str | None]:
        columns = self._odata()
        matnr, werks = columns.get("matnr"), columns.get("werks")
        selected = [(label, columns.get(MRP_FIELDS_FROM_ODATA[label].lower())) for label in sorted(labels)]
        selected = [(label, column) for label, column in selected if column is not None]
        if matnr is None or werks is None or not selected:
            return {}
        quote = self._session.get_bind().dialect.identifier_preparer.quote
        row = self._session.execute(
            text(
                "SELECT " + ", ".join(f"{quote(column)} AS {label}" for label, column in selected)
                + f" FROM {ODATA_MATERIAL_PLANT} WHERE {quote(werks)} = :plant AND {quote(matnr)} IN (:material, :padded)"
            ),
            # MaterialPlantSet pads a numeric MATNR to 18 characters; n_marc and I07 do not.
            {"plant": plant, "material": material, "padded": pad(material) or material},
        ).mappings().first()
        if row is None:
            return {}
        return {_LABELS[label]: clean(row[label]) for label, _ in selected}
