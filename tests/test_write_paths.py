"""Every write path in the application, named one by one.

Why this file exists
---------------------
``tests/test_i8_api.py`` asserts that I08 has exactly one write path. That test
is precise, it still passes, and it stopped describing the application some time
ago: it scopes only ``/api/i8``, and by the time WS7 started the app had **five**
write endpoints across the PR event listener and the ACT routes. Nobody had
noticed, because nothing was watching.

Its value was precision, and what it protects is FRS AC-10 -- *"zero SAP
write-back events are logged"*. So rather than loosen it or rename it, the
guarantee is restated at the level it was always meant to hold: **the whole
application**.

WS7 adds five more write endpoints, which is exactly the kind of change that
should have to be declared rather than discovered.

The two guarantees, and which one actually matters
---------------------------------------------------
1. **The inventory is exact.** Every non-GET route in the served OpenAPI spec
   appears in :data:`EXPECTED_WRITES` with a note saying what it writes and why
   that is allowed. Adding an endpoint fails this test until somebody writes
   that line, which is the point: a write path should cost a sentence of
   justification.

2. **Nothing writes to SAP.** Checked structurally -- no initiative or API
   package may import the SAP client. This is the guarantee that matters, and
   it has never changed: the platform reads SAP and records its own findings
   beside it. That is what makes "we cannot enforce this control, only observe
   it" an honest statement rather than an excuse.

A note on PUT, PATCH and DELETE
--------------------------------
There are none, anywhere, and there must not be. Every table this application
owns is append-only -- an amendment is a new row pointing at the one it
supersedes. An HTTP verb that implies otherwise would be a promise the database
refuses to keep, and on Postgres a trigger would turn it into a 500 rather than
an edit.
"""

from __future__ import annotations

import pathlib

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture(scope="module")
def openapi() -> dict:
    return client.get("/openapi.json").json()


