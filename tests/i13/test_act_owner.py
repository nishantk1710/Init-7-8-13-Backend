"""Who owns an I13 exception (11 Dec 2026): the reservation's SAP creator
(RKPF-USNAM) first, then the assistant's requester, then the goods recipient
(RESB-WEMPF); nobody -> straight to the plant's HOD. A waiting exception whose
owner changes is handed over with a fresh deadline. And how a SAP user is
reached: their UserDetailsSet e-mail matched to a signed-in user.
"""

import dataclasses
from datetime import datetime, timedelta, timezone

from app.initiatives.i13.act.domain import EventType, ExceptionStatus, RoutingStatus
from app.initiatives.i13.act.service import detect_exceptions, send_requester_reminders
from app.initiatives.i13.act_owner import (
    OwnerSource,
    assistant_requester,
    is_placeholder_requester,
    is_system_user,
    match_sap_users,
    notification_aliases,
    owner_reachable,
    parse_system_users,
    sap_creator,
    usable_email,
)
from tests.i13.conftest import FakeEscalationRecipientProvider, FakeExceptionRepository, FakeNotificationPort
from tests.i13.test_act_service import _ledger_entry, _plan

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
KEY = ("1000000000", "0001")
NO_PLAN_ID = "ACT-NO_PLAN-1000000000-0001"
OID = "11111111-2222-3333-4444-555555555555"


def _run(
    as_of=NOW,
    *,
    entries=None,
    plans=(),
    repository=None,
    port=None,
    wempf=None,
    hods=None,
    system_users=("MII_*",),
    breach_days=7,
):
    repository = repository or FakeExceptionRepository()
    port = port or FakeNotificationPort()
    result = detect_exceptions(
        as_of,
        ledger_entries=list(entries if entries is not None else [_ledger_entry()]),
        plans=list(plans),
        repository=repository,
        notification_port=port,
        plan_breach_grace_days=breach_days,
        requester_response_days=5,
        requester_by_reservation={KEY: wempf} if wempf else {},
        system_users=system_users,
        escalation_recipient_provider=FakeEscalationRecipientProvider(hods) if hods is not None else None,
    )
    return repository, port, result


# --- the owner order ------------------------------------------------------------


def test_the_sap_creator_owns_a_non_ai_exception_before_the_goods_recipient():
    repository, port, result = _run(entries=[_ledger_entry(created_by="KKUNDERU")], wempf="Darren")
    exception = repository.get(NO_PLAN_ID)
    assert exception.owner_requester_id == "KKUNDERU"
    assert exception.evidence["owner_source"] == OwnerSource.SAP_CREATOR.value
    assert exception.status is ExceptionStatus.AWAITING_REQUESTER
    assert result.routed == 1 and {i.recipient for i in port.sent} == {"KKUNDERU"}


def test_the_sap_creator_owns_an_assistant_exception_before_the_assistant_requester():
    plan = _plan()
    repository, _, _ = _run(entries=[_ledger_entry(created_by="KKUNDERU")], plans=[plan])
    exception = repository.get("ACT-PLAN_BREACH-PLAN-1")
    assert exception.owner_requester_id == "KKUNDERU"
    assert exception.evidence["owner_source"] == OwnerSource.SAP_CREATOR.value


def test_without_a_creator_the_assistant_requester_still_owns_it():
    repository, _, _ = _run(entries=[_ledger_entry()], plans=[_plan()])
    exception = repository.get("ACT-PLAN_BREACH-PLAN-1")
    assert exception.owner_requester_id == "REQ1"
    assert exception.evidence["owner_source"] == OwnerSource.ASSISTANT.value


def test_a_system_account_is_skipped_for_the_goods_recipient():
    repository, _, _ = _run(entries=[_ledger_entry(created_by="MII_ORDERS")], wempf="Darren")
    exception = repository.get(NO_PLAN_ID)
    assert exception.owner_requester_id == "Darren"
    assert exception.evidence["owner_source"] == OwnerSource.GOODS_RECIPIENT.value


