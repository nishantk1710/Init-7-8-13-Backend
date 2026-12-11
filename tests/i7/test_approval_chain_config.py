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
        chain_config.save_chain(session, "oar", ["Plant Head"], "a")
    assert caught.value.code == "APPROVAL_CHAIN_IN_USE"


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


def test_a_stock_item_mid_approval_blocks_only_the_stock_chain(session):
    session.add(
        Recommendation(
            recommendation_id="R1", sap_material_number="M1", sap_plant_code="1300", status="PENDING_APPROVAL",
            is_oar=False, chain_index=0, feature_run_id=1, forecast_run_id=1, inventory_run_id=1, oar_run_id=1,
            policy_id="p", policy_version=1, formula_version="f", impact_status="X",
        )
    )
    session.flush()
    chain_config.save_chain(session, "oar", ["Plant Head"], "a")  # unaffected
    with pytest.raises(chain_config.ChainConfigError) as caught:
        chain_config.save_chain(session, "stock", ["End User"], "a")
    assert caught.value.code == "APPROVAL_CHAIN_IN_USE"


def test_a_missing_chain_table_falls_back_to_the_defaults_and_keeps_the_session_usable():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    Recommendation.__table__.to_metadata(metadata).indexes.clear()  # no chain table: the migration has not run
    metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        assert chain_config.load_chains(db) == chain_config.Chains()  # oar default, stock unset
        assert chain_config.load_chain(db, "stock") == chain_config.DEFAULTS["stock"]
        assert db.scalar(select(func.count()).select_from(Recommendation)) == 0  # the session still works


def test_the_in_flight_checks_compile_for_sql_server():
    """SQLite accepts ``IS 1``; SQL Server does not (it is a syntax error), so a save 500'd there while every test
    passed. Compile the very statements the checks run for the SQL Server dialect and refuse that form."""
    from sqlalchemy import false, func, or_, select, true
    from sqlalchemy.dialects import mssql

    from app.initiatives.i7.recommendations import chain_config as cc

    captured: list[str] = []

    class Recorder:
        def scalar(self, statement):
            captured.append(str(statement.compile(dialect=mssql.dialect())))
            return 0

    for kind in ("oar", "stock"):
        cc._in_flight_count(Recorder(), kind)

    assert captured and not any(" IS 1" in sql or " IS NOT 1" in sql or " IS 0" in sql for sql in captured), captured
