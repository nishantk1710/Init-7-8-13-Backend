"""I07 pipeline-run API schemas.

Separate from ``runs.py`` rather than folded into it, and the reason is in that
module's own schemas: ``RunSummary`` and ``RunDetail`` require ``policy_id`` and
``policy_version``, because every one of the four STAGE runs they describe is
executed under a policy. A pipeline run is not -- it orchestrates stages, each
of which resolves its own policy. Adding "pipeline" to ``RunType`` would mean
either inventing a policy for it or making two required fields optional for
every existing consumer, and both are worse than a second, honest shape.
"""

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field


class PipelineStage(BaseModel):
    """One stage's outcome within a run."""

    model_config = ConfigDict(frozen=True)

    name: str
    status: str


class PipelineRunSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: int
    status: str
    trigger_reason: str
    failed_stage: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
    requested_by: str | None = None
    """Manual runs only: the Inventory Controller who asked for it."""
    attempt: int | None = None
    """Manual runs only: 1 for the request, 2.. for its automatic retries."""


class ManualRunAttempt(BaseModel):
    """One attempt of a manual request."""

    model_config = ConfigDict(frozen=True)

    run_id: int
    attempt: int
    status: str
    failed_stage: str | None = None
    error: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


class ManualRunChain(BaseModel):
    """Where a manual request ("Generate new recommendations") stands, across its automatic retries.

    ``state``: ``queued`` (about to start), ``running``, ``retrying`` (an attempt failed; the next is due at
    ``next_retry_at``), ``succeeded`` or ``failed`` (every attempt failed, or no retry was possible -- the
    recommendations are then unchanged). Poll the request's ``run_id`` until it is ``succeeded`` or ``failed``.
    """

    model_config = ConfigDict(frozen=True)

    state: str
    request_run_id: int
    latest_run_id: int
    attempts_made: int
    max_attempts: int
    requested_by: str | None = None
    request_reason: str | None = None
    next_retry_at: datetime | None = None
    latest_stages: list["PipelineStage"]
    attempts: list[ManualRunAttempt]


class PipelineRunDetail(BaseModel):
    """Everything recorded about one execution.

    The stage run ids are included so a number published by this pipeline is
    traceable to the stage that computed it, without a second query per stage.
    """

    model_config = ConfigDict(frozen=True)

    run_id: int
    status: str
    trigger_reason: str

    stages: list[PipelineStage]
    failed_stage: str | None = None
    error: str | None = None

    source_fingerprint: str | None = None
    snapshot_complete: bool
    """Whether this run was entitled to run the deactivation sweep. False means
    the sweep did not run -- not that it found nothing."""

    staging_run_id: int | None = None
    feature_run_id: int | None = None
    forecast_run_id: int | None = None
    inventory_run_id: int | None = None
    oar_run_id: int | None = None
    recommendations_written: int

    started_at: datetime
    finished_at: datetime | None = None
    heartbeat_at: datetime | None = None

    requested_by: str | None = None
    request_reason: str | None = None
    attempt: int | None = None
    retry_of_run_id: int | None = None
    next_retry_at: datetime | None = None
    manual: ManualRunChain | None = None
    """Only for a run made by the button: the whole request (every attempt), whichever attempt was asked for."""


class ManualRunRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500, description="Why a new set of recommendations is needed now.")


class ManualRunAccepted(BaseModel):
    """The request was accepted; the run starts in the background. Poll ``GET /pipeline-runs/{run_id}``."""

    model_config = ConfigDict(frozen=True)

    run_id: int
    state: str
    max_attempts: int


class ProtectedBreakdown(BaseModel):
    model_config = ConfigDict(frozen=True)

    pending_approval: int = 0
    returned: int = 0
    held: int = 0
    approved_awaiting_sap: int = 0
    in_sap_adoption: int = 0


class ManualRunPreview(BaseModel):
    """What the "Generate new recommendations" confirmation dialog shows."""

    model_config = ConfigDict(frozen=True)

    last_successful_run_at: datetime | None = None
    next_quarterly_run_on: date | None = None
    days_until_next_quarterly: int | None = None
    quarterly_warning: str | None = None
    """Set when the next quarterly run is close; it will rebuild the recommendations again."""
    counts_for_current_quarter: bool
    """True inside a due date's catch-up window before that quarter's run has succeeded: a successful manual run now
    IS the quarter's run, and the automatic one will not repeat it."""
    eligible_material_plants: int
    """Material-plants with a current recommendation that this run would regenerate. Material-plants new to the data
    are added too and are not counted here."""
    protected_material_plants: int
    protected_breakdown: ProtectedBreakdown
    can_start: bool
    blocked_code: str | None = None
    blocked_reason: str | None = None
    max_attempts: int
    nightly_window: str
    """The nightly window, in UTC (e.g. ``20:00-02:00 UTC``). A manual run in it is allowed, with a warning."""
    nightly_warning: str | None = None
    """Set only when a run is already going in the nightly window (22:00-04:00 SAST by default): "the nightly rebuild is
    running, rebuild after 04:00". A quiet night has none."""


class PipelineRunListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[PipelineRunSummary]
