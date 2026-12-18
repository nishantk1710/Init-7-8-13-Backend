"""Request and response models for /api/assistant.

camelCase on the wire, snake_case in Python, via the same alias generator the
I08 schemas use -- the frontend consumes both and should not have to remember
which module a field came from.

One shape rule worth stating: **quantities are strings.** A Decimal serialised
as a JSON number goes through a float on the way back in, and 2.1 returns as
2.0999999999999996. These values reach an append-only record that a compliance
engine reads, so they travel as text and are parsed as Decimals.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field as PydanticField
from pydantic.alias_generators import to_camel


class AssistantModel(BaseModel):
    """Base: snake_case in Python, camelCase on the wire."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# --- the conversation ------------------------------------------------------


class ChoiceModel(AssistantModel):
    value: str
    label: str
    description: str | None = None


class FieldModel(AssistantModel):
    name: str
    label: str
    type: str
    required: bool
    options: list[ChoiceModel] = []
    help_text: str | None = None
    default: Any = None


class StepModel(AssistantModel):
    """One thing the assistant says, and what it expects back.

    ``facts`` is the assessment card rendered above the question. ``footnote``
    holds the caveats -- shown under the question rather than folded into it,
    because a sentence that hedges every clause is unreadable.
    """

    id: str
    kind: Literal["message", "choice", "form", "terminal"]
    prompt: str
    choices: list[ChoiceModel] = []
    fields: list[FieldModel] = []
    facts: dict[str, Any] | None = None
    footnote: str | None = None
    session_id: str | None = None


class StartSessionRequest(AssistantModel):
    """What the BAdI pop-up (or the platform) sends to open the assistant.

    Note what is **not** here: who is operating the assistant. That identity is
    taken from the caller -- today an ``X-Actor-Id`` header, tomorrow an Entra
    token -- and never from the body. A session whose *author* is self-declared
    is not an audit record.

    ``requestedFor`` is not an exception to that rule. It names the person the
    part is for, typed by whoever is operating the assistant, and it lands in a
    different column from the author for exactly that reason.

    Note also what is **no longer** here: ``quantity``. The number that matters
    is the planned quantity captured inside the conversation, against a stated
    purpose and a window. Asking for one at the door was asking the same question
    twice, and the answer given first was the one nobody had thought about.
    """

    material_id: str = PydanticField(max_length=40)
    plant: str = PydanticField(max_length=8)
    department: str | None = PydanticField(
        default=None,
        max_length=64,
        description=(
            "Which department the part is for -- the requester's, not the "
            "operator's -- as its 5-digit code (e.g. 10100) from VZI's "
            "department list; see GET /assistant/departments. From the "
            "platform it must be on that list. Optional: the BAdI pop-up "
            "carries a material and a plant and may not supply this, so a "
            "session opened from SAP legitimately has none, and is never "
            "refused over it."
        ),
    )
    department_note: str | None = PydanticField(
        default=None,
        max_length=200,
        description=(
            "Optional free text about the department, typed beside the code "
            "(a section, a crew, who it is on behalf of). Stored as typed; "
            "never checked against the list."
        ),
    )
    requested_for: str | None = PydanticField(
        default=None,
        max_length=128,
        description=(
            "Who the part is for, as typed by whoever is operating the "
            "assistant. Free text and NOT identity -- nobody verified it. "
            "Optional for the same reason department is."
        ),
    )
    origin: Literal["BADI", "PLATFORM"] = "PLATFORM"


class RoutingModel(AssistantModel):
    """Why this material got the flow it got -- or got none.

    Served even when no session was minted. A requester who sees nothing asks
    why, and "the assistant has nothing to say about this part" is an answer.
    """

    flow: Literal["i08", "i13", "none"]
    material_id: str
    plant: str
    eighty_series: bool
    material_scope: str
    mrp_type: str | None = None
    """MARC's DISMM -- the I13 OAR rule since 21 Nov 2026: ``ND`` or ``PD`` is OAR."""
    mrp_controller: str | None = None
    """MARC's DISPO -- shown only, no longer part of the OAR rule."""
    also_matched: str | None = None
    reason: str