# --- nobody: straight to the HOD --------------------------------------------------


def test_with_no_owner_it_goes_straight_to_the_hod():
    repository, port, result = _run(hods={"1000": "HOD1"})
    exception = repository.get(NO_PLAN_ID)
    assert exception.status is ExceptionStatus.ESCALATED
    assert exception.owner_requester_id is None
    assert exception.current_assignee_id == "HOD1" and exception.routing_status is RoutingStatus.RESOLVED
    assert exception.escalated_at == NOW
    assert exception.evidence["owner_source"] == OwnerSource.NONE.value
    assert result.to_hod == 1 and result.routed == 0
    assert {i.recipient for i in port.sent} == {"HOD1"} and len(port.sent) == 2  # queue + email
    events = [e.event_type for e in repository.list_events(NO_PLAN_ID)]
    assert events[:2] == [EventType.DETECTED, EventType.ESCALATED_TO_HOD]


def test_with_no_hod_for_the_plant_it_waits_open():
    repository, port, result = _run(hods={"9999": "HOD9"})
    assert repository.get(NO_PLAN_ID).status is ExceptionStatus.OPEN
    assert result.to_hod == 0 and port.sent == []


def test_without_the_hod_rule_it_waits_open_as_before():
    repository, port, _ = _run(hods=None)
    assert repository.get(NO_PLAN_ID).status is ExceptionStatus.OPEN and port.sent == []


def test_one_left_open_before_goes_to_the_hod_on_the_next_run():
    repository, _, _ = _run(hods=None)
    _, _, result = _run(NOW + timedelta(days=1), repository=repository, hods={"1000": "HOD1"})
    assert result.to_hod == 1
    assert repository.get(NO_PLAN_ID).status is ExceptionStatus.ESCALATED


# --- handing a waiting exception to a new owner ----------------------------------------


def test_a_waiting_exception_moves_to_the_creator_with_a_fresh_deadline():
    repository, _, _ = _run(wempf="Darren")
    assert repository.get(NO_PLAN_ID).owner_requester_id == "Darren"

    later = NOW + timedelta(days=4)
    port = FakeNotificationPort()
    _, _, result = _run(
        later, entries=[_ledger_entry(created_by="KKUNDERU")], repository=repository, port=port, wempf="Darren"
    )
    exception = repository.get(NO_PLAN_ID)
    assert result.reassigned == 1
    assert exception.status is ExceptionStatus.AWAITING_REQUESTER
    assert exception.owner_requester_id == exception.current_assignee_id == "KKUNDERU"
    assert exception.requester_due_at == later + timedelta(days=5)
    assert exception.evidence["owner_source"] == OwnerSource.SAP_CREATOR.value
    assert {i.recipient for i in port.sent} == {"KKUNDERU"} and len(port.sent) == 2
    changed = [e for e in repository.list_events(NO_PLAN_ID) if e.event_type is EventType.OWNER_CHANGED]
    assert len(changed) == 1 and changed[0].metadata["from_owner"] == "Darren"


def test_an_owner_is_never_handed_down_to_a_weaker_source():
    repository, _, _ = _run(entries=[_ledger_entry(created_by="KKUNDERU")], wempf="Darren")
    # A run that cannot see the creator: the goods recipient does not take it back.
    _, port, result = _run(NOW + timedelta(days=1), repository=repository, wempf="Darren")
    assert result.reassigned == 0 and port.sent == []
    exception = repository.get(NO_PLAN_ID)
    assert exception.owner_requester_id == "KKUNDERU" and exception.requester_due_at == NOW + timedelta(days=5)


def test_the_same_owner_again_is_not_handed_over():
    repository, _, _ = _run(entries=[_ledger_entry(created_by="KKUNDERU")])
    _, port, result = _run(NOW + timedelta(days=1), entries=[_ledger_entry(created_by="KKUNDERU")], repository=repository)
    assert result.reassigned == 0 and port.sent == []


