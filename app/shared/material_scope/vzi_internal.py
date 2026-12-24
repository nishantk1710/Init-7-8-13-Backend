"""VZI's internal materials: ores and concentrates, not spares.

VZI asked (user review, 24 Dec 2026) for these to be left off the spares
screens. The list is one shared setting, ``VZI_INTERNAL_EXCLUDED_MATERIALS``
("plant:material" pairs, comma-separated), so every initiative reads the same
list. Each initiative decides where it applies it:

* I13 -- the Usage Pattern list.
* I7 -- the feature build (the one gate forecasting, inventory, OAR, reverse
  conversion and recommendations read from, so no ROP / max stock / OAR size /
  Stock Item to OAR is calculated for them), the stockout-risk usage table, and
  the recommendation reads (so a row written before the exclusion is hidden).

Material numbers are compared padding-insensitively: SAP's ALPHA conversion
left-pads all-numeric MATNRs to 18 characters, so ``2000000000`` and
``000000002000000000`` are the same material.
"""

from sqlalchemy import and_, false, not_, or_, true

from app.core.config import get_settings

Key = tuple[str, str]  # (material, plant)


def _unpadded(material: str) -> str:
    return material.lstrip("0") or material


def vzi_internal_materials() -> frozenset[Key]:
    """The setting as (material, plant) pairs, material unpadded. Bad items are skipped."""
    pairs: set[Key] = set()
    for item in get_settings().vzi_internal_excluded_materials.split(","):
        plant, _, material = item.strip().partition(":")
        if plant.strip() and material.strip():
            pairs.add((_unpadded(material.strip()), plant.strip()))
    return frozenset(pairs)


def is_vzi_internal(material: str, plant: str, excluded: frozenset[Key] | None = None) -> bool:
    """True when (material, plant) is on the list, whatever the material's padding."""
    pairs = vzi_internal_materials() if excluded is None else excluded
    return (_unpadded(material), plant) in pairs


def padded_forms(material: str) -> list[str]:
    """Every spelling of a material number, for an SQL ``IN`` clause.

    ALPHA pads only all-numeric MATNRs, so a material with letters has one."""
    if not material.isdigit():
        return [material]
    return sorted({_unpadded(material), _unpadded(material).zfill(18)})


def vzi_internal_condition(material_column, plant_column):
    """SQL: the row's (material, plant) is on the list, whatever the material's padding.

    ``false()`` when the list is empty, so ``not_vzi_internal`` then keeps everything."""
    drop = [and_(material_column.in_(padded_forms(m)), plant_column == p) for m, p in sorted(vzi_internal_materials())]
    return or_(*drop) if drop else false()


def not_vzi_internal(material_column, plant_column):
    """SQL: the row's (material, plant) is NOT on the list. ``true()`` when the list is empty."""
    condition = vzi_internal_condition(material_column, plant_column)
    return not_(condition) if vzi_internal_materials() else true()