class MaterialMatchModel(AssistantModel):
    """One material at one plant that a typed fragment could mean."""

    material_id: str
    description: str | None = None
    plant: str
    plant_name: str | None = None
    flow_hint: Literal["i08", "i13", "none"]
    mrp_type: str | None = None
    """MARC's DISMM, which the I13 half of ``flow_hint`` was read from."""


class MaterialSearchResponse(AssistantModel):
    """The opener's suggestions. ``flowHint`` is a hint; the router decides."""

    items: list[MaterialMatchModel]
    note: str


class DepartmentModel(AssistantModel):
    """One department code, its name, and the plants the list gives it."""

    code: str
    name: str | None = None
    """From VZI's department list. Null for a code the list does not name."""
    plants: list[str]
    primary: bool
    """Show it before anything is typed. False: offer it on search only."""


class DepartmentListResponse(AssistantModel):
    """The opener's department codes, the asked-for plant's first."""

    plant: str | None = None
    items: list[DepartmentModel]
    loaded: bool
    """False while the list is still loading or could not be read: ``items``
    is then empty and the opener accepts any 5-digit code."""


class NarrativeModel(AssistantModel):
    """A model-written sentence, and the prompt behind it.

    The provenance is not optional decoration. This programme is human-gated and
    audited, and "the model said so" is not an acceptable account of where a
    sentence came from -- so the prompt id, its version and the deployment travel
    with the text to whoever is reading it.
    """

    text: str
    prompt_id: str | None = None
    prompt_version: int | None = None
    model: str | None = None


class StartSessionResponse(AssistantModel):
    """``session`` and ``step`` are null together, and only when out of scope.

    That is a **200**, not an error. The assistant has no opinion about a
    consumable, and minting a session to record silence would fill an
    append-only table with it.
    """

    routing: RoutingModel
    session_id: str | None = None
    expires_at: datetime | None = None
    step: StepModel | None = None
    narrative: NarrativeModel | None = None
    """The model-written phrasing of the advice, where one was served.

    Null whenever the narrative layer is off, unconfigured or failed -- all of
    which are normal. It is served **beside** ``step.facts`` and never instead of
    them: the deterministic assessment is the answer of record, and a client that
    rendered this in its place would be showing phrasing where a number belongs.

    It was stored on the session from the day the narrative was written and never
    returned here, so nobody in a live conversation had ever seen one. Only the
    trace showed it, to whoever read the audit record afterwards -- which is the
    one person it was not written for."""


class AnswerRequest(AssistantModel):
    """The answer to the current step.

    A free-form map because a form step's fields are defined by the script, not
    by this schema. It is validated against the step it answers
    (``app.assistant.turns.validate``), which is the only place that knows what
    was asked.
    """

    answer: dict[str, Any] = {}


class AnswerResponse(AssistantModel):
    session_id: str
    step: StepModel


# --- reading a session back ------------------------------------------------


class TurnModel(AssistantModel):
    sequence: int
    step_id: str
    step_kind: str
    question: str
    answer: dict[str, Any] | None = None
    actor: str
    answered_at: datetime


class PlanModel(AssistantModel):
    """A captured consumption plan.

    ``reservationNumber`` is null until FR-8 links it, which is the normal state
    and not a gap: the assistant runs while the reservation is being created, so
    it has no number yet.

    ``sessionId`` is the plan's origin, and FR-4 is explicit that a plan is
    stored *against* it -- "traceability from a plan back to the advice that
    shaped it". It was stored on the record and left off this model, so a caller
    reading a plan could not reach the conversation that produced it even though
    the list route already filters by it. With the reservation link blocked on
    ``RESB.BEDNR``, this is currently the ONLY link a plan has to anything.
    """

    id: str
    session_id: str
    material: str
    material_description: str | None = None
    """MAKT / ZMM065 name, where either has one -- see app.shared.material_names."""
    plant: str
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    #: MARA-MEINS, the material's base unit: what every quantity on the row is
    #: counted in -- filled by ``with_material_names`` (app.shared.material_facts).
    unit: str | None = None
    purpose: str
    planned_quantity: str
    window_start: date | None = None
    window_end: date | None = None
    cost_centre: str | None = None
    order_number: str | None = None
    status: str
    reservation_number: str | None = None
    reservation_item: str | None = None
    captured_by: str
    captured_at: datetime
    linked_reservations: list["LinkedReservationModel"] = []
    """Reservations whose item text (SGTXT) carries this plan's session ID.
    ``reservationNumber`` shows the first of them when the plan has none of its
    own."""

    # Acquired vs plan for this one plan (I13 ``plans.plan_outcomes``). Filled
    # by the I13 plan list only, and left null there while no snapshot is
    # available -- null means "not measured", not "nothing issued".
    matched_reservations: list[str] | None = None
    """``rsnum/rspos`` of every reservation item counted for this plan: its
    SGTXT links, else the ones required inside its window."""
    issued_quantity: str | None = None
    """Issued against ``matchedReservations`` (MSEG by reservation, net of
    reversals)."""
    acquired_vs_plan_status: str | None = None
    acquired_vs_plan_variance_quantity: str | None = None


