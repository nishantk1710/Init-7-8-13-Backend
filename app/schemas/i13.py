"""Pydantic response contracts for the Initiative 13 API.

Routes convert internal domain models (``app.initiatives.i13.models``) to
these before returning -- raw SAP records never reach the API layer.
"""

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from app.initiatives.i13.models import (
    AcquiredVsPlanStatus,
    AgingBand,
    AttributionStatus,
    ConsumptionAttributionSource,
    ConsumptionAttributionStatus,
    ExceptionStatus,
    ExceptionType,
    GiLinkStatus,
    GrLinkStatus,
    LifecycleStatus,
    PrPoLinkStatus,
    ReservationPrLinkStatus,
)
from app.initiatives.i13.ledger_compat import LedgerUtilisationStatus, LinkageStatus, ProcurementStatus
from app.initiatives.i13.stock_issue_matching import IssueMatch
from app.shared.material_scope import MaterialScope


class DataSourceStatusResponse(BaseModel):
    """Postgres ingestion status per raw extract table (from ``ingestion_run``)
    -- replaces the old LIVE/MOCK SapGateway diagnostic, which no longer
    applies now that every I13 read goes through Postgres."""

    model_config = ConfigDict(from_attributes=True)

    table: str
    row_count: int
    status: str
    loaded_at: datetime | None


class MovementMetricsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    material: str
    plant: str

    last_movement_date: date | None
    days_since_last_movement: int | None

    last_issue_date: date | None
    days_since_last_issue: int | None

    consumption_count_12m: int
    consumption_qty_12m: Decimal

    inventory_turns: Decimal | None
    inventory_turns_reason: str | None

    aging_band: AgingBand

    calculated_at: datetime


class PartialLedgerEntryResponse(BaseModel):
    """W6.1: PR -> PO -> GR -> GI, without the reservation leg (see W6.2)."""

    model_config = ConfigDict(from_attributes=True)

    ledger_id: str
    material: str
    plant: str

    pr_number: str | None
    pr_item: str | None
    po_number: str | None
    po_item: str | None

    pr_quantity: Decimal | None
    ordered_quantity: Decimal | None
    received_quantity: Decimal
    issued_quantity: Decimal | None

    first_gr_date: date | None
    last_gr_date: date | None
    first_issue_date: date | None
    last_issue_date: date | None

    lifecycle_status: LifecycleStatus
    pr_po_link_status: PrPoLinkStatus
    gr_link_status: GrLinkStatus
    gi_link_status: GiLinkStatus
    gi_link_reason: str | None


class ProcurementChainDiagnosticsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    pr_items_total: int
    pr_items_with_no_po: int
    pr_items_with_single_po: int
    pr_items_with_multiple_po: int

    po_items_total: int
    po_items_with_no_pr_reference: int
    po_items_with_unresolved_pr_reference: int

    duplicate_pr_keys: list[tuple[str, str]]
    duplicate_po_keys: list[tuple[str, str]]


class AssessmentLineResponse(BaseModel):
    label: str
    value: str


class ReservationAssessmentResponse(BaseModel):
    """A row's verdict and saving (``app/initiatives/i13/reservations_import/assess.py``):
    on rows served from an imported copy only (``?source=prod``)."""

    #: ``non_ai`` (raised directly in SAP) or ``ai`` (made through the assistant).
    kind: str
    #: The pill: We disagree / No concern / Guide only / Not enough to tell /
    #: Not judged; Saved / No saving / No record for the assistant's.
    verdict: str
    #: The ``?verdict=`` class it falls in (disagree, covered, ai-saved, ...).
    verdict_class: str
    #: One short line under the pill.
    note: str
    #: Why, in a sentence, with the numbers.
    reason: str
    saving_units: Decimal | None = None
    saving_value: Decimal | None = None
    unit_price: Decimal | None = None
    #: The Details panel: each input and result, in order.
    workings: list[AssessmentLineResponse] = []
    #: How the numbers combine, one line each.
    formula: list[str] = []
    #: How the assistant worked its quantity out, word for word.
    assistant_reason: str | None = None


