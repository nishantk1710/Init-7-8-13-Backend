"""Item class: what kind of stock item a material is. MTART is an attribute here, never the component category.

The mapping is the Phase 0/1 reading of the production MTART values, from their descriptions and number series:

    ERSA  spare component            ZUSE  used item (every description starts USED)
    ZREP  repairable item            UNBW  scrap, waste and other non-stock
    HIBE  operating supply           FERT  finished product (concentrates)
    ROH   raw / mining consumable    KMAT  configurable material
    ZMPX  unknown custom type        HALB  semi-finished (ore)

Two things are deliberately NOT decided here:

* ZREP is not assumed to be a whole unit -- its descriptions are classified like any other.
* ROH is not excluded. Whether a class is classified or skipped is ``ClassifierOptions.skip_item_classes``; the
  default skips only the classes that are clearly not parts. Whether OAR should give any of them a Min/Max is a
  scope decision that belongs to the business and to OAR's scope rule, not to this module.

The existing OAR rule -- an OAR neighbour must share the target's MTART when both are known -- is untouched.
"""

from __future__ import annotations

from app.shared.material_classification import normalise
from app.shared.material_classification.types import ItemClass

MTART_ITEM_CLASS: dict[str, ItemClass] = {
    "ERSA": ItemClass.SPARE_COMPONENT,
    "ZREP": ItemClass.REPAIRABLE,
    "HIBE": ItemClass.OPERATING_SUPPLY,
    "ROH": ItemClass.RAW_MATERIAL,
    "ZUSE": ItemClass.USED_ITEM,
    "UNBW": ItemClass.SCRAP_WASTE,
    "FERT": ItemClass.FINISHED_PRODUCT,
    "KMAT": ItemClass.CONFIGURABLE,
    "HALB": ItemClass.SEMI_FINISHED,
    "ZMPX": ItemClass.UNKNOWN_CUSTOM,
}

DEFAULT_SKIPPED_ITEM_CLASSES = frozenset(
    {
        ItemClass.USED_ITEM,
        ItemClass.SCRAP_WASTE,
        ItemClass.FINISHED_PRODUCT,
        ItemClass.CONFIGURABLE,
        ItemClass.SEMI_FINISHED,
        ItemClass.PLACEHOLDER,
    }
)
"""Classes whose descriptions are not part names. They are not classified (LOW, no category) by default."""

_PLACEHOLDER_LEADS = frozenset({"DELETED"})
_CONDITION_CLASS = {"SCRAP": ItemClass.SCRAP_WASTE, "WASTE": ItemClass.SCRAP_WASTE, "USED": ItemClass.USED_ITEM}


def item_class_for(material_type: str | None, description: normalise.NormalisedDescription) -> ItemClass:
    words = [t.text for t in description.tokens if t.kind == normalise.WORD]
    if words and words[0] in _PLACEHOLDER_LEADS:
        return ItemClass.PLACEHOLDER

    mtart = (material_type or "").strip().upper()
    if not mtart:
        base = ItemClass.UNKNOWN
    else:
        base = MTART_ITEM_CLASS.get(mtart, ItemClass.UNKNOWN_CUSTOM)

    # The wording can reveal a scrap or used item filed under a part MTART; the reverse (a part filed as scrap)
    # is left to the MTART.
    if base in (
        ItemClass.SPARE_COMPONENT,
        ItemClass.REPAIRABLE,
        ItemClass.OPERATING_SUPPLY,
        ItemClass.RAW_MATERIAL,
        ItemClass.UNKNOWN,
        ItemClass.UNKNOWN_CUSTOM,
    ) and words and words[0] in _CONDITION_CLASS:
        return _CONDITION_CLASS[words[0]]
    return base