class LinkedReservationModel(AssistantModel):
    """A reservation item whose SGTXT names the session (session_reservation_link).

    ``note`` is set only on a multi-material request's line, when what was
    typed deserves a second look (a wrong or missing ``/n``, or a line the
    requester declined that was reserved anyway)."""

    reservation_number: str
    reservation_item: str
    material: str
    plant: str
    source: str
    """``SGTXT`` from the loaded extract, or ``UAT_SGTXT`` from the UAT overlay."""
    sgtxt: str | None = None
    first_seen_at: datetime
    note: str | None = None


#: A line's (or a request's) place in SAP's HOD approval -- app.assistant.rr_approval.
ApprovalStatus = Literal["not_raised", "pending", "rejected", "approved", "reserved", "cancelled"]
LevelState = Literal["approved", "rejected", "pending", "waiting", "skipped", "not_required"]


class ApprovalLevelModel(AssistantModel):
    """One HOD level of a line, as SAP records it on the reservation request item."""

    level: int
    state: LevelState
    """``waiting``: needed, after the pending level. ``skipped``: blank in SAP below a
    level that has a status. ``not_required``: the line's value does not need it."""
    by: str | None = None
    """The SAP user who approved or rejected."""
    by_name: str | None = None
    on: date | None = None


class ApproverModel(AssistantModel):
    user_id: str
    name: str | None = None


class EarlierSapRequestModel(AssistantModel):
    """An earlier SAP reservation request item for the same line (raised again since)."""

    rr_number: str
    rr_item: str
    status: ApprovalStatus


class LineApprovalModel(AssistantModel):
    """Where a line stands in SAP's HOD approval. Read only: approvals happen in SAP, and
    this lags it by up to an hour (the SAP pull). Null on a line no SAP reservation
    request has named yet."""

    status: ApprovalStatus
    rr_number: str
    """The SAP reservation request, RR10..."""
    rr_item: str
    item_value: str | None = None
    """ITEMVAL, the line's value in SAP (ZAR): what decides the levels needed."""
    department_code: str | None = None
    rr_created_on: date | None = None
    current_level: int | None = None
    """The level waiting (pending) or that rejected (rejected)."""
    levels_needed: int
    pending_since: date | None = None
    pending_days: int | None = None
    overdue: bool = False
    """Pending ``ASSISTANT_RR_STUCK_DAYS`` or more."""
    approvers: list[ApproverModel] = []
    """Who ZMM_RESAPPR lists for the pending level. Listed, not certain: SAP does not
    always route to them, so a screen says "listed in SAP"."""
    levels: list[ApprovalLevelModel]
    """Levels 1-4, always all four; a screen hides the ``not_required`` ones."""
    reservation_number: str | None = None
    """The reservation SAP made once every level approved."""
    checked_at: datetime
    """When the sync last read this from SAP."""
    earlier: list[EarlierSapRequestModel] = []


class SuggestionModel(AssistantModel):
    """``suggestedQuantity`` is null when no suggestion could be made.

    Null is **not** zero: "we suggest nothing" and "we suggest none" are
    opposite instructions.
    """

    id: str
    material: str
    plant: str
    requested_quantity: str
    suggested_quantity: str | None = None
    accepted_quantity: str
    suggestion_reason: str
    months_of_cover: str | None = None
    cover_ceiling_months: str
    lookback_months: int
    min_history_consumptions: int
    consumption_count: int
    is_override: bool
    suggested_at: datetime


