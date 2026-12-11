"""The approval chain endpoints are actually mounted on the application. A route that is written but never
included answers 404, and no test that calls the function directly would notice."""

from app.main import app


def test_both_chains_can_be_read_and_saved_through_the_api():
    paths = app.openapi()["paths"]
    methods = set(paths.get("/api/v1/i7/approval-chain/{kind}", {}))
    assert {"get", "post"} <= methods
    assert "put" not in methods  # every table this platform owns is append-only
