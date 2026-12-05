"""SAP adoption reconciliation API schema.

Computed on read from ``app.initiatives.i7.recommendations.adoption``, then
persisted to ``i7_sap_adoption`` as a side effect (FR-9's "recommendation
ledger") -- see ``app/api/i7/adoption.py``. Read-only towards SAP: adoption is
decided from SAP's current MARC values (the nightly copy), not from change
history (CDHDR/CDPOS). The fields added for that (``already_satisfied``,
``outcome_note``, ``first_partial_on``, ``adopted_on``) are additive; the
status values are the same four as before.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class AdoptionFieldRow(BaseModel):
    """One field an adoption check looked at: what was approved, what SAP held
    before and holds now, and when it changed."""

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    expected: str | None = None
    before: str | None = None
    now: str | None = None
    changed_on: date | None = None
    changed_time: str | None = None
    days_after: int | None = None
    """Whole days from approval (else the recommendation date) to the change."""

    matched: bool | None = None
    """``None`` when SAP recorded nothing about this field."""
    toward: bool | None = None
    """Not the approved value, but moved from ``before`` in the recommended direction: what makes a field partial.
    Directional, with no tolerance band."""
    direction: str | None = None
    """``up`` / ``down``: which way the recommendation asked the field to move; ``None`` for no move asked."""


class AdoptionValueSet(BaseModel):
    """A reorder point and max stock, each with its Value change against SAP's values at generation.

    Value change is ``unit_price * (before - value)`` -- the same rule and sign as the Recommendations page: positive
    releases working capital, negative ties more up, 0 is no change. ``None`` means it could not be worked out (no
    price, or a value missing), never 0. The two figures are not added together: both measure the same stock."""

    model_config = ConfigDict(frozen=True)

    rop: Decimal | None = None
    max_stock: Decimal | None = None
    rop_value_change: Decimal | None = None
    max_stock_value_change: Decimal | None = None


class AdoptionValues(BaseModel):
    """The values behind one adoption check, and what each set of them is worth.

    ``system_recommended`` and ``sap_now`` are kept apart on purpose: the first is what the pipeline proposed, the
    second what SAP actually holds."""

    model_config = ConfigDict(frozen=True)

    unit_price: Decimal | None = None
    """The price the recommendation was generated with."""
    currency: str | None = None
    """``"ZAR"`` when the value changes are stated in ZAR (a ZAR price, or NAD at 1:1); ``None`` when the price's
    currency is unknown or cannot be stated in ZAR."""
    before: AdoptionValueSet
    """SAP's values when the recommendation was generated -- the baseline every value change is measured from."""
    system_recommended: AdoptionValueSet
    """What the pipeline generated, before any approver adjustment."""
    approved: AdoptionValueSet
    """What was handed to SAP -- the target adoption is checked against. The same as ``system_recommended`` unless an
    approver adjusted it (``adjusted``)."""
    adjusted: bool = False
    sap_now: AdoptionValueSet | None = None
    """What SAP's MARC holds now; ``None`` before the hand-over (SAP is not read yet) or with no MARC row."""


class AdoptionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    status: str
    """ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED / UNKNOWN -- exactly Phase 7's
    ``AdoptionStatus`` values, never collapsed to a generic failure."""

    expected: dict[str, str]
    observed: dict[str, str]
    matched_fields: list[str]
    mismatched_fields: list[str]
    detail: str

    check_type: str = ""
    fields: list[AdoptionFieldRow] = []
    approved_on: date | None = None
    """The day the final approval handed the recommendation to SAP -- the start of the monitoring window
    (the field keeps its name for the frontend). ``None`` until then."""
    window_ends_on: date | None = None
    """``approved_on`` plus the policy's monitoring window (``AdoptionPolicy.monitoring_window_days``, 7 days)."""
    window_open: bool = True
    pending: bool = False
    """UNKNOWN while the tracking window is still open (or not yet started) -- waiting for SAP."""

    is_conversion_adoption: bool = False
    """Whether this result is the OAR to Stock item conversion check (MRP type to a
    configured Min-Max type, with the approved MINBE and MABST) rather than a stock item check --
    distinct concepts (see ``adoption.py``'s two evaluator functions), never
    conflated. A caller must not read a parameter-adoption ADOPTED/UNKNOWN
    result as evidence about conversion adoption or vice versa."""
    already_satisfied: bool = False
    """SAP already held the approved values when the recommendation was made, so no SAP change was needed. ``status``
    is then ADOPTED (the existing values are kept); this says why."""
    outcome_note: str | None = None
    """``ALREADY_SATISFIED``, ``AWAITING_REFRESH`` (the window is over, waiting for a MARC refresh after it) or
    ``NO_MARC_ROW``; ``None`` otherwise."""
    first_partial_on: date | None = None
    """The first night partial adoption was detected."""
    adopted_on: date | None = None
    """The first night full adoption was detected (from the nightly MARC copy; SAP's exact change time is not known)."""
    values: AdoptionValues | None = None
    """Recommended and SAP-adopted values with their Value change. ``None`` for a Stock item to OAR check."""


