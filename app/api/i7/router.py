"""The I07 API router: mounted once, at ``/api/v1/i7`` (see
``app.api.router``).

The exception-to-response mapping for ``ApiError`` (the consistent
``{"error": {"code", "message", "details"}}`` envelope) is registered on the
application itself in ``app.main`` -- FastAPI exception handlers are
app-level, not per-router -- so it applies uniformly to every I07 route
without any route formatting its own error body.
"""

from fastapi import APIRouter

from app.api.i7 import (
    adoption,
    approval_chain,
    approval_events,
    approval_history,
    approvals,
    health,
    kpi_formulas,
    pipeline_runs,
    recommendations,
    reports,
    reverse_conversion,
    reverse_conversion_excel,
    reverse_conversion_requests,
    runs,
    sizing,
)

router = APIRouter(prefix="/v1/i7")

router.include_router(health.router)
# adoption.router before recommendations.router: GET /recommendations/adoption
# (adoption's own list route) would otherwise be swallowed by
# recommendations.py's GET /recommendations/{recommendation_id}, which binds
# "adoption" as a recommendation_id -- FastAPI matches included routers'
# routes in registration order.
router.include_router(adoption.router)
# sizing.router before recommendations.router, for the same reason: /recommendations/criticality-downgrades must not be
# read as a recommendation id.
router.include_router(sizing.router)
router.include_router(recommendations.router)
router.include_router(approvals.router)
router.include_router(approval_chain.router)
router.include_router(approval_history.router)
# /approval-events is a literal path directly under the router root, so
# recommendations.py's /recommendations/{recommendation_id} can never read it
# as an id, and registration order relative to that router does not matter.
router.include_router(approval_events.router)
router.include_router(runs.router)
# /pipeline-runs, a distinct prefix from runs.py's /runs -- so registration
# order between the two does not matter. Order WITHIN pipeline_runs.py does,
# and is handled there: /pipeline-runs/latest is declared before
# /pipeline-runs/{run_id}, or "latest" would be parsed as an id.
router.include_router(pipeline_runs.router)
# reports.py's paths are all under /reports/quarterly/... -- no collision
# with runs.py's /runs/... or recommendations.py's /recommendations/...
# prefixes, so registration order relative to those routers does not matter.
# Order WITHIN reports.py itself does, and is verified there: the list route
# is declared before the /{quarter} routes, and /generate and
# /{quarter}/status|export are declared before the catch-all /{quarter}, so
# "quarterly" (with nothing after it), "generate", "status" and "export" are
# never swallowed as a quarter value.
router.include_router(reports.router)
# /kpi-formulas is its own prefix; nothing else under /v1/i7 can read it as an id.
router.include_router(kpi_formulas.router)
# /reverse-conversion (Min-Max -> OAR recommendations) is its own prefix and shares no code with the
# OAR -> Min-Max conversion, so registration order against recommendations.router does not matter.
router.include_router(reverse_conversion.router)
# Its Excel export (needs the recommendation table for the working-capital flag, so it is a file of its own).
router.include_router(reverse_conversion_excel.router)
# Its requests and approvals: /reverse-conversion/requests, a literal sub-prefix of the same prefix.
router.include_router(reverse_conversion_requests.router)
