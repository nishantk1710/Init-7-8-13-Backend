"""Development-only policy fixtures. Never loaded by default.

Two policies live here, both unresolved in
:mod:`app.initiatives.i7.policy.unresolved`: the Criticality x Circuit
service-level matrix (Solution Design Rule 1) and the Max Stock strategy
(Rule 2). Both must come from a Vedanta sign-off, not from code, and both
should block rather than guess while unsigned. This module does not relax
either rule -- it gives local development a way to exercise the chain they
gate (LightGBM's target quantile, the Z-factor, safety stock, ROP, Max Stock,
and the OAR similarity-weighted estimate that can only borrow from donor
materials whose own Phase 5 calculation succeeded), while keeping each mock:

* out of the default construction path (``PolicyDocument()`` never calls
  this module; a caller must explicitly opt in),
* in a config file, not a code literal, so a reviewer sees the numbers were
  never actually chosen "in" the code, and
* clearly, unmissably labelled at every layer -- the YAML file says so, this
  module's docstring says so, and the resulting :class:`PolicyDocument`
  keeps ``status=DRAFT`` unless a caller separately marks it SIGNED, so
  :meth:`PolicyDocument.require_ready_for_recommendations` still blocks real
  recommendation output by default.

Each mock has its own opt-in flag (``I7_DEV_MOCK_SERVICE_LEVEL``,
``I7_DEV_MOCK_MAX_STOCK``) and neither is set anywhere but a developer's own
environment.

One thing a loaded mock *does* change is
:meth:`PolicyDocument.unresolved_policies`, which reports on the shape of the
document and therefore stops listing a policy once something fills it in.
``status`` is what keeps the two apart: it stays ``DRAFT``, nothing in the
codebase ever sets ``SIGNED``, and
:meth:`PolicyDocument.require_ready_for_recommendations` checks it first --
so a mock can never, on its own, make a document claim to be a signed
Vedanta decision.
"""

from pathlib import Path

import yaml

from app.initiatives.i7.contracts.enums import Criticality
from app.initiatives.i7.errors import ConfigurationError
from app.initiatives.i7.policy.unresolved import (
    MaxStockStrategy,
    ServiceLevelKey,
    ServiceLevelPolicy,
)

DEFAULT_MOCK_PATH = (
    Path(__file__).resolve().parents[4] / "config" / "dev" / "i7_service_level_matrix.yaml"
)

DEFAULT_MAX_STOCK_MOCK_PATH = (
    Path(__file__).resolve().parents[4] / "config" / "dev" / "i7_max_stock_strategy.yaml"
)


def load_mock_service_level_policy(path: Path | str | None = None) -> ServiceLevelPolicy:
    """Build a :class:`ServiceLevelPolicy` from the dev-fixture YAML.

    Raises :class:`ConfigurationError` if the file is missing or a key does
    not name one of the five ZMM065 tiers -- a typo here should fail loudly,
    not silently produce an empty (and therefore still-blocking) matrix.

    Not wired into :class:`app.initiatives.i7.policy.document.PolicyDocument`'s
    default construction. A caller opts in explicitly:

        policy = PolicyDocument(service_level=load_mock_service_level_policy())
    """
    source = Path(path) if path is not None else DEFAULT_MOCK_PATH
    if not source.is_file():
        raise ConfigurationError(
            f"mock service-level fixture not found at {source}. This file is "
            "development-only and is never required for the app to start."
        )

    with source.open("r", encoding="utf-8") as handle:
        document = yaml.safe_load(handle) or {}

    raw_matrix = document.get("service_level_by_criticality") or {}
    if not raw_matrix:
        raise ConfigurationError(
            f"{source} has no service_level_by_criticality section -- "
            "nothing to mock."
        )

    entries: list[tuple[ServiceLevelKey, float]] = []
    for raw_tier, level in raw_matrix.items():
        try:
            tier = Criticality(str(raw_tier).strip().upper())
        except ValueError as exc:
            raise ConfigurationError(
                f"{source}: {raw_tier!r} is not one of the five ZMM065 tiers "
                f"({', '.join(t.value for t in Criticality)})"
            ) from exc
        entries.append((ServiceLevelKey(criticality=tier), float(level)))

    return ServiceLevelPolicy(matrix=tuple(entries))