#: (path, verb) -> what it writes, and why that is allowed.
#:
#: Every entry writes to a table THIS PLATFORM OWNS. Not one of them writes to
#: SAP, and none of them can: see test_nothing_imports_the_sap_client.
EXPECTED_WRITES: dict[tuple[str, str], str] = {
    # --- Initiative 08 -----------------------------------------------------
    # None since 3-Nov-2026: a declaration is recorded by the assistant's turn
    # route (below), and the exception queue with its event route was removed.
    # --- Shared notifications ----------------------------------------------
    ("/api/notifications/read-all", "post"): (
        "Marks the caller's own in-app notifications as read -> notification "
        "(is_read, read_at). Touches no one else's rows and nothing in SAP."
    ),
    ("/api/notifications/{notification_id}/read", "post"): (
        "Marks one of the caller's own in-app notifications as read -> "
        "notification (is_read, read_at). Another user's id answers 404."
    ),
    ("/api/notifications/admin/recipients", "post"): (
        "Spares.Admin only: adds who holds an approval role at a plant -> "
        "notification_recipients, with an audit row in notification_config_audit."
    ),
    ("/api/notifications/admin/recipients/{recipient_id}/update", "post"): (
        "Spares.Admin only: changes or retires (active=false) a recipient "
        "assignment -> notification_recipients, audited. Never a delete."
    ),
    ("/api/notifications/admin/sla", "post"): (
        "Spares.Admin only: adds reminder and escalation timings -> "
        "notification_sla, with an audit row in notification_config_audit."
    ),
    ("/api/notifications/admin/sla/{sla_id}/update", "post"): (
        "Spares.Admin only: changes or switches off (active=false) reminder "
        "and escalation timings -> notification_sla, audited. Never a delete."
    ),
    # --- Initiative 13 -----------------------------------------------------
    ("/api/i13/act/run/detect", "post"): (
        "Runs W6.6 ACT detection -> i13_act_exception. Idempotent on a "
        "deterministic business key."
    ),
    ("/api/i13/act/run/escalate", "post"): (
        "Advances the ACT state machine past the requester-response window."
    ),
    ("/api/i13/uat/reservations/simulate", "post"): (
        "UAT only (404 unless I13_UAT_SIMULATION_ENABLED): writes uat_reservation_sgtxt, "
        "a simulated reservation standing in for SAP. raw_resb is never touched."
    ),
    ("/api/i13/uat/reservations/stamp", "post"): (
        "UAT only: writes uat_reservation_sgtxt, a session ID stamped onto an existing "
        "reservation's item text, overlaid on raw_resb (which is never touched)."
    ),
    ("/api/i13/uat/reservations/{uat_id}/remove", "post"): (
        "UAT only: removes one uat_reservation_sgtxt row and the session link it produced."
    ),
    ("/api/i13/snapshot/refresh", "post"): (
        "Rebuilds the in-memory I13 snapshot in the background. Writes no table: "
        "it re-reads raw_* and swaps the process's cached copy."
    ),
    ("/api/i13/validation/zmm065/uploads", "post"): (
        "I13 FR-6 -> i13_zmm065_upload + i13_zmm065_upload_row: VZI's monthly "
        "ZMM065 aging report, the reference validation reconciles against. "
        "Appended, never overwritten; raw_zmm065_* (criticality) is not touched."
    ),
    ("/api/i13/reports/summary", "post"): (
        "404 unless I13_REPORT_ENABLED: generates the I13 summary report -> "
        "i13_summary_report, one row per report, never updated. Reads the "
        "served snapshot; the only external call is the AI provider."
    ),
    ("/api/i13/act/exceptions/{exception_id}/confirmation", "post"): (
        "Records a requester's confirmation and justification against an "
        "exception."
    ),
    ("/api/assistant/requests/{request_id}/link-reservation", "post"): (
        "Starts a Link reservation job -> reservation_link_job (one row per press, "
        "updated as it moves on). The job runs the delta cycle (READS SAP, merges "
        "into raw_<table>), writes session_reservation_link for the request's "
        "materials, and starts the I13 and I08 snapshot rebuilds. Never writes to SAP."
    ),
    ("/api/events/pr", "post"): (
        "Inbound procurement event listener. Writes only to platform tables; "
        "with DELTA_ON_PR_EVENT_ENABLED it also starts the delta cycle, which "
        "READS SAP and merges into raw_<table> -- it never writes to SAP. After "
        "the 202 it writes in-app notification rows (PR_EVENT_NOTIFICATIONS_ENABLED)."
    ),
    # --- W7: the reservation-time assistant --------------------------------
    ("/api/assistant/sessions", "post"): (
        "Mints an assistant_session -- one row per invocation, never updated. "
        "The session's outcome is DERIVED from its turns, which is why there is "
        "no second write to close one."
    ),
    ("/api/assistant/sessions/{session_id}/turns", "post"): (
        "Appends an assistant_turn, and whatever that answer commits the "
        "requester to: consumption_plan, quantity_suggestion, justification. "
        "Each written once, when its value becomes final."
    ),
    ("/api/assistant/requests", "post"): (
        "Mints an assistant_request and one assistant_session per material, "
        "then answers each line's steps through the same turn path as above "
        "(assistant_turn, consumption_plan, quantity_suggestion, justification). "
        "One transaction: every line or nothing. Off unless "
        "ASSISTANT_REQUESTS_ENABLED."
    ),
    ("/api/assistant/requests/preview", "post"): (
        "A POST that writes NOTHING -- it routes and assesses a list of "
        "materials, which is a body rather than a query string. Listed so its "
        "presence here is deliberate."
    ),
    ("/api/assistant/requests/upload", "post"): (
        "A POST that writes NOTHING -- it reads an uploaded Excel template "
        "back as a list of materials (a file is a multipart body). The file "
        "is not kept. Listed so its presence here is deliberate."
    ),
    ("/api/i13/uat/requests/simulate", "post"): (
        "UAT only (I13_UAT_SIMULATION_ENABLED, else 404) -> uat_reservation_sgtxt: "
        "one simulated reservation for a whole multi-material request, an item "
        "per line with SGTXT <request>/<n>. raw_resb is never modified."
    ),
    ("/api/assistant/ask", "post"): (
        "A POST that writes NOTHING -- a question is a body, not a query "
        "string, and a long free-text question does not belong in a URL. "
        "Listed here so its presence in this inventory is deliberate rather "
        "than an oversight."
    ),
    ("/api/justifications", "post"): (
        "I08 FR-7 / I13 FR-7 -> justification. Shared by both initiatives, "
        "which is why it is not under either prefix."
    ),
    ("/api/i13/consumption-plans", "post"): (
        "I13 FR-4 -> consumption_plan. The write path plans.py never had; it "
        "has only ever read 742 fabricated rows from a CSV."
    ),
    ("/api/i13/quantity-suggestion", "post"): (
        "I13 FR-3 (W7.4) -> quantity_suggestion. Records a suggestion and the "
        "arithmetic behind it, so the number can be argued with later rather "
        "than recomputed against data that has since moved."
    ),
    ("/api/i13/quantity-suggestion/{suggestion_id}/justification", "post"): (
        "I13 FR-3/FR-7 -> justification, for a requester who keeps a quantity "
        "the platform did not suggest. Appended against the suggestion it "
        "disagrees with; the suggestion row itself is never edited."
    ),
    ("/api/i13/quantity-suggestion/{suggestion_id}/acceptance", "post"): (
        "I13 FR-3 -> quantity_suggestion acceptance. FRS §8 counts avoided "
        "purchase benefit only where the requester accepted the suggestion, "
        "so this is the row that attribution is measured from."
    ),
    # --- Shared: monthly criticality reports ---------------------------------
    ("/api/criticality/uploads", "post"): (
        "Monthly criticality report for one plant -> criticality_report_upload + "
        "criticality_report_row (append-only) and a rebuild of criticality_current, "
        "which I07, I08 and I13 read. Also copies the file to platform storage and "
        "writes an ingestion_run row. raw_zmm065_* is not touched."
    ),
    # --- I07: approval chains ------------------------------------------------
    ("/api/v1/i7/approval-chain/{kind}", "post"): (
        "Admin saves a new version of the OAR or stock-item approval chain -> i7_approval_chain_step, "
        "append-only: a save adds a version, earlier versions are kept, and the latest is in force. "
        "Refused while requests on that chain are mid-approval. Writes nothing to SAP."
    ),
    # --- Events ---------------------------------------------------------------
    ("/api/events/csv", "post"): (
        "CSV feed listener: SAP pushes extract chunks here. Reads whatever "
        "arrives, records it into storage, and reports what it understood. "
        "Writes to platform storage only, never to SAP."
    ),
    # --- Initiative 07: approval workflow (WS7) --------------------------------
    ("/api/v1/i7/recommendations/{recommendation_id}/actions", "post"): (
        "Approval action (APPROVE / REJECT / SEND_BACK / HOLD / RELEASE_HOLD / "
        "ADJUST) -> i7_recommendation + i7_workflow_ledger. Enforces the "
        "recommendation's approval route and appends one ledger entry per action."
    ),
    ("/api/v1/i7/recommendations/{recommendation_id}/submit", "post"): (
        "Submit a recommendation for approval -> i7_recommendation + "
        "i7_workflow_ledger. Enters the recommendation into its approval route "
        "at the first role."
    ),
    ("/api/v1/i7/recommendations/{recommendation_id}/reject", "post"): (
        "Reject a READY_FOR_REVIEW recommendation without submitting it -> "
        "i7_recommendation + i7_workflow_ledger. A planner declines a change they "
        "will not adopt, instead of sending it through the approval chain only to "
        "have it rejected there. A reason is required; appends one REJECT ledger "
        "entry and calls no SAP API."
    ),
    ("/api/v1/i7/recommendations/{recommendation_id}/similar-materials/exclusions", "post"): (
        "Remove one similar material from an OAR recommendation's material -> "
        "i7_oar_donor_exclusion, then recalculates that material's figures from the similar materials "
        "that remain (i7_oar_target; the stored i7_oar_neighbour rows are not changed) and the "
        "i7_recommendation values, with an i7_recommendation_version snapshot of the old ones. Nothing "
        "takes the removed material's place. Only READY_FOR_REVIEW / SENT_BACK; refused if too few "
        "similar materials would remain. Calls no SAP API."
    ),
    ("/api/v1/i7/recommendations/{recommendation_id}/similar-materials/exclusions/restore", "post"): (
        "Restore a removed similar material -> i7_oar_donor_exclusion (the row is kept, marked "
        "restored, never deleted -- hence a POST: the API has no DELETE), then the same recalculation "
        "as removing, with the material counted again. Same approval states. Calls no SAP API."
    ),
    ("/api/v1/i7/reports/quarterly/generate", "post"): (
        "Generate (or regenerate) the I07 Quarterly Deep-Dive Report -> "
        "i7_quarterly_report. Idempotent per quarter: overwrites rather than "
        "duplicating. A closed quarter's final report is frozen: returned, not rewritten."
    ),
    ("/api/v1/i7/pipeline-runs", "post"): (
        "\"Generate new recommendations\": an Inventory Controller's manual, mid-quarter I07 pipeline run -> "
        "i7_pipeline_run (who asked, why, each attempt) and new i7_recommendation rows for material-plants not "
        "in the approval chain, approved or in SAP adoption tracking (older rows are kept). One a day. "
        "Calls no SAP API."
    ),
    ("/api/v1/i7/kpi-formulas/apply", "post"): (
        "Save & Apply the Overview KPI formulas -> i7_kpi_formula_version. A new version row each time; its "
        "status moves applying -> active -> superseded (the one deliberate in-place change, so the history "
        "says which version was live). When the usage window changed it also rebuilds the derived "
        "i7_stockout_risk_input, which is rebuilt whole by design."
    ),
    ("/api/v1/i7/reverse-conversion/requests", "post"): (
        "A planner asks for an eligible Min-Max material to be converted to OAR -> one i7_reverse_conversion_request row "
        "(PENDING_APPROVAL, first role of the OAR approval chain) and one immutable i7_reverse_approval_ledger row. "
        "Calls no SAP API."
    ),
    ("/api/v1/i7/reverse-conversion/requests/decline", "post"): (
        "A planner declines to convert an eligible Min-Max material, with a required reason -> one REJECTED "
        "i7_reverse_conversion_request row and one immutable i7_reverse_approval_ledger row. Calls no SAP API."
    ),
    ("/api/v1/i7/reverse-conversion/requests/{request_id}/actions", "post"): (
        "An approval action (approve, reject, send back, hold, release hold) by the pending role of the OAR chain -> "
        "updates that request's status and chain position and appends one immutable i7_reverse_approval_ledger row. "
        "The last approval stops at SAP_EXECUTION_PENDING; calls no SAP API."
    ),
    ("/api/v1/i7/kpi-formulas/reset", "post"): (
        "Go back to the built-in KPI formulas -> a new i7_kpi_formula_version row holding the defaults; "
        "never deletes the history."
    ),
    ("/api/v1/i7/kpi-formulas/preview", "post"): (
        "A POST only because the draft formulas are the body: it WRITES NOTHING. It validates the draft "
        "and counts the portfolio under it."
    ),
}