class ReservationLedgerEntryResponse(BaseModel):
    """W6.2: Reservation -> PR -> PO -> GR -> GI."""

    model_config = ConfigDict(from_attributes=True)

    ledger_id: str
    reservation_number: str
    reservation_item: str

    material: str

    material_description: str | None = None

    """MAKT / ZMM065 name, where either has one -- see app.shared.material_names."""
    plant: str
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    #: MARA-MEINS, the material's base unit: what every quantity on the row is
    #: counted in -- filled by ``with_material_names`` (app.shared.material_facts).
    unit: str | None = None
    reservation_quantity: Decimal
    requirement_date: date | None

    pr_number: str | None
    pr_item: str | None
    po_number: str | None
    po_item: str | None

    ordered_quantity: Decimal | None
    received_quantity: Decimal | None
    issued_quantity: Decimal

    first_gr_date: date | None
    last_gr_date: date | None
    expected_delivery_date: date | None = None
    """EKET-EINDT of the PO line's next schedule line still to deliver (the
    last one when all are delivered); null with no PO line or no EKET row.
    Attached at the route from ``app.initiatives.i13.expected_delivery``."""
    first_issue_date: date | None
    last_issue_date: date | None

    procurement_issued_quantity: Decimal | None
    direct_store_issued_quantity: Decimal | None

    lifecycle_status: LifecycleStatus
    reservation_pr_link_status: ReservationPrLinkStatus
    gr_link_status: GrLinkStatus
    gi_link_status: GiLinkStatus
    gi_link_reason: str | None

    material_scope: MaterialScope
    reservation_deleted: bool = False

    attribution_status: AttributionStatus | None = None
    attribution_evidence: str | None = None

    #: The assistant session this reservation's item text (SGTXT) names.
    session_id: str | None = None
    #: That session as the requester knows it: ``R.../n`` for a request line,
    #: the session ID for a single-material session. ``None`` when unlinked.
    session_reference: str | None = None
    #: The name in the assistant's Requester box, for a reservation linked to a
    #: session. None for a reservation raised directly in SAP (Non-AI).
    requester_name: str | None = None
    #: RKPF-USNAM: the SAP user who created the reservation (Created by). None
    #: where SAP sends none (MII interface rows, SAP-generated reservations).
    created_by: str | None = None
    #: RESB-WEMPF, the goods recipient: free text typed in SAP (a name, a user
    #: ID, a role or a place). The Requester of a Non-AI reservation.
    goods_recipient: str | None = None
    #: Assistant reservations: who was signed in when the assistant ran, by
    #: the name and e-mail they signed in with. Only for a real sign-in (None
    #: with sign-in off); the screen's Created by then falls back to
    #: ``created_by`` (the SAP user who keyed it into SAP).
    created_by_user: str | None = None
    created_by_user_email: str | None = None
    #: The name SAP gives that user (RESB NAME_TEXT), taken from any reservation
    #: the same user created -- see app.shared.sap_user_names. None when SAP
    #: sends no name for the user; the screen then shows ``created_by`` alone.
    created_by_name: str | None = None
    #: RESB.SGTXT as loaded (or as the UAT overlay says).
    sgtxt: str | None = None
    #: A reservation that exists only in the UAT overlay (simulated).
    uat_simulated: bool = False
    #: True when nothing is issued and the reservation was required before
    #: ``movement_history_start``: it may have been issued before the movement
    #: history the platform holds, so "issued 0" is not known, not zero.
    issued_before_history: bool = False
    #: The earliest goods movement held; null when the snapshot did not record it.
    movement_history_start: date | None = None
    #: SAP's reservation date (RESB-CRDAT): the reservation's base date
    #: (RKPF-RSDAT) -- today by default when keyed in, but changeable -- or the
    #: maintenance order's creation date for an order component. Null where SAP
    #: sends none. ``requirement_date`` (RESB-BDTER) is copied from the base
    #: date unless somebody types another (26-Nov-2026).
    created_date: date | None = None
    #: For a reservation linked to the assistant: whether its session recorded a
    #: consumption plan, and that plan's window -- when the part is needed, as
    #: the requester said. SAP's requirement date is the day the reservation was
    #: made on every assistant reservation (prod, 25-Nov-2026).
    plan_recorded: bool = False
    planned_start: date | None = None
    planned_end: date | None = None
    #: Set when the row comes from another environment's imported copy
    #: (``prod``): its session lives there, not here.
    source_environment: str | None = None
    #: The verdict and saving, on an imported row only.
    assessment: ReservationAssessmentResponse | None = None
    unavailable_fields: list[str] | None = None
    """Imported rows only: fields the exporting environment's code does not
    send yet (prod on older code has no goods_recipient, created_by, ...).
    Empty because they are missing there, not because SAP left them blank."""


