"""The admin-configured OAR approval chain: stored, validated, and used by the workflow instead of a constant."""

import pytest
from sqlalchemy import MetaData, create_engine, func, select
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
    assert chain_config.load_chain(session, "oar") == OAR_APPROVAL_CHAIN


def test_a_saved_chain_keeps_its_order_and_is_read_back(session):
    chain_config.save_chain(session, "oar", ["Plant Head", "Inventory Controller"], "admin-1")
    session.commit()
    assert chain_config.load_chain(session, "oar") == (Role.PLANT_HEAD, Role.INVENTORY_CONTROLLER)


def test_saving_again_adds_a_version_and_the_latest_is_in_force(session):
    chain_config.save_chain(session, "oar", ["Plant Head", "Commercial Head"], "a")
    chain_config.save_chain(session, "oar", ["Engineering Head"], "a")
    assert chain_config.load_chain(session, "oar") == (Role.ENGINEERING_HEAD,)


def test_a_save_never_edits_or_deletes_an_earlier_one(session):
    chain_config.save_chain(session, "oar", ["Plant Head", "Commercial Head"], "a")
    chain_config.save_chain(session, "oar", ["Engineering Head"], "b")
    rows = session.execute(
        select(I7ApprovalChainStep.version, I7ApprovalChainStep.position, I7ApprovalChainStep.role, I7ApprovalChainStep.updated_by)
        .order_by(I7ApprovalChainStep.version, I7ApprovalChainStep.position)
    ).all()
    assert [tuple(r) for r in rows] == [
        (1, 0, "Plant Head", "a"), (1, 1, "Commercial Head", "a"), (2, 0, "Engineering Head", "b"),
    ]


def test_saving_the_same_chain_again_adds_no_version(session):
    chain_config.save_chain(session, "oar", ["Plant Head"], "a")
    chain_config.save_chain(session, "oar", ["Plant Head"], "a")
    assert session.scalar(select(func.max(I7ApprovalChainStep.version))) == 1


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
        chain_config.save_chain(session, "oar", roles, "a")
    assert caught.value.code == code
    assert chain_config.load_chain(session, "oar") == OAR_APPROVAL_CHAIN



def test_oar_recommendations_follow_the_configured_chain_but_rop_max_ones_do_not(session):
    chain_config.save_chain(session, "oar", ["Commercial Head", "Plant Head"], "a")
    chains = chain_config.load_chains(session)
    policy = PolicyDocument()
    assert routing.route_for(True, "CRITICAL", policy, chains) == (Role.COMMERCIAL_HEAD, Role.PLANT_HEAD)
    assert routing.route_for(False, "CRITICAL", policy, chains)[0] is Role.END_USER


def test_the_state_machine_walks_the_configured_chain_to_sap_pending(session):
    chain_config.save_chain(session, "oar", ["Commercial Head", "Plant Head"], "a")
    route = chain_config.load_chain(session, "oar")
    state = workflow.submit(workflow.start(LifecycleStatus.READY_FOR_REVIEW, route))
    state = workflow.apply_action(state, Action.APPROVE, Role.COMMERCIAL_HEAD, None)
    assert state.pending_role is Role.PLANT_HEAD
    state = workflow.apply_action(state, Action.APPROVE, Role.PLANT_HEAD, None)
    assert state.status is LifecycleStatus.SAP_EXECUTION_PENDING


def test_the_stock_item_chain_is_stored_separately_and_drives_rop_max_routing(session):
    chain_config.save_chain(session, "stock", ["Warehouse Supervisor", "End User"], "a")
    chains = chain_config.load_chains(session)
    policy = PolicyDocument()
    assert routing.route_for(False, "CRITICAL", policy, chains) == (Role.WAREHOUSE_SUPERVISOR, Role.END_USER)
    assert routing.route_for(False, None, policy, chains) == (Role.WAREHOUSE_SUPERVISOR, Role.END_USER)
    assert chains.oar == OAR_APPROVAL_CHAIN  # the OAR chain is untouched


def test_each_chain_only_accepts_its_own_roles(session):
    with pytest.raises(chain_config.ChainConfigError) as caught:
        chain_config.save_chain(session, "stock", ["Plant Head"], "a")
    assert caught.value.code == "APPROVAL_CHAIN_UNKNOWN_ROLE"
    with pytest.raises(chain_config.ChainConfigError):
        chain_config.save_chain(session, "oar", ["End User"], "a")
    with pytest.raises(chain_config.ChainConfigError) as unknown:
        chain_config.check_kind("nope")
    assert unknown.value.code == "APPROVAL_CHAIN_UNKNOWN"



def test_a_missing_chain_table_falls_back_to_the_defaults_and_keeps_the_session_usable():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    Recommendation.__table__.to_metadata(metadata).indexes.clear()  # no chain table: the migration has not run
    metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        assert chain_config.load_chains(db) == chain_config.Chains()  # oar default, stock unset
        assert chain_config.load_chain(db, "stock") == chain_config.DEFAULTS["stock"]
        assert db.scalar(select(func.count()).select_from(Recommendation)) == 0  # the session still works


# --- a saved chain applies at once, including to items already in approval --------------------------------