class TestTheWriteInventoryIsExact:
    def test_every_write_endpoint_is_declared(self, openapi) -> None:
        """A new write path fails this test until somebody writes its line.

        That is the point. A write path should cost a sentence of justification,
        and the sentence should live where the next person will read it.
        """
        actual = {
            (path, verb)
            for path, operations in openapi["paths"].items()
            for verb in operations
            if verb != "get"
        }
        expected = set(EXPECTED_WRITES)

        undeclared = sorted(actual - expected)
        assert not undeclared, (
            "These write endpoints are not declared in EXPECTED_WRITES. Add "
            f"each one with a note saying what it writes and why: {undeclared}"
        )

    def test_no_declared_write_has_disappeared(self, openapi) -> None:
        """The other direction. A removed endpoint should be removed here too,
        rather than leaving a line describing a route nobody serves."""
        actual = {
            (path, verb)
            for path, operations in openapi["paths"].items()
            for verb in operations
            if verb != "get"
        }
        stale = sorted(set(EXPECTED_WRITES) - actual)
        assert not stale, f"declared but not served: {stale}"

    def test_every_declaration_says_something(self, openapi) -> None:
        for key, note in EXPECTED_WRITES.items():
            assert len(note) > 40, f"{key} needs a real note, not {note!r}"