class UtilisationLedgerEntryResponse(BaseModel):
    """Compatibility contract for ``GET /api/i13/ledger`` -- see
    ``app.initiatives.i13.ledger_compat`` for why this still exists and what
    it's built from now."""

    model_config = ConfigDict(from_attributes=True)

    ledger_id: str
    material: str
    material_description: str | None = None
    """MAKT / ZMM065 name, where either has one -- see app.shared.material_names."""
    plant: str
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    #: MARA-MEINS, the material's base unit: what every quantity on the row is
    #: counted in -- filled by ``with_material_names`` (app.shared.material_facts).
    unit: str | None = None

    reservation_number: str | None
    reservation_item: str | None
    reservation_created_on: date | None = None
    """RESB-CRDAT of the reservation that raised the line: the date on its
    tracker's Reservation step (8 Dec 2026). Null with no reservation.
    Attached at the route (``SqlSnapshot.reservation_dates_for``)."""

    pr_number: str | None
    pr_item: str | None
    pr_created_on: date | None = None
    """EBAN-BADAT of the PR item: when the requisition was raised. Null with
    no PR. Attached at the route (``SqlSnapshot.pr_details_for``)."""
    pr_created_by: str | None = None
    """EBAN-ERNAM of the PR item: the SAP user who keyed it in, as the code
    SAP holds (8 Dec 2026). Null with no PR, or until the first build after
    this field was added."""
    pr_created_by_name: str | None = None
    """That user's name (:mod:`app.shared.sap_user_names`: UserDetailsSet,
    else the reservation extract's NAME_TEXT). Null where SAP names no such
    user, and the screen shows the ID alone. Attached at the route."""

    po_number: str | None
    po_item: str | None
    po_created_on: date | None = None
    """EKKO-AEDAT: when the PO was created. Null with no PO, no EKKO header
    for it (the extract starts 07 Jan 2025), or until the first build after
    this field was added. Attached at the route (``SqlSnapshot.po_details_for``)."""
    po_created_by: str | None = None
    """EKKO-ERNAM: the SAP user who created the PO, as the code SAP holds
    (8 Dec 2026). Null in the same cases as ``po_created_on``."""
    po_created_by_name: str | None = None
    """That user's name, by the same rule as ``pr_created_by_name``."""

    received_quantity: Decimal
    issued_quantity: Decimal
    open_quantity: Decimal
    ordered_quantity: Decimal | None = None
    """EKPO-MENGE of the PO line, so a screen can say "0 of 6 received" --
    ordered minus received on an open line is what the assistant's open-PO
    quantity adds up. Null with no PO line, or off the stored snapshot.
    Attached at the route (``SqlSnapshot.ordered_quantities_for``)."""

    first_gr_date: date | None
    latest_gr_date: date | None
    first_gi_date: date | None
    latest_gi_date: date | None
    expected_delivery_date: date | None = None
    """EKET-EINDT of the PO line's next schedule line still to deliver (the
    last one when all are delivered); null with no PO line or no EKET row.
    Attached at the route from ``app.initiatives.i13.expected_delivery``."""

    procurement_status: ProcurementStatus
    utilisation_status: LedgerUtilisationStatus
    linkage_status: LinkageStatus

    data_source: str

    attribution_status: AttributionStatus | None = None
    attribution_evidence: str | None = None

    issue_match: IssueMatch | None = None
    """How ``issued_quantity`` was found: RESERVATION (the reservation that
    raised the PR, exact), OLDEST_DELIVERY_FIRST (stock issued out of the
    material's deliveries, oldest first) or BEFORE_ISSUE_HISTORY (delivered
    before the goods-movement history starts). See
    ``app.initiatives.i13.stock_issue_matching``."""
    delivery_count: int = 0
    """Goods receipts (EKBE 101, net of 102) on the PO line."""
    next_planned_issue_date: date | None = None
    """RESB-BDTER of the earliest open reservation expected to draw on this
    line's stock still left."""
    next_planned_issue_quantity: Decimal | None = None