def load_mock_max_stock_policy(path: Path | str | None = None) -> MaxStockStrategy:
    """Build a :class:`MaxStockStrategy` from the dev-fixture YAML.

        DEV/TEST ONLY -- NOT VZI PRODUCTION POLICY

    The Max Stock counterpart of :func:`load_mock_service_level_policy`, and
    contained the same way. Solution Design Rule 2 requires the formula to be
    agreed with Vedanta and says the choice "is configuration, not a coding
    decision" -- so this selects an already-implemented strategy through the
    already-existing :class:`MaxStockStrategy` schema, and introduces no new
    algorithm. ``app.initiatives.i7.inventory.max_stock`` is untouched: the
    arithmetic is its existing, already-tested
    ``ReviewPeriodMaxStockStrategy`` (``Max = ROP + D_rate x T``).

    Raises :class:`ConfigurationError` if the file is missing, names a
    strategy that is not implemented, or keys a review period by something
    other than one of the five ZMM065 tiers -- a typo must fail loudly rather
    than silently yielding a policy that blocks (or, worse, one that computes
    under a strategy nobody chose).

    Not wired into :class:`~app.initiatives.i7.policy.document.PolicyDocument`'s
    default construction. A caller opts in explicitly:

        policy = PolicyDocument(max_stock=load_mock_max_stock_policy())
    """
    source = Path(path) if path is not None else DEFAULT_MAX_STOCK_MOCK_PATH
    if not source.is_file():
        raise ConfigurationError(
            f"mock Max Stock fixture not found at {source}. This file is "
            "development-only and is never required for the app to start."
        )

    with source.open("r", encoding="utf-8") as handle:
        document = yaml.safe_load(handle) or {}

    strategy = document.get("strategy")
    if not strategy:
        raise ConfigurationError(
            f"{source} names no strategy -- nothing to mock."
        )
    strategy = str(strategy).strip()

    # Checked against the implemented strategies rather than accepted on
    # trust: strategy_for() answers an unrecognised name with
    # NotConfiguredMaxStockStrategy, so a typo here would otherwise surface
    # as a silent "no Max Stock" thousands of rows later.
    from app.initiatives.i7.inventory.max_stock import STRATEGIES

    if strategy not in STRATEGIES:
        raise ConfigurationError(
            f"{source}: {strategy!r} is not an implemented Max Stock strategy "
            f"({', '.join(sorted(STRATEGIES))})"
        )

    raw_periods = document.get("review_period_months_by_criticality") or {}
    periods: list[tuple[Criticality, float]] = []
    for raw_tier, months in raw_periods.items():
        try:
            tier = Criticality(str(raw_tier).strip().upper())
        except ValueError as exc:
            raise ConfigurationError(
                f"{source}: {raw_tier!r} is not one of the five ZMM065 tiers "
                f"({', '.join(t.value for t in Criticality)})"
            ) from exc
        periods.append((tier, float(months)))

    if strategy == "review_period" and not periods:
        raise ConfigurationError(
            f"{source} selects the review-period strategy but supplies no "
            "review_period_months_by_criticality -- every material would "
            "report NOT_CONFIGURED, which is what the fixture exists to avoid."
        )

    return MaxStockStrategy(
        strategy=strategy, review_period_months=tuple(periods)
    )


DEFAULT_REVIEW_PERIOD_MONTHS = 1.0
"""The review period T, in months, the default policy uses for every tier: stock is reviewed monthly. Kept at 1 by
decision of the requester (2026-11-23). It is a code constant on purpose: ``T`` is part of what a stored Max was
calculated from, and a value that could be edited without a code change would not re-key a run."""

_REVIEW_PERIOD_TIERS = (Criticality.CRITICAL, Criticality.IMPACT, Criticality.INSURANCE, Criticality.NORMAL)
"""Every tier but OBSOLETE, which ``inventory/service.py`` short-circuits before Max Stock is reached."""


def default_max_stock_policy() -> MaxStockStrategy:
    """The Max Stock strategy every pipeline run uses unless the dev mock replaces it:
    the review-period strategy with ``T = DEFAULT_REVIEW_PERIOD_MONTHS`` (1 month) for every tier.

    ``Max = ceil(forecast_rate x (LT + T))`` while stock-item safety stock is deactivated. Used by
    :func:`default_policy` only: a bare ``PolicyDocument()`` still has no strategy, so nothing that builds one
    by hand changes."""
    return MaxStockStrategy(
        strategy="review_period",
        review_period_months=tuple((tier, DEFAULT_REVIEW_PERIOD_MONTHS) for tier in _REVIEW_PERIOD_TIERS),
    )