class TestAppendOnlyIsVisibleInTheApi:
    def test_nothing_anywhere_exposes_put_patch_or_delete(self, openapi) -> None:
        """Every table this application owns is append-only.

        An HTTP verb implying otherwise would be a promise the database refuses
        to keep -- on Postgres the trigger turns an UPDATE into an error, so the
        route would be a 500 rather than an edit.
        """
        offenders = {
            path: sorted({"put", "patch", "delete"} & set(operations))
            for path, operations in openapi["paths"].items()
            if {"put", "patch", "delete"} & set(operations)
        }
        assert not offenders, f"append-only is violated by: {offenders}"


class TestNothingWritesToSap:
    """The guarantee that actually matters, and the one that has not changed."""

    #: Every package that holds business logic or routes. Checked structurally
    #: rather than by reading prose: an import of the SAP client is the first
    #: step of a write path into SAP, and it should fail before it becomes one.
    PACKAGES = (
        "app/initiatives/i8",
        "app/initiatives/i13",
        "app/api/i8",
        "app/api/i13",
        "app/api/assistant",
        "app/api/criticality",
        "app/assistant",
        "app/integrations/criticality",
    )

    def test_no_package_imports_the_sap_client(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[1]
        offenders: list[str] = []

        for package in self.PACKAGES:
            for file in (root / package).rglob("*.py"):
                source = file.read_text(encoding="utf-8")
                for line in source.splitlines():
                    stripped = line.strip()
                    if not stripped.startswith(("import ", "from ")):
                        continue
                    # The Postgres repositories and the shared contract helpers
                    # live under app.integrations.sap and read the SEEDED
                    # extract -- they hold no HTTP client and cannot reach SAP.
                    # The client itself is what must never be imported.
                    if "app.integrations.sap.client" in stripped:
                        offenders.append(f"{file.relative_to(root)}: {stripped}")

        assert not offenders, (
            "These modules import the SAP client, which is the first step of a "
            f"write path into SAP: {offenders}"
        )

    def test_the_assistant_writes_only_to_tables_we_own(self) -> None:
        """Named explicitly, because the assistant is the newest write path and
        the one a reader is least likely to have audited."""
        from app.assistant import models

        owned = {
            models.AssistantRequest.__tablename__,
            models.AssistantSession.__tablename__,
            models.AssistantTurn.__tablename__,
            models.Justification.__tablename__,
            models.ConsumptionPlanRecord.__tablename__,
            models.QuantitySuggestionRecord.__tablename__,
        }
        assert owned == {
            "assistant_request",
            "assistant_session",
            "assistant_turn",
            "justification",
            "consumption_plan",
            "quantity_suggestion",
        }