class ConsumptionAttributionResponse(BaseModel):
    """W6.4: deterministic ownership/accountability attribution for one W6.2
    ``ReservationLedgerEntry``."""

    model_config = ConfigDict(from_attributes=True)

    ledger_id: str

    material: str
    plant: str

    reservation_number: str
    reservation_item: str

    requester_id: str | None
    order_number: str | None
    cost_centre: str | None

    status: ConsumptionAttributionStatus
    source: ConsumptionAttributionSource
    evidence: str

    cost_centre_attribution_enabled: bool

    attributed_at: datetime


class WatchMetricResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    material: str

    material_description: str | None = None

    """MAKT / ZMM065 name, where either has one -- see app.shared.material_names."""
    plant: str
    #: MARA-MEINS: the base unit stock on hand is counted in.
    unit: str | None = None
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    material_scope: MaterialScope

    stock_on_hand: Decimal | None
    open_po_quantity: Decimal
    average_monthly_consumption: Decimal
    months_of_cover: Decimal | None
    projected_months_of_cover: Decimal | None
    months_of_cover_reason: str | None

    last_movement_date: date | None
    days_since_last_movement: int | None
    last_issue_date: date | None
    days_since_last_issue: int | None
    consumption_count_12m: int
    consumed_qty_12m: Decimal
    inventory_turns: Decimal | None
    inventory_turns_reason: str | None
    aging_band: AgingBand

    gr_not_issued_flag: bool
    gr_not_issued_days_since_gr: int | None
    gr_not_issued_relevant_gr_date: date | None
    gr_not_issued_threshold_days: int
    gr_not_issued_received_quantity: Decimal
    gr_not_issued_issued_quantity: Decimal
    gr_not_issued_outstanding_quantity: Decimal

    acquired_vs_plan_status: AcquiredVsPlanStatus
    planned_quantity: Decimal | None
    received_quantity: Decimal
    issued_quantity: Decimal
    acquired_vs_plan_variance_quantity: Decimal | None
    acquired_vs_plan_variance_percentage: Decimal | None

    calculated_at: datetime


class ExceptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    type: ExceptionType
    status: ExceptionStatus

    material: str
    plant: str

    reservation_number: str | None
    pr_number: str | None
    po_number: str | None

    owner_id: str | None
    owner_name: str | None

    created_at: datetime
    due_at: datetime | None
    days_overdue: int | None

    reason: str
    evidence: str


class ReclassificationCandidateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    material: str
    plant: str
    as_of_date: date
    consumption_count_12m: int
    consumption_threshold: int
    consumed_more_than_threshold: bool
    critical_impact_indicator: bool | None
    hod_justified_request_indicator: bool | None
    data_available: bool
    candidate_flag: bool
    generated_at: datetime
    candidate_reasons: list[str]


class ReconciliationSourceResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source_name: str
    computed_count: int
    reference_count: int | None
    absolute_difference: int | None
    percentage_difference: Decimal | None
    within_tolerance: bool | None
    status: str