class JustificationPurchaseModel(AssistantModel):
    """The new-buy PR or direct PO line a NEW_ACQUISITION reason answers."""

    type: Literal["PR", "PO"]
    document_number: str
    line: str | None = None
    raised_at: date | None = None
    """The PR date, or the PO header's created-on date. Null when SAP has none."""


class JustificationModel(AssistantModel):
    id: str
    session_id: str | None = None
    exception_id: str | None = None
    kind: str
    reason_category: str
    free_text: str
    material_id: str
    plant: str
    author: str
    recorded_at: datetime
    requester_name: str | None = None
    """The name typed as the requester on the session this reason was recorded
    in (28-Oct-2026). Typed, not a sign-in; null when the reason has no session
    or none was typed. Served by the justification list only."""
    session_reference: str | None = None
    """How the session is quoted on screen (4-Nov-2026): ``R.../n`` for a line
    of a request, the session ID for an older single-material session. Null
    when the reason has no session. Served by the justification list only."""
    purchase: JustificationPurchaseModel | None = None
    """NEW_ACQUISITION only, on the justification list: the new purchase this
    reason answers under the bought-new check's rule. Null when no purchase has
    matched yet, for other kinds, and when ``purchasesChecked`` is false."""


class SessionDeclarationModel(AssistantModel):
    """An I08 condition declaration recorded during this session.

    Read from ``i8_attestation`` by its ``session_id``. Only the assistant sets
    that column, so these are the declarations made in the visit itself; an
    amendment made later on the declarations screen carries no session and is
    not listed here.
    """

    id: str
    recommendation: str
    """REPAIRABLE / BEYOND_ECONOMICAL_REPAIR / SCRAP."""
    condition_description: str
    fault_category: str
    quantity: str
    attestor_name: str | None = None
    """The name the person typed, not a sign-in."""
    attested_at: datetime
    evidence_reference: str | None = None
    repair_document: str | None = None
    repair_item: str | None = None
    repair_document_type: str | None = None
    """'PO' or 'PR' when the declaration names a repair line; null otherwise."""

    @classmethod
    def of(cls, row: Any) -> SessionDeclarationModel:
        """From an ``i8_attestation`` row: the session trace's declarations and
        a request line's (4-Nov-2026) read the same fields."""
        return cls(
            id=row.id,
            recommendation=row.recommendation,
            condition_description=row.condition_description,
            fault_category=row.fault_category,
            quantity=str(row.quantity),
            attestor_name=row.attestor_name,
            attested_at=row.attested_at,
            evidence_reference=row.evidence_reference,
            repair_document=row.repair_document,
            repair_item=row.repair_item,
            repair_document_type=row.repair_document_type,
        )


class SessionTraceResponse(AssistantModel):
    """The FR-8 demo: one session, everything it produced.

    ``assessment`` is the advice **as served**, replayed from what was stored
    rather than recomputed. Recomputing would answer a different question -- the
    register and the stock both move -- and the point of the record is that it
    does not.
    """

    session_id: str
    request_id: str | None = None
    line_no: int | None = None
    reference: str
    """``<request>/<n>`` for a request line, the session ID otherwise."""
    flow: str
    outcome: Literal["OPEN", "COMPLETED", "ABANDONED"]
    material_id: str
    material_description: str | None = None
    """MAKT / ZMM065 name -- see app.shared.material_names."""
    plant: str
    department: str | None = None
    department_name: str | None = None
    """The code's name from the department list; null when it has none."""
    department_note: str | None = None
    """Free text typed beside the department, if any."""
    requested_for: str | None = None
    """Who the part was for. Null for a session opened before the field existed,
    or from SAP, which cannot supply one."""
    requested_quantity: str | None = None
    """Null on every session minted since the entry point stopped asking.
    Sessions from before that carry a real value, which is why the field stays.
    Null has always meant "not stated" here and never zero."""
    requester: str
    """Who **operated** the assistant. Served because this is the FR-8 evidence
    view and an audit record without its author is not one -- but no screen
    displays it: one coordinator opens every session, so it says the same thing
    on every row."""
    origin: str
    issued_at: datetime
    expires_at: datetime
    expired: bool
    routing_reason: str
    assessment: dict[str, Any]
    narrative: str | None = None
    turns: list[TurnModel] = []
    plans: list[PlanModel] = []
    quantity_suggestions: list[SuggestionModel] = []
    justifications: list[JustificationModel] = []
    declarations: list[SessionDeclarationModel] = []
    """I08: the faulty-unit declarations recorded in this session, newest
    first. Empty for every I13 session and for an I08 visit that declared
    nothing."""
    linked_reservations: list[LinkedReservationModel] = []
    linkage_note: str
    approval: LineApprovalModel | None = None
    """A request line's place in SAP's HOD approval; null for a stand-alone session or
    a line no SAP reservation request names yet."""