def test_reminders_count_from_the_hand_over():
    start = NOW
    repository, _, _ = _run(start, plans=[_plan()], entries=[_ledger_entry()], breach_days=14)
    exception_id = "ACT-PLAN_BREACH-PLAN-1"
    port = FakeNotificationPort()

    def remind(at):
        return send_requester_reminders(at, repository=repository, notification_port=port, every_days=3).reminded

    assert remind(start + timedelta(days=3)) == 1  # reminder 1 to REQ1
    _run(start + timedelta(days=4), plans=[_plan()], entries=[_ledger_entry(created_by="KKUNDERU")],
         repository=repository, breach_days=14)
    assert repository.get(exception_id).owner_requester_id == "KKUNDERU"
    assert remind(start + timedelta(days=6)) == 0  # 2 days after the hand-over
    assert remind(start + timedelta(days=7)) == 1  # the new owner's reminder 1
    assert port.sent[-1].recipient == "KKUNDERU"


# --- the not-signed-in placeholder is nobody ----------------------------------------------

PLAN_BREACH_ID = "ACT-PLAN_BREACH-PLAN-1"


def test_placeholder_requesters_are_nobody():
    assert is_placeholder_requester("UNAUTHENTICATED-FRONTEND")
    assert is_placeholder_requester(" unauthenticated_local_user ")
    assert is_placeholder_requester("") and is_placeholder_requester(None)
    assert not is_placeholder_requester("REQ1")
    assert assistant_requester("UNAUTHENTICATED-FRONTEND", " REQ1 ") == "REQ1"
    assert assistant_requester(None, "UNAUTHENTICATED_LOCAL_USER") is None


def test_a_placeholder_requester_falls_through_to_the_goods_recipient():
    plan = _plan(requester="UNAUTHENTICATED-FRONTEND")
    repository, port, _ = _run(plans=[plan], wempf="Darren")
    exception = repository.get(PLAN_BREACH_ID)
    assert exception.owner_requester_id == "Darren"
    assert exception.evidence["owner_source"] == OwnerSource.GOODS_RECIPIENT.value
    assert "UNAUTHENTICATED-FRONTEND" not in {i.recipient for i in port.sent}


def test_a_placeholder_requester_with_nobody_else_goes_to_the_hod():
    plan = _plan(requester="UNAUTHENTICATED-FRONTEND")
    repository, _, result = _run(plans=[plan], hods={"1000": "HOD1"})
    exception = repository.get(PLAN_BREACH_ID)
    assert exception.status is ExceptionStatus.ESCALATED and exception.current_assignee_id == "HOD1"
    assert exception.owner_requester_id is None


def _held_by_placeholder():
    """A breach routed to the placeholder by a run from before 11 Dec 2026."""
    repository, _, _ = _run(plans=[_plan()])
    exception = repository.get(PLAN_BREACH_ID)
    evidence = {k: v for k, v in exception.evidence.items() if k != "owner_source"}
    repository.upsert(
        dataclasses.replace(
            exception,
            owner_requester_id="UNAUTHENTICATED-FRONTEND",
            current_assignee_id="UNAUTHENTICATED-FRONTEND",
            evidence=evidence,
        )
    )
    return repository


def test_one_waiting_on_the_placeholder_moves_to_a_real_owner():
    repository = _held_by_placeholder()
    later = NOW + timedelta(days=1)
    _, port, result = _run(later, plans=[_plan(requester="UNAUTHENTICATED-FRONTEND")], repository=repository,
                           wempf="Darren")
    exception = repository.get(PLAN_BREACH_ID)
    assert result.reassigned == 1
    assert exception.owner_requester_id == "Darren" and exception.requester_due_at == later + timedelta(days=7)
    assert {i.recipient for i in port.sent} == {"Darren"}


