"""The admin-configured OAR approval chain: stored, validated, and used by the workflow instead of a constant."""

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import sessionmaker

from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.recommendations import chain_config, routing, workflow
from app.initiatives.i7.recommendations.types import (
    OAR_APPROVAL_CHAIN,
    ApprovalAction as Action,
    ApprovalRole as Role,
    LifecycleStatus,
)
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_recommendation import Recommendation
from app.models.i7_reverse import ReverseConversionRequest

TABLES = [I7ApprovalChainStep.__table__, Recommendation.__table__, ReverseConversionRequest.__table__]


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    for table in TABLES:
        table.to_metadata(metadata).indexes.clear()  # the models declare some indexes twice; SQLite refuses that
    metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        yield db


def test_unconfigured_uses_the_default_four_roles(session):
    assert chain_config.load_oar_chain(session) == OAR_APPROVAL_CHAIN


def test_a_saved_chain_keeps_its_order_and_is_read_back(session):
    chain_config.save_oar_chain(session, ["Plant Head", "Inventory Controller"], "admin-1")
    session.commit()
    assert chain_config.load_oar_chain(session) == (Role.PLANT_HEAD, Role.INVENTORY_CONTROLLER)


def test_saving_again_replaces_rather_than_appends(session):
    chain_config.save_oar_chain(session, ["Plant Head", "Commercial Head"], "a")
    chain_config.save_oar_chain(session, ["Engineering Head"], "a")
    assert chain_config.load_oar_chain(session) == (Role.ENGINEERING_HEAD,)


@pytest.mark.parametrize(
    "roles, code",
    [
        ([], "APPROVAL_CHAIN_EMPTY"),
        (["Plant Head", "Plant Head"], "APPROVAL_CHAIN_DUPLICATE_ROLE"),
        (["End User"], "APPROVAL_CHAIN_UNKNOWN_ROLE"),
        (["Nobody"], "APPROVAL_CHAIN_UNKNOWN_ROLE"),
    ],
)
def test_an_invalid_chain_is_refused_and_nothing_is_stored(session, roles, code):
    with pytest.raises(chain_config.ChainConfigError) as caught:
        chain_config.save_oar_chain(session, roles, "a")
    assert caught.value.code == code
    assert chain_config.load_oar_chain(session) == OAR_APPROVAL_CHAIN


def test_a_change_is_refused_while_a_conversion_request_is_mid_approval(session):
    session.add(
        ReverseConversionRequest(
            sap_material_number="M1", sap_plant_code="1300", status="PENDING_APPROVAL", chain_index=1,
            adjustment_count=0, run_id=1, reason="r", confidence="HIGH", detail="d", submitted_by="p", submitted_at=workflow.event_timestamp(),
            updated_at=workflow.event_timestamp(),
        )
    )
    session.commit()
    with pytest.raises(chain_config.ChainConfigError) as caught:
        chain_config.save_oar_chain(session, ["Plant Head"], "a")
    assert caught.value.code == "APPROVAL_CHAIN_IN_USE"


def test_oar_recommendations_follow_the_configured_chain_but_rop_max_ones_do_not(session):
    chain_config.save_oar_chain(session, ["Commercial Head", "Plant Head"], "a")
    chain = chain_config.load_oar_chain(session)
    policy = PolicyDocument()
    assert routing.route_for(True, "CRITICAL", policy, chain) == (Role.COMMERCIAL_HEAD, Role.PLANT_HEAD)
    assert routing.route_for(False, "CRITICAL", policy, chain)[0] is Role.END_USER


def test_the_state_machine_walks_the_configured_chain_to_sap_pending(session):
    chain_config.save_oar_chain(session, ["Commercial Head", "Plant Head"], "a")
    route = chain_config.load_oar_chain(session)
    state = workflow.submit(workflow.start(LifecycleStatus.READY_FOR_REVIEW, route))
    state = workflow.apply_action(state, Action.APPROVE, Role.COMMERCIAL_HEAD, None)
    assert state.pending_role is Role.PLANT_HEAD
    state = workflow.apply_action(state, Action.APPROVE, Role.PLANT_HEAD, None)
    assert state.status is LifecycleStatus.SAP_EXECUTION_PENDING