def _recommendation(db, rid, status, chain_index, is_oar, criticality="CRITICAL"):
    row = Recommendation(
        recommendation_id=rid, sap_material_number=rid, sap_plant_code="1300", status=status, is_oar=is_oar,
        chain_index=chain_index, criticality=criticality, feature_run_id=1, forecast_run_id=1, inventory_run_id=1,
        oar_run_id=1, policy_id="p", policy_version=1, formula_version="f", impact_status="X",
    )
    db.add(row)
    db.flush()
    return row


def _request(db, material, status, chain_index, pending):
    row = ReverseConversionRequest(
        sap_material_number=material, sap_plant_code="1300", status=status, chain_index=chain_index,
        pending_role=pending, adjustment_count=0, run_id=1, reason="r", confidence="HIGH", detail="d",
        submitted_by="p", submitted_at=workflow.event_timestamp(), updated_at=workflow.event_timestamp(),
    )
    db.add(row)
    db.flush()
    return row


OLD = tuple(OAR_APPROVAL_CHAIN)


def test_remap_keeps_a_role_that_is_still_in_the_chain():
    new = (Role.PLANT_HEAD, Role.INVENTORY_CONTROLLER, Role.ENGINEERING_HEAD)
    assert chain_config.remap_index(OLD, new, 1) == 2  # Engineering Head moved from step 2 to step 3


def test_remap_moves_a_removed_pending_role_to_the_next_remaining_one():
    new = (Role.INVENTORY_CONTROLLER, Role.COMMERCIAL_HEAD)  # Engineering Head and Plant Head removed
    assert chain_config.remap_index(OLD, new, 1) == 1  # was waiting on Engineering Head -> Commercial Head
    assert chain_config.remap_index(OLD, new, 2) == 1  # was waiting on Plant Head -> Commercial Head


def test_remap_never_jumps_to_approved_when_everything_after_was_removed():
    new = (Role.INVENTORY_CONTROLLER, Role.ENGINEERING_HEAD)  # Plant Head and Commercial Head removed
    assert chain_config.remap_index(OLD, new, 3) == 1  # was waiting on Commercial Head -> last role of the new chain


def test_saving_moves_an_oar_recommendation_and_a_conversion_request_onto_the_new_chain(session):
    rec = _recommendation(session, "R1", "PENDING_APPROVAL", 2, is_oar=True)  # waiting on Plant Head
    req = _request(session, "M1", "PENDING_APPROVAL", 0, "Inventory Controller")  # waiting on Inventory Controller
    chain_config.save_chain(session, "oar", ["Plant Head", "Inventory Controller"], "admin")
    assert rec.chain_index == 0  # Plant Head is now first
    assert (req.chain_index, req.pending_role) == (1, "Inventory Controller")  # and the request follows its role


def test_a_removed_pending_role_hands_the_item_to_the_next_remaining_approver(session):
    req = _request(session, "M1", "PENDING_APPROVAL", 1, "Engineering Head")
    chain_config.save_chain(session, "oar", ["Inventory Controller", "Plant Head", "Commercial Head"], "admin")
    assert (req.chain_index, req.pending_role) == (1, "Plant Head")


def test_saving_the_stock_chain_moves_stock_items_but_not_oar_ones(session):
    stock = _recommendation(session, "S1", "PENDING_APPROVAL", 2, is_oar=False)  # Commercial Manager
    oar = _recommendation(session, "O1", "PENDING_APPROVAL", 1, is_oar=True)
    chain_config.save_chain(session, "stock", ["Commercial Manager", "End User"], "admin")
    assert stock.chain_index == 0
    assert oar.chain_index == 1  # untouched


def test_items_that_are_not_in_approval_are_left_alone(session):
    done = _recommendation(session, "D1", "SAP_EXECUTION_PENDING", 4, is_oar=True)
    rejected = _recommendation(session, "D2", "REJECTED", 0, is_oar=True)
    chain_config.save_chain(session, "oar", ["Plant Head"], "admin")
    assert (done.chain_index, rejected.chain_index) == (4, 0)


def test_the_workflow_follows_the_new_chain_for_an_item_that_was_already_in_approval(session):
    rec = _recommendation(session, "R1", "PENDING_APPROVAL", 0, is_oar=True)  # waiting on Inventory Controller
    chain_config.save_chain(session, "oar", ["Inventory Controller"], "admin")  # now the only approver
    route = chain_config.load_chain(session, "oar")
    state = workflow.WorkflowState(status=LifecycleStatus(rec.status), chain_index=rec.chain_index, route=route)
    state = workflow.apply_action(state, Action.APPROVE, Role.INVENTORY_CONTROLLER, None)
    assert state.status is LifecycleStatus.SAP_EXECUTION_PENDING  # approval then goes on to SAP adoption


def test_the_statements_a_save_runs_compile_for_sql_server():
    """SQLite accepts ``IS 1``; SQL Server does not, so a save 500'd there while every test passed. Compile the very
    statements a save builds for the SQL Server dialect and refuse that form."""
    from sqlalchemy.dialects import mssql

    statements = [
        str(chain_config._in_flight_recommendations().compile(dialect=mssql.dialect())),
        str(chain_config._in_flight_requests().compile(dialect=mssql.dialect())),
    ]
    assert not any(" IS 1" in s or " IS NOT 1" in s or " IS 0" in s for s in statements), statements
