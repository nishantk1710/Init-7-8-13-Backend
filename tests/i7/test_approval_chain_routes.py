"""The approval chain endpoints are actually mounted on the application (a route that is written but never
included answers 404, and no test that calls the function directly would notice)."""

from app.main import app


def _methods(path: str) -> set[str]:
    found: set[str] = set()
    for route in app.routes:
        if getattr(route, "path", None) == path:
            found |= set(route.methods or ())
    return found


def test_both_chains_can_be_read_and_saved_through_the_api():
    for kind in ("oar", "stock"):
        methods = _methods(f"/api/v1/i7/approval-chain/{{kind}}")
        assert {"GET", "PUT"} <= methods, kind