def test_one_waiting_on_the_placeholder_with_nobody_else_goes_to_the_hod():
    repository = _held_by_placeholder()
    _, port, result = _run(NOW + timedelta(days=1), plans=[_plan(requester="UNAUTHENTICATED-FRONTEND")],
                           repository=repository, hods={"1000": "HOD1"})
    exception = repository.get(PLAN_BREACH_ID)
    assert result.to_hod == 1
    assert exception.status is ExceptionStatus.ESCALATED and exception.current_assignee_id == "HOD1"
    assert {i.recipient for i in port.sent} == {"HOD1"}


def test_a_real_owner_waiting_with_nobody_found_now_is_left_alone():
    repository, _, _ = _run(plans=[_plan()])
    _, port, result = _run(NOW + timedelta(days=1), plans=[_plan(requester="UNAUTHENTICATED-FRONTEND")],
                           repository=repository, hods={"1000": "HOD1"})
    assert result.to_hod == 0 and port.sent == []
    assert repository.get(PLAN_BREACH_ID).owner_requester_id == "REQ1"


# --- system users ----------------------------------------------------------------------


def test_system_user_patterns():
    patterns = parse_system_users(" mii_* , BATCHJOB ")
    assert patterns == ("MII_*", "BATCHJOB")
    assert is_system_user("MII_ORDERS", patterns) and is_system_user("batchjob", patterns)
    assert not is_system_user("KKUNDERU", patterns) and not is_system_user("", patterns)
    assert sap_creator(" KKUNDERU ", patterns) == "KKUNDERU"
    assert sap_creator("MII_X", patterns) is None and sap_creator(None, patterns) is None


# --- reaching a SAP user ---------------------------------------------------------------------


def test_usable_email_drops_placeholders():
    assert usable_email(" Kim.Kunderu@Vedantaresources.co.za ") == "kim.kunderu@vedantaresources.co.za"
    assert usable_email("x@blackmountain.co.za") is None
    assert usable_email("noreply@blackmountain.co.za") is None
    assert usable_email("not-an-address") is None
    assert usable_email(None) is None


def test_sap_users_match_signed_in_users_by_address_then_by_name_part():
    sap = [
        ("KKUNDERU", "kim.kunderu@vedantaresources.co.za"),  # exact
        ("DJONES", "darren.jones@blackmountain.co.za"),  # other domain, one match on the name part
        ("ASMITH", "a.smith@blackmountain.co.za"),  # name part shared by two signed-in users
        ("PLACEHOLDER", "x@blackmountain.co.za"),
        ("NOBODY", "nobody.here@blackmountain.co.za"),
    ]
    users = [
        ("oid-kim-old", "kim.old@vedantaresources.co.za"),
        ("oid-kim", "Kim.Kunderu@vedantaresources.co.za"),
        ("oid-darren", "darren.jones@vedantaresources.co.za"),
        ("oid-a1", "a.smith@vedantaresources.co.za"),
        ("oid-a2", "a.smith@vedanta.co.in"),
    ]
    assert match_sap_users(sap, users) == {"kkunderu": "oid-kim", "djones": "oid-darren"}


def test_a_users_latest_address_is_the_one_matched():
    users = [("oid-1", "old.name@vedantaresources.co.za"), ("oid-1", "new.name@vedantaresources.co.za")]
    assert match_sap_users([("U1", "old.name@vedantaresources.co.za")], users) == {}
    assert match_sap_users([("U1", "new.name@vedantaresources.co.za")], users) == {"u1": "oid-1"}


def test_reachability_and_alias_precedence():
    aliases = notification_aliases({"darren": OID}, {"kkunderu": "oid-kim", "darren": "oid-other"})
    assert aliases == {"kkunderu": "oid-kim", "darren": OID}  # the administrator's list wins
    assert owner_reachable("KKUNDERU", aliases) is True
    assert owner_reachable(OID, {}) is True
    assert owner_reachable("STRANGER", aliases) is False
    assert owner_reachable(None, aliases) is None