class AdoptionListItem(BaseModel):
    """One recommendation's adoption result, for the portfolio-wide list."""

    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    sap_material_number: str
    sap_plant_code: str
    description: str | None = None
    """The material's short text from staging (MAKT); ``None`` when staging has none."""
    recommendation_type: str = "STOCK_ITEM"
    """``STOCK_ITEM`` (reorder point / max stock change), ``OAR_TO_STOCK`` (OAR material converting to Min-Max) or
    ``STOCK_TO_OAR`` (Min-Max material converting to OAR) -- the same three the Recommendations page switches between."""
    status: str
    is_conversion_adoption: bool
    detail: str
    check_type: str = ""
    fields: list[AdoptionFieldRow] = []
    approved_on: date | None = None
    window_ends_on: date | None = None
    window_open: bool = True
    pending: bool = False
    already_satisfied: bool = False
    """SAP already held the approved values when the recommendation was made, so no SAP change was needed. ``status``
    is then ADOPTED (the existing values are kept); this says why."""
    outcome_note: str | None = None
    """``ALREADY_SATISFIED``, ``AWAITING_REFRESH`` (the window is over, waiting for a MARC refresh after it) or
    ``NO_MARC_ROW``; ``None`` otherwise."""
    first_partial_on: date | None = None
    """The first night partial adoption was detected."""
    adopted_on: date | None = None
    """The first night full adoption was detected (from the nightly MARC copy; SAP's exact change time is not known)."""
    values: AdoptionValues | None = None
    """Recommended and SAP-adopted values with their Value change. ``None`` for a Stock item to OAR check."""


class AdoptionListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[AdoptionListItem]
    total: int
    page: int
    page_size: int


class AdoptionStatusCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    count: int


class AdoptionSummary(BaseModel):
    """Adoption counts over every recommendation with a value (the newest
    one for each material-plant, optionally for one plant).

    ``total_evaluated`` is that whole set, not only the ones someone has
    opened. ``unknown_count`` (shown as Pending) counts only recommendations approved by every role and handed to
    SAP that have no result yet; ``not_reviewed_count`` those nobody has reviewed. Recommendations in the approval
    chain, returned or rejected are in neither, so the counts need not add up to ``total_evaluated``."""

    model_config = ConfigDict(frozen=True)

    total_evaluated: int
    by_status: list[AdoptionStatusCount]
    adopted_count: int
    partially_adopted_count: int
    not_adopted_count: int
    unknown_count: int
    """Pending: approved by every role and handed to SAP, with no SAP result yet -- waiting on the SAP side. A
    recommendation still in review or in the approval chain is not counted here."""
    not_reviewed_count: int = 0
    """Not reviewed: nobody has reviewed it yet (``READY_FOR_REVIEW`` / ``NOT_EVALUABLE``, the Pending Review group).
    Recommendations in the approval chain, returned or rejected are in neither this nor ``unknown_count``, so the
    status counts do not add up to ``total_evaluated``."""
    adoption_rate_percentage: float | None
    """``(adopted_count + partially_adopted_count) / known_count * 100``,
    where ``known_count = total_evaluated - unknown_count`` -- i.e. the rate
    among recommendations SAP evidence actually exists for. ``None`` when
    ``known_count`` is 0 (including when every evaluated row is UNKNOWN, the
    current state of this extract) -- an all-UNKNOWN portfolio must never
    report a 0% rate, which would misrepresent "nothing observed yet" as
    "observed and none adopted".

    The built-in rule; Calculation > SAP Adoption can change it, and then this is that formula x 100."""
    counted_as_adopted: int | None = None
    """What the Adopted card counts: ``adopted_count`` by default, or the user's own formula (for example
    adopted + partially adopted). ``None`` when the formula cannot be worked out."""