class Zmm065MismatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    material: str
    plant: str
    report_band: str
    platform_band: str
    report_last_issue_date: date | None
    platform_last_issue_date: date | None
    reason: str


class Zmm065ValidationResponse(BaseModel):
    """FR-6 aging reconciliation against ZMM065, as of the report's run date."""

    model_config = ConfigDict(from_attributes=True)

    report_date: date | None
    rows_in_report: int
    compared: int
    agreed: int
    agreement_pct: float | None
    excluded_non_aging: dict[str, int]
    mismatch_reasons: dict[str, int]
    #: The first ``DETAIL_LIMIT`` disagreements; the counts above are complete.
    mismatches: list[Zmm065MismatchResponse]


class GrReceiptCheckResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    post_date: date
    material: str
    po_number: str
    po_item: str
    status: str
    plant: str | None


class Gr30DayValidationResponse(BaseModel):
    """FR-6 receipt-by-receipt confirmation of the 30-Day GR Report."""

    model_config = ConfigDict(from_attributes=True)

    report_date: date | None
    window_start: date | None
    rows_in_report: int
    confirmed: int
    plants: dict[str, int]
    platform_receipts_in_window: int
    unconfirmed: list[GrReceiptCheckResponse]


class Zmm065SourceResponse(BaseModel):
    """Where one plant's ZMM065 rows came from: a monthly upload, or the
    seeded July workbook when that plant has no upload."""

    model_config = ConfigDict(from_attributes=True)

    plant: str
    source: str
    row_count: int
    upload_id: int | None = None
    report_month: date | None = None
    report_date: date | None = None
    file_name: str | None = None
    uploaded_by: str | None = None
    uploaded_at: datetime | None = None


class Zmm065UploadResponse(BaseModel):
    """One uploaded ZMM065 monthly report."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    plant: str
    report_month: date
    report_date: date | None
    file_name: str
    sheet_name: str
    row_count: int
    uploaded_by: str
    uploaded_at: datetime
    #: Whether validation reads this upload when no month is chosen -- the
    #: latest upload for its plant.
    is_current: bool = False


class Zmm065UploadResultResponse(BaseModel):
    """What ``POST /validation/zmm065/uploads`` stored, and what it skipped."""

    upload: Zmm065UploadResponse
    skipped_out_of_scope: int
    skipped_blank: int
    #: True when this upload superseded an earlier one for the same plant and month.
    replaced_earlier: bool


class ValidationResponse(BaseModel):
    tolerance_pct: Decimal
    results: list[ReconciliationSourceResult]
    #: Null when the report is not loaded; its result rows then read
    #: REFERENCE_UNAVAILABLE.
    zmm065: Zmm065ValidationResponse | None = None
    gr_30_day: Gr30DayValidationResponse | None = None
    #: The month asked for, or null for "latest per plant".
    zmm065_report_month: date | None = None
    #: Per plant, which ZMM065 the reconciliation used.
    zmm065_sources: list[Zmm065SourceResponse] = []


class I13SummaryResponse(BaseModel):
    total_oar_positions: int
    fast_moving_count: int
    slow_moving_count: int
    non_moving_count: int
    gr_not_issued_30_day_count: int
    plan_breach_count: int
    no_plan_count: int
    reclassification_candidate_count: int
    valuation_is_mocked: bool
    #: Generated reference plans behind the plan-based counts; 0 unless
    #: I13_REFERENCE_PLANS_ENABLED is on. See I13Summary.reference_plan_count.
    reference_plan_count: int
    #: Distinct materials among ``total_oar_positions`` -- a material OAR at
    #: both plants counts once. Same filters. See I13Summary.unique_oar_materials.
    unique_oar_materials: int = 0


class SnapshotStatusResponse(BaseModel):
    """What the I13 read routes are serving from (app/initiatives/i13/snapshot.py)."""

    status: str
    enabled: bool
    version: int | None = None
    reference_date: date | None = None
    built_at: datetime | None = None
    build_seconds: float | None = None
    fingerprint: str | None = None
    building_since: datetime | None = None
    rebuilding: bool = False
    last_error: str | None = None


class GrniEntryResponse(BaseModel):
    """One PO line received at least the GR-not-issued threshold ago with
    stock not yet issued (FRS FR-6) -- the per-line form of WATCH's flag.
    ``outstanding_quantity`` is what is still in stock out of the line's
    deliveries; ``issue_match`` says how the issued part was found."""

    ledger_id: str
    material: str
    material_description: str | None = None
    """MAKT / ZMM065 name, where either has one -- see app.shared.material_names."""
    plant: str
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    #: MARA-MEINS, the material's base unit: what every quantity on the row is
    #: counted in -- filled by ``with_material_names`` (app.shared.material_facts).
    unit: str | None = None
    material_scope: str
    pr_number: str | None
    pr_item: str | None = None
    po_number: str
    po_item: str
    reservation_number: str | None = None
    """Only when the line's PR was raised by a reservation (issue_match RESERVATION)."""
    reservation_item: str | None = None
    received_quantity: Decimal
    issued_quantity: Decimal
    outstanding_quantity: Decimal
    first_gr_date: date | None
    last_gr_date: date
    days_since_gr: int
    threshold_days: int
    delivery_count: int = 0
    first_issue_date: date | None = None
    last_issue_date: date | None = None
    issue_match: IssueMatch | None = None
    next_planned_issue_date: date | None = None
    next_planned_issue_quantity: Decimal | None = None
    utilisation_status: LedgerUtilisationStatus
    # Ageing (user review, Dec 2026) -- app.initiatives.i13.grni_ageing.
    age_band: str | None = None
    """Months since the last GR: UP_TO_3M, 3_TO_6M, 6_TO_12M, OVER_12M."""
    due_date: date | None = None
    """Due for issue: the plan's next planned issue date, else the last GR + 3 months."""
    outstanding: bool | None = None
    """Past ``due_date`` on the snapshot's reference date."""


class MonthlyConsumptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    month: str
    issued_quantity: Decimal
    issue_count: int
    received_quantity: Decimal


class UsagePatternResponse(BaseModel):
    """One material-plant's month-by-month goods issues and receipts.

    ``months`` covers every month in the delivered history (``history_months``
    on the list response's header), with zero months filled in, so a gap in
    consumption reads as a gap rather than disappearing.
    """

    material: str

    material_description: str | None = None

    """MAKT / ZMM065 name, where either has one -- see app.shared.material_names."""
    plant: str
    #: MARA-MEINS: the base unit stock on hand is counted in.
    unit: str | None = None
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    material_scope: str
    aging_band: str | None
    stock_on_hand: Decimal | None
    average_monthly_consumption: Decimal | None
    months_of_cover: Decimal | None
    #: WATCH's turns and days since the last movement, so the Usage Pattern tab
    #: carries every FR-6 figure now that the Metrics tab is gone (18-Nov-2026).
    inventory_turns: Decimal | None = None
    days_since_last_movement: int | None = None
    issued_quantity_total: Decimal
    issue_count_total: int
    active_months: int
    last_issue_month: str | None
    months: list[MonthlyConsumptionResponse]


class SessionLinkResponse(BaseModel):
    """A reservation item whose item text (SGTXT) names an assistant session."""

    model_config = ConfigDict(from_attributes=True)

    session_id: str
    reservation_number: str
    reservation_item: str
    material: str
    plant: str
    source: str
    sgtxt: str | None = None
    first_seen_at: datetime


class SessionComplianceResponse(BaseModel):
    """FR-4: OAR reservations required since go-live, by what their SGTXT says."""

    go_live_date: date
    reservations: int
    covered: int
    session_without_plan: int
    invalid_session: int
    missing_session: int


class UatStatusResponse(BaseModel):
    enabled: bool
    go_live_date: date


class UatReservationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    reservation_number: str
    reservation_item: str
    material: str
    plant: str
    simulated: bool
    requirement_date: date | None
    requirement_quantity: Decimal | None
    sgtxt: str
    original_sgtxt: str | None
    session_id: str | None
    created_by: str
    created_at: datetime


class UatCandidateResponse(BaseModel):
    """An existing reservation (loaded extract) the session ID could be stamped on."""

    reservation_number: str
    reservation_item: str
    requirement_date: date | None
    reservation_quantity: Decimal
    sgtxt: str | None
    session_id: str | None
    lifecycle_status: str


class UatSimulateRequest(BaseModel):
    session_id: str


class UatSimulateRequestBody(BaseModel):
    """Simulate the one SAP reservation for a whole multi-material request."""

    request_id: str


class UatStampRequest(BaseModel):
    session_id: str
    reservation_number: str
    reservation_item: str


# --- Summary report (app/initiatives/i13/report/) ---------------------------


class SummaryReportAction(BaseModel):
    action: str
    owner: str


class SummaryReportNarrative(BaseModel):
    headline: str
    findings: list[str]
    risks: list[str]
    actions: list[SummaryReportAction]
    #: MODEL or DETERMINISTIC -- whether an AI model wrote the words.
    source: str
    prompt_id: str | None = None
    prompt_version: int | None = None
    model: str | None = None
    #: Why the template was used, when it was.
    notes: list[str] = []


class SummaryReportListItem(BaseModel):
    id: str
    generated_at: datetime
    generated_by: str
    plant: str | None
    data_as_of: date | None
    headline: str
    narrative_source: str


class SummaryReportResponse(SummaryReportListItem):
    #: Every figure the report states -- see app/initiatives/i13/report/facts.py
    #: for the shape. Stored as generated, never recomputed.
    facts: dict
    narrative: SummaryReportNarrative


class LedgerCountsResponse(BaseModel):
    """The procurement view's header, over every line the filters match."""

    total: int
    by_linkage_status: dict[str, int]


class WatchCountsResponse(BaseModel):
    """The dashboard's bars and tab badges, over every WATCH row the filters
    match -- not over a page of them."""

    total: int
    by_acquired_vs_plan_status: dict[str, int]
    by_aging_band: dict[str, int]


class ActExceptionCountsResponse(BaseModel):
    """The dashboard's exception-status bar, over the whole queue."""

    total: int
    by_status: dict[str, int]
    #: Exceptions with a requester to route to; the rest reach nobody.
    with_requester: int


class PlanVsIssuedRowResponse(BaseModel):
    """One row of the acquired-vs-plan tab: a captured plan (``ASSISTANT``)
    or an OAR reservation raised directly in SAP (``SAP``) -- see
    ``app.initiatives.i13.plan_vs_issued``."""

    model_config = ConfigDict(from_attributes=True)

    row_id: str
    source: str
    material: str
    material_description: str | None = None
    plant: str
    #: MARC-DISMM (MRP type) for the material and plant -- see app.shared.material_facts.
    mrp_type: str | None = None
    #: MARA-MEINS, the material's base unit: what every quantity on the row is
    #: counted in -- filled by ``with_material_names`` (app.shared.material_facts).
    unit: str | None = None
    reservations: list[str]
    session_id: str | None
    plan_id: str | None
    planned_quantity: Decimal
    """What was asked for: a plan's planned quantity, or a SAP reservation's reserved quantity."""
    issued_quantity: Decimal
    """Goods issued on the reservation(s), reversals netted -- never a receipt."""
    status: str
    variance_quantity: Decimal | None
    variance_percentage: Decimal | None
    due_date: date | None
    window_start: date | None
    overdue: bool = False
    """Below plan, and ``due_date`` has passed. A marker, not a status."""


class PlanVsIssuedCountsResponse(BaseModel):
    total: int
    by_source: dict[str, int]
    by_status: dict[str, int]
    overdue: int = 0
