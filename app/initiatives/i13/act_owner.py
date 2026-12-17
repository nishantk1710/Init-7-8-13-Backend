"""Who owns an I13 exception, and whether they can be told (11 Dec 2026).

The owner of a reservation's exception is, in this order:

1. **The SAP user who created the reservation** (RKPF-USNAM, the ledger
   entry's ``created_by``) -- for assistant and Non-AI reservations alike.
   A system account (``I13_SYSTEM_USERS``, ``MII_*`` by default: the MII
   interface that posts order components) is nobody to ask, so it is skipped.
2. For an assistant reservation, the requester the assistant recorded (as
   before: the person named in its Requester box when an administrator has
   mapped them, else the person who ran it).
3. **The goods recipient** (RESB-WEMPF), through W6.4's attribution, as before.

With none of them the exception goes straight to the plant's HOD
(``service._escalate_ownerless``) instead of waiting, unowned, for an owner
who will never appear.

A SAP user is notified through the Entra account that signed in to this app
with the same e-mail address: UserDetailsSet's address for that user (SAP's
ADR6) matched against ``app_user``. Exact address first; else the part before
the ``@`` when exactly one signed-in user has it -- SAP and Entra spell the
domain differently for some users (blackmountain.co.za against
vedantaresources.co.za). A placeholder address (``x@...``) matches nobody.
A user with no match keeps the exception (it shows who they are), and the
screen says they cannot be notified.
"""

from __future__ import annotations

import fnmatch
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from enum import Enum

from app.core.logging import get_logger

logger = get_logger(__name__)


class OwnerSource(str, Enum):
    """Where an exception's owner came from, strongest first."""

    SAP_CREATOR = "SAP_CREATOR"
    ASSISTANT = "ASSISTANT"
    GOODS_RECIPIENT = "GOODS_RECIPIENT"
    #: Nobody: sent straight to the plant's HOD.
    NONE = "NONE"


#: An owner is only replaced by one from a source at least this strong, so a
#: run that cannot see the creator (an extract without USNAM) never hands an
#: exception back down to its goods recipient with a fresh deadline.
SOURCE_RANK = {OwnerSource.SAP_CREATOR: 3, OwnerSource.ASSISTANT: 2, OwnerSource.GOODS_RECIPIENT: 1}


def source_rank(source: str | None) -> int:
    """An exception's owner source as a rank; 0 for one from before 11 Dec 2026."""
    try:
        return SOURCE_RANK[OwnerSource(source)]
    except (ValueError, KeyError):
        return 0


DEFAULT_SYSTEM_USERS = "MII_*"


def parse_system_users(raw: str | None) -> tuple[str, ...]:
    """``I13_SYSTEM_USERS``: comma-separated SAP user IDs or ``*`` patterns."""
    return tuple(part.strip().upper() for part in (raw or "").split(",") if part.strip())


def is_system_user(user_id: str | None, patterns: Iterable[str]) -> bool:
    key = (user_id or "").strip().upper()
    return bool(key) and any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns)


def sap_creator(user_id: str | None, patterns: Iterable[str]) -> str | None:
    """The reservation's creator as an owner: SAP's user ID, trimmed; None for
    a blank one or a system account."""
    key = (user_id or "").strip()
    if not key or is_system_user(key, patterns):
        return None
    return key


#: What the assistant records as the requester when nobody signed in and nobody
#: was typed in its Requester box (``UNAUTHENTICATED_LOCAL_USER`` from the
#: assistant, ``UNAUTHENTICATED-FRONTEND`` from the web app). Nobody's name.
_PLACEHOLDER_REQUESTER_PREFIX = "UNAUTHENTICATED"


def is_placeholder_requester(value: str | None) -> bool:
    """True for a blank requester or the not-signed-in placeholder: nobody to ask."""
    key = (value or "").strip().upper()
    return not key or key.startswith(_PLACEHOLDER_REQUESTER_PREFIX)


def assistant_requester(*candidates: str | None) -> str | None:
    """The first real person among the assistant's requesters, trimmed; None when
    every one is blank or a placeholder, so the owner search moves on to the
    goods recipient and then the HOD instead of waiting on nobody (11 Dec 2026)."""
    for value in candidates:
        if not is_placeholder_requester(value):
            return (value or "").strip()
    return None


def is_object_id(value: str | None) -> bool:
    try:
        uuid.UUID((value or "").strip())
    except ValueError:
        return False
    return True


# --- reaching a SAP user ------------------------------------------------------

#: Local parts SAP uses for "no address" (UserDetailsSet holds x@blackmountain.co.za).
_PLACEHOLDER_LOCAL_PARTS = frozenset({"x", "xx", "xxx", "na", "n/a", "none", "noreply", "no-reply", "dummy", "test"})