class SessionSummary(AssistantModel):
    session_id: str
    request_id: str | None = None
    """The multi-material request this session is a line of, if any."""
    line_no: int | None = None
    reference: str
    """What the requester types into SAP: ``<request>/<n>`` for a request
    line, the session ID otherwise."""
    flow: str
    outcome: str
    material_id: str
    material_description: str | None = None
    """MAKT / ZMM065 name -- see app.shared.material_names."""
    plant: str
    department: str | None = None
    department_name: str | None = None
    """The code's name from the department list; null when it has none."""
    department_note: str | None = None
    """Free text typed beside the department, if any."""
    requested_for: str | None = None
    requester: str
    origin: str
    issued_at: datetime
    expires_at: datetime
    turns: int
    linked_reservations: list[LinkedReservationModel] = []
    """Reservation items whose SGTXT names this session (as on the trace).
    Empty until the item text has been read -- from the RESB extract, or from
    the UAT overlay -- so empty means "not linked yet", not "never"."""
    declared: bool = False
    """I08: a condition declaration was recorded in this session. Always
    false for I13 sessions, which never declare."""
    declaration_recommendation: str | None = None
    """The newest such declaration's recommendation (REPAIRABLE /
    BEYOND_ECONOMICAL_REPAIR / SCRAP); null when nothing was declared."""


class SessionListResponse(AssistantModel):
    items: list[SessionSummary]
    total: int
    note: str


# --- justifications, both initiatives --------------------------------------


class JustificationRequest(AssistantModel):
    """``author`` is absent on purpose -- it comes from the caller."""

    kind: Literal["NEW_ACQUISITION", "QUANTITY_OVERRIDE", "PLAN_BREACH", "NO_PLAN"]
    reason_category: str = PydanticField(max_length=64)
    free_text: str
    material_id: str = PydanticField(max_length=40)
    plant: str = PydanticField(max_length=8)
    session_id: str | None = PydanticField(default=None, max_length=32)
    exception_id: str | None = PydanticField(default=None, max_length=120)


class JustificationFacets(AssistantModel):
    """The values present among the matching justifications, for filter lists.

    A paged list cannot build its dropdowns from the rows it holds -- those are
    one page -- so the server says which plants and reasons exist. Read from
    the records, not from configuration: the reason vocabulary is VZI's to
    change, and a record keeps the category it was written with.
    """

    plants: list[str]
    reason_categories: list[str]


class JustificationListResponse(AssistantModel):
    items: list[JustificationModel]
    total: int
    """Every justification matching the filters, not only the page returned."""
    facets: JustificationFacets
    reason_categories: list[str]
    note: str
    purchases_checked: bool = False
    """Whether ``purchase`` was matched for this page. False only while the
    I08 data is still being prepared after a restart: every ``purchase`` is
    then null because nothing was looked up, not because nothing was bought."""


# --- the free-text box (section 4.6) ---------------------------------------


class AskRequest(AssistantModel):
    question: str


class AskResponse(AssistantModel):
    """A deterministic answer, or a plain statement that there is none.

    ``answered`` is false for a question this assistant does not cover, and
    ``text`` then says so and lists what it does. A free-text box that silently
    does nothing teaches people it is broken; one that guesses teaches them it
    is unreliable.

    ``sources`` names the endpoints every number came from. Nothing here is
    generated -- no model is involved in this path at all.
    """

    intent: str
    answered: bool
    text: str
    sources: list[str] = []
    data: dict[str, Any] = {}
    suggestions: list[str] = []
    note: str


PlanModel.model_rebuild()
