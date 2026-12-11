"""Every filter on the Recommendations list searches the whole catalogue, not one page.

The material search, criticality, demand pattern, status and stockout risk used to be applied
by the browser to the 50 rows it had been sent, so a material on page 200 could never be found
and the footer count (the server's) contradicted the table (the browser's). They are database
filters now, and ``total`` follows them.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.dialects import mssql
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7 import recommendations as api
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant

BASE = datetime(2026, 10, 1, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (Recommendation, ApprovalLedgerEntry, DecliningDemandEvaluation, StagedMaterial, StagedMaterialPlant):
        copy = model.__table__.to_metadata(metadata)
        copy.indexes.clear()
    I7ApprovalChainStep.__table__.to_metadata(metadata)  # read by the approval routing
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


_counter = {"n": 0}


def rec(material, *, status="READY_FOR_REVIEW", criticality=None, demand_class=None, plant="1300"):
    _counter["n"] += 1
    return Recommendation(
        recommendation_id=f"REC-{material}-{plant}", sap_material_number=material, sap_plant_code=plant,
        feature_run_id=1, forecast_run_id=1, inventory_run_id=1, oar_run_id=1, policy_id="p",
        policy_version=1, formula_version="f", status=status, impact_status="X", criticality=criticality,
        demand_class=demand_class, generated_at=BASE + timedelta(minutes=_counter["n"]),
    )


def described(material, description):
    return StagedMaterial(sap_material_number=material, description=description, staging_run_id=1, source_table="n_mara")


def listing(db, *, page=1, page_size=50, **filters):
    args = dict(
        status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None,
        criticality=None, generated_from=None, generated_to=None, demand_type=None, search=None,
        criticality_level=None, status_group=None, risk=None,
    )
    args.update(filters)
    return api.list_recommendations(
        session=db, page=page, page_size=page_size, sort="generated_at", sort_desc=True, **args
    )


def materials(response):
    return sorted(item.material for item in response.items)


# --- Material search -----------------------------------------------------------


def test_a_material_far_beyond_the_first_page_is_found_by_search(db):
    # 120 materials, newest first: the one we want is the oldest, on page 3 of 50.
    db.add(rec("000000008000005029"))
    db.add_all([rec(f"00000000{n:010d}") for n in range(1, 120)])
    db.commit()
    assert "000000008000005029" not in materials(listing(db, page=1))
    found = listing(db, search="8000005029")
    assert materials(found) == ["000000008000005029"]
    assert found.total == 1


def test_a_partial_number_matches_every_material_containing_it_and_the_total_counts_them_all(db):
    db.add_all([rec(f"00000000{n:010d}") for n in range(8000005020, 8000005030)])
    db.add(rec("000000001111111111"))
    db.commit()
    result = listing(db, search="80000050", page_size=3)
    assert result.total == 10 and len(result.items) == 3
    assert len(listing(db, search="80000050", page=4, page_size=3).items) == 1  # the 10th match, on page 4


def test_search_matches_the_description_whatever_its_case(db):
    db.add_all([rec("M1"), rec("M2"), described("M1", "ECCENTRIC HYDROCONE ASSY 60"), described("M2", "Gasket")])
    db.commit()
    assert materials(listing(db, search="hydrocone")) == ["M1"]


def test_search_treats_percent_and_underscore_as_ordinary_characters(db):
    db.add_all([rec("M1"), rec("M_2"), described("M1", "100% pure")])
    db.commit()
    assert materials(listing(db, search="%")) == ["M1"]
    assert materials(listing(db, search="_")) == ["M_2"]


def test_a_blank_search_filters_nothing(db):
    db.add_all([rec("M1"), rec("M2")])
    db.commit()
    assert listing(db, search="   ").total == 2


def test_a_material_in_two_plants_is_listed_once_per_plant_not_multiplied_by_the_description_match(db):
    db.add_all([rec("M1"), rec("M1", plant="1500"), described("M1", "Valve")])
    db.commit()
    result = listing(db, search="valve")
    assert result.total == 2 and sorted(item.plant for item in result.items) == ["1300", "1500"]


# --- Criticality ----------------------------------------------------------------


def criticality_db(db):
    db.add_all([
        rec("C", criticality="CRITICAL"), rec("H", criticality="IMPACT"), rec("M", criticality="INSURANCE"),
        rec("N", criticality="NORMAL"), rec("O", criticality="OBSOLETE"), rec("U"), rec("X", criticality="WEIRD"),
    ])
    db.commit()


@pytest.mark.parametrize(
    "level,expected",
    [("Critical", ["C"]), ("High", ["H"]), ("Medium", ["M"]), ("Low", ["N", "O", "U", "X"])],
)
def test_criticality_level_follows_the_tier_mapping_the_table_uses(db, level, expected):
    criticality_db(db)
    result = listing(db, criticality_level=level)
    assert materials(result) == expected and result.total == len(expected)


# --- Status ---------------------------------------------------------------------


def test_status_group_finds_every_backend_status_behind_the_label(db):
    db.add_all([
        rec("A", status="PENDING_APPROVAL"), rec("B", status="HELD"), rec("C", status="ADJUSTED"),
        rec("D", status="READY_FOR_REVIEW"), rec("E", status="SENT_BACK"), rec("F", status="APPROVED"),
        rec("G", status="SAP_EXECUTION_PENDING"), rec("H", status="REJECTED"), rec("I", status="SAP_EXECUTED"),
        rec("J", status="ADOPTED"), rec("K", status="NOT_EVALUABLE"), rec("L", status="SOMETHING_NEW"),
    ])
    db.commit()
    assert materials(listing(db, status_group="In Approval")) == ["A", "B", "C"]
    assert materials(listing(db, status_group="Returned")) == ["E"]
    assert materials(listing(db, status_group="Approved")) == ["F", "G"]
    assert materials(listing(db, status_group="Rejected")) == ["H"]
    assert materials(listing(db, status_group="Implemented")) == ["I", "J"]
    # An unrecognised status shows as Pending Review in the table, so it is found there.
    assert materials(listing(db, status_group="Pending Review")) == ["D", "K", "L"]


# --- Stockout risk --------------------------------------------------------------


def test_risk_is_only_ever_raised_by_a_recommendation_still_awaiting_a_decision(db):
    db.add_all([
        rec("OPEN-CRIT", criticality="CRITICAL"),
        rec("OPEN-IMPACT", status="PENDING_APPROVAL", criticality="IMPACT"),
        rec("OPEN-INS", status="SENT_BACK", criticality="INSURANCE"),
        rec("OPEN-NORMAL", criticality="NORMAL"),
        rec("OPEN-NOTIER"),
        rec("DONE-CRIT", status="APPROVED", criticality="CRITICAL"),
    ])
    db.commit()
    assert materials(listing(db, risk="critical")) == ["OPEN-CRIT"]
    # "high" is the merged tier the pages show: IMPACT and CRITICAL together.
    assert materials(listing(db, risk="high")) == ["OPEN-CRIT", "OPEN-IMPACT"]
    assert materials(listing(db, risk="medium")) == ["OPEN-INS"]
    assert materials(listing(db, risk="low")) == ["DONE-CRIT", "OPEN-NORMAL", "OPEN-NOTIER"]


# --- Demand pattern and combining -----------------------------------------------


def test_demand_pattern_and_the_other_filters_combine_and_the_total_follows(db):
    db.add_all([
        rec("A", demand_class="LUMPY", criticality="CRITICAL"),
        rec("B", demand_class="LUMPY", criticality="NORMAL"),
        rec("C", demand_class="SMOOTH", criticality="CRITICAL"),
        rec("D", demand_class="LUMPY", criticality="CRITICAL", plant="1500"),
    ])
    db.commit()
    result = listing(db, demand_class="LUMPY", criticality_level="Critical", plant="1300")
    assert materials(result) == ["A"] and result.total == 1


def test_filters_apply_to_the_newest_row_of_each_material_plant_only(db):
    old = rec("M1", criticality="CRITICAL")
    old.recommendation_id = "REC-M1-old"
    old.feature_run_id = 0
    db.add(old)
    db.add(rec("M1", criticality="NORMAL"))  # the newer row: M1 is no longer critical
    db.commit()
    assert listing(db, criticality_level="Critical").total == 0


# --- The SQL the database receives ----------------------------------------------


def test_the_new_filters_compile_for_sql_server_without_a_window_function_or_is_one(db):
    db.add(rec("M1", criticality="CRITICAL"))
    db.commit()
    dialect = mssql.dialect()
    dialect._supports_offset_fetch = True
    seen: list[str] = []
    real = db.execute

    def recording(statement, *args, **kw):
        seen.append(str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True})))
        return real(statement, *args, **kw)

    db.execute = recording  # type: ignore[method-assign]
    listing(db, search="M1", criticality_level="Low", status_group="Pending Review", risk="critical",
            demand_class="LUMPY")
    joined = "\n".join(seen)
    assert not re.search(r"row_number", joined, re.I)
    assert not re.search(r"\bIS 1\b", joined)
    assert "LIKE" in joined.upper()


# --- has_recommended: only recommendations with something recommended -------------------------------


def valued(material, *, rop=None, safety=None, max_stock=None, **kw):
    row = rec(material, **kw)
    row.recommended_rop, row.recommended_safety_stock, row.recommended_max_stock = rop, safety, max_stock
    return row


def test_has_recommended_keeps_a_row_with_at_least_one_recommended_value_and_drops_one_with_none(db):
    db.add_all([
        valued("ALL3", rop=5, safety=2, max_stock=9), valued("ONE", safety=2), valued("NONE", status="NOT_EVALUABLE"),
    ])
    db.commit()
    assert materials(listing(db)) == ["ALL3", "NONE", "ONE"]  # off by default: nothing changes for existing callers
    kept = listing(db, has_recommended=True)
    assert materials(kept) == ["ALL3", "ONE"]
    assert kept.total == 2  # the footer count follows the filter


def test_a_recommended_zero_is_a_value_not_a_missing_one(db):
    db.add_all([valued("ZERO", rop=0), valued("NONE")])
    db.commit()
    assert materials(listing(db, has_recommended=True)) == ["ZERO"]


def test_has_recommended_combines_with_search_and_paging(db):
    db.add_all([valued(f"M{i:02d}", rop=1) for i in range(7)] + [valued("M99"), valued("OLD", rop=1)])
    db.commit()
    first = listing(db, has_recommended=True, page=1, page_size=3)
    assert first.total == 8 and len(first.items) == 3  # M99 has nothing recommended, so it is not counted
    third = listing(db, has_recommended=True, page=3, page_size=3)
    assert third.total == 8 and len(third.items) == 2
    assert materials(listing(db, has_recommended=True, search="M99")) == []
    assert materials(listing(db, has_recommended=True, search="M03")) == ["M03"]


def test_has_recommended_compiles_for_sql_server():
    statement = api._apply_filters(
        api.select(api.Recommendation.id), status=None, plant=None, material=None, demand_class=None, is_oar=None,
        confidence=None, criticality=None, generated_from=None, generated_to=None, has_recommended=True,
    )
    sql = str(statement.compile(dialect=mssql.dialect()))
    assert sql.count("IS NOT NULL") == 3 and " OR " in sql


# --- Sorting by Value change ---------------------------------------------------


def priced(material, current_rop, recommended_rop, *, price="10", status="READY_FOR_REVIEW", impact="AVAILABLE"):
    from decimal import Decimal

    row = rec(material, status=status)
    row.impact_status = impact
    row.unit_price = Decimal(price)
    row.current_rop = Decimal(current_rop)
    row.recommended_rop = Decimal(recommended_rop)
    return row


def by_value_change(db, **kwargs):
    args = dict(
        status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None,
        criticality=None, generated_from=None, generated_to=None, demand_type=None, search=None,
        criticality_level=None, status_group=None, risk=None,
    )
    args.update(kwargs)
    return api.list_recommendations(session=db, page=1, page_size=50, sort="value_change", sort_desc=True, **args)


def test_value_change_sort_puts_the_biggest_release_first_then_increases_then_unknown(db):
    db.add_all([
        priced("INCREASE", 5, 9),            # -40: ties capital up
        priced("SMALL_RELEASE", 10, 8),      # +20
        priced("BIG_RELEASE", 100, 40),      # +600
        priced("UNCHANGED", 7, 7),           # 0
        priced("BLOCKED", 5, 1, status="NOT_EVALUABLE"),  # no figure
        priced("NO_IMPACT", 5, 1, impact="UNAVAILABLE"),  # no figure
    ])
    db.commit()
    order = [item.material for item in by_value_change(db).items]
    assert order[:4] == ["BIG_RELEASE", "SMALL_RELEASE", "INCREASE", "UNCHANGED"]
    assert set(order[4:]) == {"BLOCKED", "NO_IMPACT"}  # never read as 0: they come last


def test_value_change_sort_spans_every_page(db):
    db.add_all([priced(f"UP{n:03d}", 1, 2) for n in range(60)])  # 60 increases fill the first page
    db.add(priced("RELEASE", 50, 1))
    db.commit()
    assert by_value_change(db).items[0].material == "RELEASE"


def test_value_change_sort_lists_every_decrease_first_then_the_increases_biggest_first(db):
    db.add_all([
        priced("UP_SMALL", 5, 6),     # -10
        priced("UP_BIG", 5, 105),     # -1000
        priced("UP_MID", 5, 25),      # -200
        priced("DOWN_SMALL", 6, 5),   # +10
        priced("DOWN_BIG", 105, 5),   # +1000
        priced("DOWN_MID", 25, 5),    # +200
    ])
    db.commit()
    order = [item.material for item in by_value_change(db).items]
    assert order == ["DOWN_BIG", "DOWN_MID", "DOWN_SMALL", "UP_BIG", "UP_MID", "UP_SMALL"]
