"""Persist and read material classifications.

REBUILD, in plain terms
-----------------------
``sync`` takes the materials as they are NOW (number, description, MTART) and the classifications already stored,
and writes only what is needed:

* a material with no stored row                                  -> classify and insert;
* a stored row whose ``description_hash`` no longer matches      -> the description or MTART changed: reclassify;
* a stored row from a different ``classifier_version``           -> an older taxonomy/lexicon/rules: reclassify;
* a stored row for a material that no longer exists              -> remove;
* everything else                                                -> untouched.

So it is repeatable (a second run changes nothing), new materials are classified, and a changed description is
picked up. The decision of WHAT to write is a pure function (:func:`plan_sync`), tested without a database; the
database part is thin.

A classifier that raises on a material does not stop the run and never leaves a guess behind: that material is
stored as LOW with reason ``CLASSIFIER_ERROR`` and no category, and the run counts it.

CONSUMING
---------
``load_refs`` returns the classifications of the CURRENT classifier version, keyed by material, each with the hash
it was built from. A consumer compares that hash with the hash of the material's current description
(``description_hash``) and ignores a mismatch -- a stale classification is never used.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Mapping, Sequence

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.material_classification import REVIEW_UNREVIEWED, MaterialClassification
from app.shared.material_classification.engine import DEFAULT_CLASSIFIER, Classifier
from app.shared.material_classification.types import Classification, ClassificationRef, Confidence
from app.shared.material_classification.version import CLASSIFIER_VERSION

logger = get_logger(__name__)

BATCH_SIZE = 500
ERROR_REASON = "CLASSIFIER_ERROR"


@dataclass(frozen=True)
class MaterialInput:
    sap_material_number: str
    description: str | None
    material_type: str | None = None


def description_hash(description: str | None, material_type: str | None) -> str:
    """What a classification was built from. Case and surrounding whitespace do not change it; any other change to
    the description or the MTART does."""
    text = f"{(description or '').strip().upper()}|{(material_type or '').strip().upper()}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StoredKey:
    description_hash: str
    classifier_version: str


@dataclass
class SyncPlan:
    to_classify: list[MaterialInput] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    reasons: Counter = field(default_factory=Counter)
    """Why each material is being (re)classified: ``new``, ``description_changed`` or ``classifier_changed``."""


def plan_sync(
    existing: Mapping[str, StoredKey], current: Iterable[MaterialInput], classifier_version: str = CLASSIFIER_VERSION
) -> SyncPlan:
    """Decide what to write. Pure: no database, no clock."""
    plan = SyncPlan()
    seen: set[str] = set()
    for material in current:
        if material.sap_material_number in seen:
            continue  # one row per material number; the first occurrence wins
        seen.add(material.sap_material_number)
        stored = existing.get(material.sap_material_number)
        if stored is None:
            plan.to_classify.append(material)
            plan.reasons["new"] += 1
        elif stored.classifier_version != classifier_version:
            plan.to_classify.append(material)
            plan.reasons["classifier_changed"] += 1
        elif stored.description_hash != description_hash(material.description, material.material_type):
            plan.to_classify.append(material)
            plan.reasons["description_changed"] += 1
        else:
            plan.unchanged += 1
    plan.removed = sorted(set(existing) - seen)
    return plan


def serialise_axes(axes: Sequence[tuple[str, str]]) -> str | None:
    return ";".join(f"{axis}={value}" for axis, value in axes) or None


def parse_axes(text: str | None) -> tuple[tuple[str, str], ...]:
    if not text:
        return ()
    pairs = []
    for part in text.split(";"):
        axis, _, value = part.partition("=")
        if axis and value:
            pairs.append((axis, value))
    return tuple(pairs)


def _clip(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def to_row(classification: Classification, material: MaterialInput, now: datetime) -> dict:
    return {
        "sap_material_number": material.sap_material_number,
        "material_type": _clip(material.material_type, 8),
        "item_class": classification.item_class.value,
        "description_hash": description_hash(material.description, material.material_type),
        "normalised_description": _clip(classification.normalised_description, 500),
        "category": classification.category,
        "subcategory": classification.subcategory,
        "axes": _clip(serialise_axes(classification.axes), 400),
        "confidence": classification.confidence.value,
        "reason": _clip(classification.reason, 48),
        "evidence": _clip(" | ".join(classification.evidence), 1000),
        "component_terms": _clip(", ".join(classification.component_terms), 400),
        "tentative_category": classification.tentative_category,
        "competing_categories": _clip(", ".join(classification.competing_categories), 200),
        "unresolved_words": _clip(", ".join(classification.unresolved_words), 300),
        "ambiguous": classification.ambiguous,
        "multi_component": classification.multi_component,
        "truncated": classification.truncated,
        "classifier_version": classification.classifier_version,
        "classified_at": now,
        "review_status": REVIEW_UNREVIEWED,
    }


def classify_inputs(
    materials: Iterable[MaterialInput], classifier: Classifier = DEFAULT_CLASSIFIER, *, now: datetime | None = None
) -> tuple[list[dict], int]:
    """Rows for ``materials``, and how many the classifier raised on. A raise becomes a LOW row with no category."""
    now = now or datetime.now(timezone.utc)
    rows: list[dict] = []
    errors = 0
    for material in materials:
        try:
            classification = classifier.classify(
                material.description,
                material_type=material.material_type,
                material_number=material.sap_material_number,
            )
            rows.append(to_row(classification, material, now))
        except Exception as exc:  # noqa: BLE001 -- recorded as a LOW row, never as a guess
            errors += 1
            logger.exception("classification failed for %s", material.sap_material_number)
            rows.append(_error_row(material, f"{type(exc).__name__}: {exc}", now))
    return rows, errors


def _error_row(material: MaterialInput, message: str, now: datetime) -> dict:
    return {
        "sap_material_number": material.sap_material_number,
        "material_type": _clip(material.material_type, 8),
        "item_class": "UNKNOWN",
        "description_hash": description_hash(material.description, material.material_type),
        "normalised_description": None,
        "category": None,
        "subcategory": None,
        "axes": None,
        "confidence": Confidence.LOW.value,
        "reason": ERROR_REASON,
        "evidence": _clip(message, 1000),
        "component_terms": None,
        "tentative_category": None,
        "competing_categories": None,
        "unresolved_words": None,
        "ambiguous": False,
        "multi_component": False,
        "truncated": False,
        "classifier_version": CLASSIFIER_VERSION,
        "classified_at": now,
        "review_status": REVIEW_UNREVIEWED,
    }


@dataclass
class SyncResult:
    materials_seen: int = 0
    classified: int = 0
    unchanged: int = 0
    removed: int = 0
    errors: int = 0
    high: int = 0
    medium: int = 0
    low: int = 0
    reasons: Counter = field(default_factory=Counter)


def stored_keys(session: Session) -> dict[str, StoredKey]:
    return {
        row.sap_material_number: StoredKey(row.description_hash, row.classifier_version)
        for row in session.execute(
            select(
                MaterialClassification.sap_material_number,
                MaterialClassification.description_hash,
                MaterialClassification.classifier_version,
            )
        )
    }


def sync(
    session: Session,
    materials: Iterable[MaterialInput],
    *,
    classifier: Classifier = DEFAULT_CLASSIFIER,
    batch_size: int = BATCH_SIZE,
    now: datetime | None = None,
) -> SyncResult:
    """Bring ``material_classification`` in line with ``materials``. Does not commit: the caller owns the transaction."""
    materials = list(materials)
    plan = plan_sync(stored_keys(session), materials, classifier_version=CLASSIFIER_VERSION)
    result = SyncResult(materials_seen=len({m.sap_material_number for m in materials}), unchanged=plan.unchanged,
                        reasons=plan.reasons)

    for start in range(0, len(plan.removed), batch_size):
        chunk = plan.removed[start : start + batch_size]
        session.execute(delete(MaterialClassification).where(MaterialClassification.sap_material_number.in_(chunk)))
    result.removed = len(plan.removed)

    for start in range(0, len(plan.to_classify), batch_size):
        chunk = plan.to_classify[start : start + batch_size]
        rows, errors = classify_inputs(chunk, classifier, now=now)
        session.execute(
            delete(MaterialClassification).where(
                MaterialClassification.sap_material_number.in_([m.sap_material_number for m in chunk])
            )
        )
        session.execute(insert(MaterialClassification), rows)
        result.errors += errors
        for row in rows:
            result.classified += 1
            if row["confidence"] == Confidence.HIGH.value:
                result.high += 1
            elif row["confidence"] == Confidence.MEDIUM.value:
                result.medium += 1
            else:
                result.low += 1
    return result


# ------------------------------------------------------------------------------------------- reading


def load_refs(session: Session, classifier_version: str = CLASSIFIER_VERSION) -> dict[str, tuple[str, ClassificationRef]]:
    """``{material: (description_hash, ref)}`` for the current classifier version only."""
    out: dict[str, tuple[str, ClassificationRef]] = {}
    rows = session.execute(
        select(
            MaterialClassification.sap_material_number,
            MaterialClassification.description_hash,
            MaterialClassification.category,
            MaterialClassification.subcategory,
            MaterialClassification.confidence,
            MaterialClassification.axes,
        ).where(MaterialClassification.classifier_version == classifier_version)
    )
    for number, digest, category, subcategory, confidence, axes in rows:
        out[number] = (digest, ClassificationRef(category, subcategory, confidence, parse_axes(axes)))
    return out


def current_ref(
    refs: Mapping[str, tuple[str, ClassificationRef]],
    material_number: str,
    description: str | None,
    material_type: str | None,
) -> ClassificationRef | None:
    """A material's classification, or ``None`` when there is none or it was built from a different description."""
    found = refs.get(material_number)
    if found is None:
        return None
    digest, ref = found
    return ref if digest == description_hash(description, material_type) else None