def oar_sizing_policy(settings=None):
    """``OarSizingPolicy`` from the ``I7_OAR_*`` settings: the method switch, its flags and the values a business sign-off owns.

    Everything else in the policy keeps its default. Shared by :func:`default_policy` and by the feature build, which
    reads the OAR lead-time default from it without taking on the rest of the deployed policy.
    """
    from app.core.config import get_settings
    from app.initiatives.i7.policy.thresholds import OarSizingPolicy

    settings = settings or get_settings()
    return OarSizingPolicy(
        method=settings.i7_oar_sizing_method,
        model_type=settings.i7_oar_model_type,
        shadow=settings.i7_oar_sizing_shadow,
        lightgbm_enabled=settings.i7_oar_lightgbm_enabled,
        lightgbm_model_version=settings.i7_oar_lightgbm_model_version.strip() or None,
        donor_fallback_enabled=settings.i7_oar_donor_fallback_enabled,
        order_cycle_months=settings.i7_oar_order_cycle_months,
        insurance_min_rop=settings.i7_oar_insurance_min_rop,
        insurance_min_max=settings.i7_oar_insurance_min_max,
        lead_time_default_days=settings.i7_oar_lead_time_default_days or None,
        criticality_review_roles=tuple(
            role.strip() for role in settings.i7_oar_criticality_review_roles.split(",") if role.strip()
        ),
    )


def default_policy():
    """The policy ``run_forecasting`` / ``run_inventory_calculations`` /
    ``run_oar_similarity`` / ``generate_recommendations`` fall back to when no
    caller supplies one -- still :class:`PolicyDocument` with an empty
    ``service_level`` and an unchosen ``max_stock`` in every environment,
    UNLESS ``Settings.i7_dev_mock_service_level`` or
    ``Settings.i7_dev_mock_max_stock`` is explicitly set (opt-in env vars,
    false everywhere by default including production; see
    ``I7_DEV_MOCK_SERVICE_LEVEL`` and ``I7_DEV_MOCK_MAX_STOCK`` in
    ``.env.example``).

    This is the one place the mocks reach a real pipeline run without a
    caller passing them in by hand -- and each still requires a developer to
    have deliberately flipped its own flag, so a production deployment (which
    never sets either) behaves exactly as it did before this function
    existed. The two flags are independent: the service-level mock alone
    unblocks safety stock and ROP, and the Max Stock mock alone unblocks
    nothing, because Max Stock is itself computed from ROP.

    **``policy_id`` changes to ``"i07-default-dev-mock"`` when the
    service-level mock is active** (Part 25). Without this, a DEV-mocked run
    and a real/unconfigured run would share the exact same identity --
    ``(feature_run_id, forecast_run_id, policy_id="i07-default",
    policy_version=1, formula_version)`` -- which is also
    ``i7_inventory_run``'s and ``i7_recommendation``'s own idempotency key
    (``uq_i7_inventory_run_inputs`` / ``uq_i7_recommendation_inputs``). A run
    already on file under that identity would then be silently reused
    instead of the mock ever taking effect (``run_inventory_calculations``
    read-path), or a second run under the same identity would fail outright
    on the unique constraint (``force=True`` does not help: it skips the
    read-side reuse check but still collides on insert). Giving the
    DEV-mocked policy its own id makes it a genuinely distinct, independently
    identified run -- coexisting with, never overwriting or being shadowed
    by, a real/unmocked one -- without touching the idempotency logic or the
    constraint itself. Only the service-level flag changes ``policy_id``:
    it is the one that changes ``service_level_status``/``safety_stock_status``
    at the inventory-calculation layer; the Max Stock mock does not need its
    own id for this same reason (Max Stock is computed from ROP, so its
    result already varies with whatever ROP the service-level mock produced,
    under the same run).
    """
    from app.core.config import get_settings
    from app.initiatives.i7.policy.document import PolicyDocument

    from app.initiatives.i7.policy.thresholds import SafetyStockPolicy

    settings = get_settings()
    # Safety stock is deactivated unless a flag turns it back on. Not part of policy_id: each stage keys its own
    # run identity on these flags (formula_version_for / algorithm_version_for), so flipping one flag does not
    # re-key the stages it does not touch.
    overrides = {
        "safety_stock": SafetyStockPolicy(
            stock_item_enabled=settings.i7_stock_item_safety_stock_enabled,
            oar_enabled=settings.i7_oar_safety_stock_enabled,
        ),
        "oar_sizing": oar_sizing_policy(settings),
    }
    if settings.i7_dev_mock_service_level:
        overrides["service_level"] = load_mock_service_level_policy()
        overrides["policy_id"] = "i07-default-dev-mock"
    # Review-period Max Stock with T = 1 month is the default. The dev mock (same values, read from its YAML) still
    # takes over when its flag is set, so a developer can change the periods without touching code.
    overrides["max_stock"] = (
        load_mock_max_stock_policy() if settings.i7_dev_mock_max_stock else default_max_stock_policy()
    )
    return PolicyDocument(**overrides)