def usable_email(email: str | None) -> str | None:
    """An address worth matching on, lower-cased; None for a blank,
    malformed or placeholder one."""
    value = (email or "").strip().lower()
    local, at, domain = value.partition("@")
    if not at or not local or "." not in domain or local in _PLACEHOLDER_LOCAL_PARTS or len(local) < 2:
        return None
    return value


def match_sap_users(
    sap_emails: Iterable[tuple[str, str | None]], app_users: Iterable[tuple[str, str | None]]
) -> dict[str, str]:
    """SAP user ID (lower-cased) -> Entra object ID, for the SAP users whose
    e-mail a signed-in user shares. ``app_users`` is ``(oid, email)`` in
    insert order, so a user's latest address wins. Pure, for the tests."""
    latest: dict[str, str] = {}
    for oid, email in app_users:
        address = usable_email(email)
        if oid and address:
            latest[oid] = address
    by_address: dict[str, set[str]] = {}
    for oid, address in latest.items():
        by_address.setdefault(address, set()).add(oid)
    by_local = Counter(address.partition("@")[0] for address in by_address)
    oid_by_local = {address.partition("@")[0]: oids for address, oids in by_address.items()}

    matched: dict[str, str] = {}
    for user_id, email in sap_emails:
        key = (user_id or "").strip().lower()
        address = usable_email(email)
        if not key or not address:
            continue
        exact = by_address.get(address)
        if exact and len(exact) == 1:
            matched[key] = next(iter(exact))
            continue
        local = address.partition("@")[0]
        same_local = oid_by_local.get(local)
        if not exact and by_local[local] == 1 and same_local and len(same_local) == 1:
            matched[key] = next(iter(same_local))
    return matched


def load_creator_aliases(db) -> dict[str, str]:
    """SAP user ID (lower-cased) -> Entra object ID, from UserDetailsSet and
    ``app_user``. Empty when UserDetailsSet is not there to read (a system
    before the December transport) -- nobody is then reachable this way.

    A SAP user SAP itself no longer returns (flagged by the whole read,
    ``app.ingest.sap_removed``) is left out: the exception goes to the next
    owner rather than to someone SAP has removed."""
    from sqlalchemy import select, text
    from sqlalchemy.exc import DBAPIError

    from app.ingest.sap_removed import flagged_row_keys
    from app.ingest.sync_rows import norm_key
    from app.models.app_user import AppUser

    # In a savepoint: a detection run calls this mid-transaction, and a view
    # that is not there must not roll back what the run has already done.
    try:
        with db.begin_nested():
            sap = db.execute(text("SELECT user_id, email FROM n_user_details WHERE user_id <> ''")).all()
            users = db.execute(select(AppUser.oid, AppUser.email).order_by(AppUser.id)).all()
    except DBAPIError as error:
        logger.info("I13 owners: n_user_details or app_user not readable (%s)", error.__class__.__name__)
        return {}
    gone = flagged_row_keys(db, "raw_user_details")
    if gone:
        kept = [r for r in sap if norm_key(r[0]) not in gone]
        logger.info("I13 owners: %d SAP user(s) SAP no longer returns left out", len(sap) - len(kept))
        sap = kept
    matched = match_sap_users(((r[0], r[1]) for r in sap), ((r[0], r[1]) for r in users))
    logger.info("I13 owners: %d of %d SAP users matched to a signed-in user", len(matched), len(sap))
    return matched


_CACHE_SECONDS = 10 * 60
_lock = threading.Lock()
_cached: tuple[float, dict[str, str]] = (0.0, {})


def cached_creator_aliases(db) -> dict[str, str]:
    """:func:`load_creator_aliases`, read at most every ten minutes -- for the
    Exceptions screen, which asks on every page."""
    global _cached
    with _lock:
        at, aliases = _cached
    if time.monotonic() - at < _CACHE_SECONDS and at:
        return aliases
    aliases = load_creator_aliases(db)
    with _lock:
        _cached = (time.monotonic(), aliases)
    return aliases


def clear_cache() -> None:
    """For tests."""
    global _cached
    with _lock:
        _cached = (0.0, {})


def notification_aliases(configured: Mapping[str, str], creators: Mapping[str, str]) -> dict[str, str]:
    """Who each owner name stands for, for the notification service: the SAP
    users matched by e-mail, with ``I13_REQUESTER_RECIPIENTS`` winning where it
    names the same person -- an administrator's word beats a match."""
    return {**creators, **configured}


def owner_reachable(owner: str | None, aliases: Mapping[str, str]) -> bool | None:
    """Whether a notification to ``owner`` reaches somebody: an object ID, or a
    name with a known account. None when there is no owner."""
    who = (owner or "").strip()
    if not who:
        return None
    return is_object_id(who) or who.lower() in aliases
