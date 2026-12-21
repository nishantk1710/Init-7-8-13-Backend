"""The OAR sizing interface: one input, one result, one method per class.

An OAR material that qualifies for Min-Max needs a proposed reorder point (ROP) and max stock. How they are worked out is
a switch (``PolicyDocument.oar_sizing.method``); each method is a class with the same two-line contract::

    sizer.size(MaterialContext, PolicyDocument) -> SizingResult

PURE: no database, no clock, no network. Everything a sizer reads arrives in the :class:`MaterialContext`; everything it
decides leaves in the :class:`SizingResult`. Specified in ``docs/i07_oar_sizing_methods.md``.

**Safety stock is not recommended by any method but ``similarity`` (which keeps what it did).** A sized result of
``oar_statistic`` or ``oar_model`` carries ``safety_stock = 0`` and the variability cover that sits INSIDE the ROP in its
trace as ``variability_cover``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Mapping, Sequence

if TYPE_CHECKING:  # pragma: no cover
    from app.initiatives.i7.oar.types import Neighbour
    from app.initiatives.i7.policy import PolicyDocument
    from app.initiatives.i7.recommendations.types import ConversionDecision

SERVICE_LEVEL_UNSET = "SERVICE_LEVEL_UNSET"
"""``blocking_reason`` when the service-level matrix is unsigned, or silent on this material's criticality. The same word
the recommendation builder uses for it."""

CRITICALITY_REVIEW = "CRITICALITY_REVIEW"
"""The action (and, beside a value, the review flag) for a CRITICAL / IMPACT / INSURANCE material whose own usage is too
thin to size it."""


class SizingStatus(StrEnum):
    SIZED = "SIZED"
    """A ROP and a max stock were worked out."""
    NOT_EVALUABLE = "NOT_EVALUABLE"
    """Nothing could be sized; ``blocking_reason`` says why. No value, never a guess."""
    CRITICALITY_REVIEW = "CRITICALITY_REVIEW"
    """No value on purpose: a reviewer decides whether this part is a production stopper (``action``)."""


@dataclass(frozen=True)
class MaterialContext:
    """Everything a sizer may read about one OAR material-plant.

    Built from a feature row with :meth:`from_feature`. The ``oar_*`` own-usage columns (``features.oar_window``) feed
    ``oar_statistic`` and ``oar_model``; ``neighbours`` feeds ``similarity``. A field a method does not read is simply
    ignored by it.
    """

    material: str
    plant: str
    criticality: str | None = None
    history_status: str | None = None
    conversion: "ConversionDecision | None" = None
    """The unchanged Min-Max eligibility verdict. ``similarity`` reads it for the history gate (an ELIGIBLE NO_HISTORY
    material is still sized); the own-usage methods do not."""

    # --- Own usage over the effective window (MaterialFeature.oar_*) ---
    history_tier: str | None = None
    age_source: str | None = None
    window_start: date | None = None
    window_months: int | None = None
    demand_months: int | None = None
    issue_events: int | None = None
    total_qty: Decimal | None = None
    mean_monthly_qty: Decimal | None = None
    std_monthly_qty: Decimal | None = None
    mean_nonzero_qty: Decimal | None = None
    std_nonzero_qty: Decimal | None = None
    adi: Decimal | None = None
    cv_squared: Decimal | None = None
    demand_pattern: str | None = None
    mean_issue_size: Decimal | None = None
    p75_issue_size: Decimal | None = None
    max_issue_size: Decimal | None = None
    issue_size_source: str | None = None
    lead_time_days: Decimal | None = None
    lead_time_source: str | None = None
    sigma_lead_time_days: Decimal | None = None
    unit_price: Decimal | None = None
    """MBEW moving price (a LightGBM feature, as a log; ``None`` is left missing, never guessed)."""

    monthly_qty: tuple[Decimal, ...] | None = None
    """The EFFECTIVE window's monthly net quantities, zeros included, each floored at 0, oldest first: the series the
    ``oar_*`` statistics were computed over (build it with ``features.oar_window.monthly_series``). ``oar_model`` fits it;
    ``None`` means "not loaded", and that sizer then falls back and says so."""

    # --- Similar materials (similarity only) ---
    neighbours: "Sequence[Neighbour]" = ()

    # --- The approved LightGBM artifact (oar_model only) ---
    lightgbm: Any = field(default=None, compare=False, repr=False)
    """The loaded, APPROVED artifact (``forecasting.lightgbm_model.OarArtifact``: saved gate passed and ``I7_OAR_LIGHTGBM_ENABLED``), or
    ``None``. Loaded once per run by the caller; a sizer never reads the database."""

    @classmethod
    def from_feature(
        cls,
        row: Any,
        *,
        neighbours: "Sequence[Neighbour]" = (),
        conversion: "ConversionDecision | None" = None,
        monthly_qty: tuple[Decimal, ...] | None = None,
        lightgbm: Any = None,
    ) -> "MaterialContext":
        """A context from a ``MaterialFeature`` row (or anything carrying its columns)."""

        def get(name: str) -> Any:
            return getattr(row, name, None)

        return cls(
            material=row.sap_material_number,
            plant=row.sap_plant_code,
            criticality=get("criticality"),
            history_status=get("history_status"),
            conversion=conversion,
            history_tier=get("oar_history_tier"),
            age_source=get("oar_age_source"),
            window_start=get("oar_window_start"),
            window_months=get("oar_window_months"),
            demand_months=get("oar_demand_months"),
            issue_events=get("oar_issue_events"),
            total_qty=get("oar_total_qty"),
            mean_monthly_qty=get("oar_mean_monthly_qty"),
            std_monthly_qty=get("oar_std_monthly_qty"),
            mean_nonzero_qty=get("oar_mean_nonzero_qty"),
            std_nonzero_qty=get("oar_std_nonzero_qty"),
            adi=get("oar_adi"),
            cv_squared=get("oar_cv_squared"),
            demand_pattern=get("oar_demand_pattern"),
            mean_issue_size=get("oar_mean_issue_size"),
            p75_issue_size=get("oar_p75_issue_size"),
            max_issue_size=get("oar_max_issue_size"),
            issue_size_source=get("oar_issue_size_source"),
            lead_time_days=get("oar_lead_time_days"),
            lead_time_source=get("oar_lead_time_source"),
            sigma_lead_time_days=get("oar_sigma_lead_time_days"),
            unit_price=get("unit_price"),
            monthly_qty=monthly_qty,
            neighbours=tuple(neighbours),
            lightgbm=lightgbm,
        )


@dataclass(frozen=True)
class SizingResult:
    """What a sizer decided for one material-plant."""

    status: SizingStatus
    method_requested: str
    method_used: str
    rop: int | None = None
    max_stock: int | None = None
    safety_stock: int | None = None
    """0 for a sized ``oar_statistic`` / ``oar_model`` result (not recommended, not shown as a value to approve);
    ``similarity`` keeps its own (``None`` while OAR safety stock is deactivated)."""
    model_type: str | None = None
    model_version: str | None = None
    """The artifact a model answered from (LightGBM). ``None`` for SES and SBA, which have none."""
    fallback_reason: str | None = None
    """Every step down the fallback chain, in order, ``;``-separated. ``None`` when the requested method answered."""
    confidence: str | None = None
    """``similarity``: the neighbour-based grade it always had. The own-usage methods: not graded in Phase 2."""
    history_tier: str | None = None
    demand_pattern: str | None = None
    lead_time_source: str | None = None
    age_source: str | None = None
    issue_size_source: str | None = None
    action: str | None = None
    blocking_reason: str | None = None
    detail: str | None = None
    review_flags: tuple[str, ...] = ()
    trace: Mapping[str, str] = field(default_factory=dict)

    @property
    def is_sized(self) -> bool:
        return self.status is SizingStatus.SIZED


class OarSizer(ABC):
    """One way of sizing an OAR material. Stateless: ``size`` depends only on its arguments."""

    method: str
    """The registry key, and the value of ``method_used`` in what it returns."""

    @abstractmethod
    def size(self, context: MaterialContext, policy: "PolicyDocument") -> SizingResult: ...
