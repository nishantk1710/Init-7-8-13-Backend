"""AI-generated recommendation rationale, with a deterministic fallback.

    BuiltRecommendation
        -> structured prompt context (this module)
        -> app.core.prompts.complete_with_prompt (the existing prompt/model
           registry, itself calling app.core.ai.get_llm() -- the existing
           provider-agnostic gateway)
        -> rationale text + source

No provider SDK is imported here, and none is imported anywhere in
``app.initiatives.i7`` -- only ``app.core.ai``/``app.core.prompts``, exactly
as every other AI consumer in this codebase (I08, I13, the reservation
assistant) already does. Foundry/OpenAI-specific code stays inside
``app/integrations/ai/``.

**Rationale generation never blocks or fails recommendation calculation.**
Every failure mode -- unconfigured provider, timeout, provider error,
malformed response -- is caught here and answered with the existing
deterministic factors (``explanation.build_factors``), never a raised
exception and never an empty rationale. SS/ROP/Max are computed and
persisted by Phase 5/6 long before this module runs; a Foundry outage
cannot touch them.

**The LLM explains; it does not decide.** The prompt is built entirely from
values Phase 3/4/5/6 already computed (see ``_context_for``) -- demand
class, criticality, current/recommended SS/ROP/Max, OAR evidence. The model
is never asked to compute, adjust or approve a number, and its text is never
written back into any calculated field. ``rationale_source`` records whether
the text actually came from a configured provider (``AI_GENERATED``) or the
deterministic template (``DETERMINISTIC_FALLBACK``) -- the stub provider
(``LLM_PROVIDER=stub``, the default) counts as the fallback case: it always
succeeds but never used a real model, and claiming otherwise would be
exactly the "the model said so" provenance gap ``app.core.prompts`` exists
to prevent.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from app.core.ai import AIError
from app.core.prompts import complete_with_prompt
from app.initiatives.i7.recommendations import oar_reason

if TYPE_CHECKING:
    from app.initiatives.i7.recommendations.builder import BuiltRecommendation

logger = logging.getLogger(__name__)

RATIONALE_SOURCE_AI = "AI_GENERATED"
RATIONALE_SOURCE_FALLBACK = "DETERMINISTIC_FALLBACK"

_NORMAL_PROMPT_ID = "i07_recommendation_rationale"
_OAR_PROMPT_ID = "i07_oar_conversion_rationale"

_STUB_PROVIDER_NAME = "stub"
"""Matches ``app.integrations.ai.stub.StubProvider.name``. The stub always
"succeeds" (it never raises), but it did not consult a real model -- its
output must never be labelled AI_GENERATED."""


@dataclass(frozen=True)
class RationaleResult:
    text: str
    source: str
    """``AI_GENERATED`` or ``DETERMINISTIC_FALLBACK``."""

    model: str | None = None
    """The resolved deployment/model name, when the source is AI_GENERATED.
    ``None`` for a fallback -- there is no model to attribute the text to."""

    provider: str | None = None


def _fmt(value: Decimal | int | None) -> str:
    return "unknown" if value is None else str(value)


def _deterministic_text(factors: tuple) -> str:
    """The template-based rationale: one line per factor, so the reader sees
    one reason per bullet instead of a single run-on paragraph."""
    if not factors:
        return "No supporting reasons were worked out for this recommendation."
    return "\n".join(factor.detail for factor in factors)


def _normal_context(built: "BuiltRecommendation") -> dict[str, str]:
    """Prompt variables for ``i07_recommendation_rationale`` -- the same
    fields ``v1.md`` already names, read straight from the already-built
    recommendation, never recomputed."""
    return {
        "material": built.sap_material_number,
        "plant": built.sap_plant_code,
        "criticality": built.criticality or "unknown",
        "demand_pattern": built.demand_class or "unknown",
        "annual_consumption": _fmt(built.forecast_rate),
        "lead_time_days": _fmt(built.lead_time_days),
        "current_rop": _fmt(built.current_rop),
        "recommended_rop": _fmt(built.recommended_rop),
    }


def _oar_context(built: "BuiltRecommendation", draft: str | None = None) -> dict[str, str]:
    """Prompt variables for ``i07_oar_conversion_rationale`` (v4, the wording polish).

    The model is handed the DETERMINISTIC reason (``oar_reason.build_reason``: every sentence filled from the row and its trace) and may only
    reword it. It is told whether similar materials may be mentioned: only when the row was sized by ``similarity``. It never receives
    eligibility, a formula, or any number the draft does not already contain.
    """
    method = built.sizing_method_used or oar_reason.SIMILARITY
    rule = (
        "This estimate is borrowed from similar materials, so you may say so."
        if method == oar_reason.SIMILARITY
        else "This estimate comes from the material's own usage. Do NOT mention similar materials."
    )
    return {"draft": draft if draft is not None else oar_reason.build_reason(built), "similarity_rule": rule}


def blend_summary(built: "BuiltRecommendation") -> str:
    """The credibility-blend split written into the trace (``builder._blend_entries``), or ``""``."""
    for key, value in built.calculation_trace or ():
        if key == "blend_summary":
            return str(value)
    return ""


def generate_rationale(built: "BuiltRecommendation") -> RationaleResult:
    """The rationale for one recommendation, AI-generated when possible.

    Called once at recommendation-generation time (see
    ``service.generate_recommendations``), never per API GET -- an approver
    reading the same recommendation twice must see the same rationale, not a
    new model call each time.
    """
    is_oar = bool(built.is_oar)
    factors = built.factors

    if built.recommended_rop is None and built.recommended_safety_stock is None:
        # Nothing was actually computed for this material-plant (e.g. no
        # Phase 6 run has evaluated it yet -- see
        # ``builder.deferred_recommendation``). There is nothing for a model
        # to explain that the deterministic factors do not already say, so
        # this skips the AI call entirely rather than prompting a model with
        # an all-"unknown" context.
        return RationaleResult(
            text=_deterministic_text(factors), source=RATIONALE_SOURCE_FALLBACK
        )

    summary = blend_summary(built)
    if summary:
        # The blend states its own split, in numbers. A model asked to explain it would only blur that, so the
        # words are the deterministic ones (the card labels them "built from the figures", not "written by AI").
        return RationaleResult(text=summary, source=RATIONALE_SOURCE_FALLBACK)

    if is_oar:
        return _oar_rationale(built, factors)

    prompt_id = _NORMAL_PROMPT_ID
    context_fn = _normal_context

    try:
        context = context_fn(built)
        completion = complete_with_prompt(
            prompt_id,
            task="i07_recommendation_rationale",
            **context,
        )
    except AIError as exc:
        logger.info(
            "recommendation rationale: %s unavailable (%s), using deterministic fallback",
            prompt_id,
            type(exc).__name__,
        )
        return RationaleResult(
            text=_deterministic_text(factors), source=RATIONALE_SOURCE_FALLBACK
        )
    except Exception:
        # Any other failure -- a missing context key, an unexpected row
        # shape -- must still not block the recommendation. Logged with a
        # stack trace since this is not an expected AI-layer failure mode.
        logger.exception(
            "recommendation rationale: unexpected error building %s, using "
            "deterministic fallback",
            prompt_id,
        )
        return RationaleResult(
            text=_deterministic_text(factors), source=RATIONALE_SOURCE_FALLBACK
        )

    text = (completion.text or "").strip()
    if not text or completion.provider == _STUB_PROVIDER_NAME:
        # An empty/whitespace-only response is not a usable rationale, and
        # the stub is not a real model -- both fall back rather than being
        # mislabelled as AI_GENERATED.
        return RationaleResult(
            text=_deterministic_text(factors), source=RATIONALE_SOURCE_FALLBACK
        )

    return RationaleResult(
        text=text,
        source=RATIONALE_SOURCE_AI,
        model=completion.model,
        provider=completion.provider,
    )


def _oar_rationale(built: "BuiltRecommendation", factors: tuple) -> RationaleResult:
    """The OAR reason: the deterministic template, optionally smoothed by a model.

    The template is always the fallback and the source of every fact. A model's rewording replaces it only when it passes
    :func:`oar_reason.smoothing_is_safe` (no new number, no technical word, no similar materials unless the method is ``similarity``);
    otherwise the template stands, labelled as built from the figures.
    """
    method = built.sizing_method_used or oar_reason.SIMILARITY
    try:
        draft = oar_reason.build_reason(built)
    except Exception:
        logger.exception("oar reason template failed; using the deterministic factors")
        return RationaleResult(text=_deterministic_text(factors), source=RATIONALE_SOURCE_FALLBACK)
    fallback = RationaleResult(text=draft, source=RATIONALE_SOURCE_FALLBACK)
    try:
        completion = complete_with_prompt(
            _OAR_PROMPT_ID, task="i07_recommendation_rationale", **_oar_context(built, draft)
        )
    except AIError as exc:
        logger.info("oar reason: wording polish unavailable (%s), using the template", type(exc).__name__)
        return fallback
    except Exception:
        logger.exception("oar reason: unexpected error polishing the wording, using the template")
        return fallback
    text = (completion.text or "").strip()
    if not text or completion.provider == _STUB_PROVIDER_NAME:
        return fallback
    if not oar_reason.smoothing_is_safe(draft, text, method):
        logger.info("oar reason: the polished wording added something the template does not say, using the template")
        return fallback
    return RationaleResult(text=text, source=RATIONALE_SOURCE_AI, model=completion.model, provider=completion.provider)

