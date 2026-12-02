"""``GET /api/training/videos`` -- the how-to videos on the home page.

One short video per module (I07, I08, I13), kept in a private container of the
app's storage account (``TRAINING_CONTAINER``). This route returns each video
with a read-only link valid for ``TRAINING_LINK_MINUTES``; the browser plays it
straight from storage, so no video byte passes through the app.

Signed-in users only (mounted with the read rule in ``app.api.router``). When
links cannot be signed -- storage not configured, no rights -- the videos are
still listed, without a link, and ``unavailable_reason`` says so: the home page
shows them as unavailable rather than failing.

A new or replaced video: upload it to the container under a new name and change
``VIDEOS`` -- a new name, so no browser keeps playing a cached old copy.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.logging import get_logger
from app.integrations.storage.read_links import ReadLinkSigner, account_from_storage_url

logger = get_logger(__name__)

router = APIRouter(tags=["training"])


@dataclass(frozen=True)
class TrainingVideo:
    initiative: str          # the home card it belongs to
    title: str
    file: str                # the blob name in TRAINING_CONTAINER
    duration_seconds: int


#: The videos, in home-page order. Durations read from the files (2 Dec 2026).
VIDEOS: tuple[TrainingVideo, ...] = (
    TrainingVideo("I07", "Inventory Planning", "I07 Inventory Planning.mp4", 334),
    TrainingVideo("I08", "Repairable Spares", "I08 Repairable Spares.mp4", 434),
    TrainingVideo("I13", "OAR Utilization", "I13 OAR Utilization.mp4", 412),
)


class TrainingVideoOut(BaseModel):
    initiative: str = Field(description="I07, I08 or I13: the home card the video belongs to.")
    title: str
    duration_seconds: int
    url: str | None = Field(description="Read-only link to the MP4; null when it could not be signed.")
    expires_at: datetime | None = Field(description="When the link stops working; ask again after.")


class TrainingVideosResponse(BaseModel):
    videos: list[TrainingVideoOut]
    unavailable_reason: str | None = Field(
        default=None, description="Why the videos have no link, when they have none."
    )


@lru_cache(maxsize=4)
def _signer(account: str, container: str, account_key: str) -> ReadLinkSigner:
    return ReadLinkSigner(account, container, account_key=account_key)


def get_signer() -> ReadLinkSigner:
    """The signer for the configured account and container. Raises when there is none."""
    settings = get_settings()
    account = settings.training_storage_account or account_from_storage_url(settings.storage_url)
    if not account:
        raise RuntimeError("no storage account: set STORAGE_URL or TRAINING_STORAGE_ACCOUNT")
    # The account key is the Data Lake adapter's fallback for STORAGE_URL's
    # account; it signs nothing for another account.
    same_account = account == account_from_storage_url(settings.storage_url)
    key = settings.azure_storage_account_key if same_account else ""
    return _signer(account, settings.training_container, key)


@router.get("/training/videos", response_model=TrainingVideosResponse, summary="Training videos with play links")
def training_videos(response: Response) -> TrainingVideosResponse:
    # The links are personal and short-lived: never cached by a browser or a proxy.
    response.headers["Cache-Control"] = "private, no-store"
    minutes = get_settings().training_link_minutes
    try:
        signer = get_signer()
        links = [signer.link(video.file, minutes=minutes) for video in VIDEOS]
    except Exception as exc:
        logger.warning("training videos: links could not be signed (%s: %s)", type(exc).__name__, exc)
        return TrainingVideosResponse(
            videos=[_out(video, None, None) for video in VIDEOS],
            unavailable_reason="The training videos cannot be played right now.",
        )
    return TrainingVideosResponse(
        videos=[_out(video, url, expires) for video, (url, expires) in zip(VIDEOS, links)]
    )


def _out(video: TrainingVideo, url: str | None, expires: datetime | None) -> TrainingVideoOut:
    return TrainingVideoOut(
        initiative=video.initiative, title=video.title, duration_seconds=video.duration_seconds,
        url=url, expires_at=expires,
    )
