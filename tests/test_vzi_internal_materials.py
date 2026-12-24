"""VZI_INTERNAL_EXCLUDED_MATERIALS, the shared list every initiative reads."""

from app.core.config import Settings, get_settings
from app.shared.material_scope.vzi_internal import is_vzi_internal, padded_forms, vzi_internal_materials


def test_default_is_vzis_nine_materials() -> None:
    pairs = {p for p in Settings.model_fields["vzi_internal_excluded_materials"].default.split(",")}
    assert len(pairs) == 9
    assert "1500:3000000052" in pairs


def test_reads_the_setting_and_skips_bad_items(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "vzi_internal_excluded_materials", " 1300:2000000000 , 1500:009000000450,bad,:1,2:")
    assert vzi_internal_materials() == {("2000000000", "1300"), ("9000000450", "1500")}


def test_empty_setting_excludes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "vzi_internal_excluded_materials", "")
    assert vzi_internal_materials() == frozenset()
    assert not is_vzi_internal("2000000000", "1300")


def test_match_ignores_padding_and_needs_the_plant(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "vzi_internal_excluded_materials", "1300:2000000000")
    assert is_vzi_internal("000000002000000000", "1300")
    assert is_vzi_internal("2000000000", "1300")
    assert not is_vzi_internal("2000000000", "1500")
    excluded = vzi_internal_materials()
    assert is_vzi_internal("2000000000", "1300", excluded)


def test_padded_forms_gives_both_spellings() -> None:
    assert padded_forms("2000000000") == ["000000002000000000", "2000000000"]
    assert padded_forms("000000002000000000") == ["000000002000000000", "2000000000"]
    assert padded_forms("ABC-1") == ["ABC-1"]


# --- SQL helpers (used by I7's reads and its feature build) -------------------------


def _table():
    from sqlalchemy import Column, MetaData, String, Table, create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    meta = MetaData()
    table = Table("t", meta, Column("material", String, primary_key=True), Column("plant", String, primary_key=True))
    meta.create_all(engine)
    session = Session(engine)
    session.execute(
        table.insert(),
        [
            {"material": "2000000000", "plant": "1300"},
            {"material": "000000002000000000", "plant": "1300"},
            {"material": "2000000000", "plant": "1500"},
            {"material": "OTHER", "plant": "1300"},
        ],
    )
    return session, table


def _rows(session, table, condition):
    from sqlalchemy import select

    return sorted(tuple(r) for r in session.execute(select(table.c.material, table.c.plant).where(condition)))


def test_sql_condition_matches_either_padding_and_needs_the_plant(monkeypatch) -> None:
    from app.shared.material_scope.vzi_internal import not_vzi_internal, vzi_internal_condition

    monkeypatch.setattr(get_settings(), "vzi_internal_excluded_materials", "1300:2000000000")
    session, table = _table()
    assert _rows(session, table, vzi_internal_condition(table.c.material, table.c.plant)) == [
        ("000000002000000000", "1300"),
        ("2000000000", "1300"),
    ]
    assert _rows(session, table, not_vzi_internal(table.c.material, table.c.plant)) == [
        ("2000000000", "1500"),
        ("OTHER", "1300"),
    ]


def test_sql_condition_with_an_empty_list_excludes_nothing(monkeypatch) -> None:
    from app.shared.material_scope.vzi_internal import not_vzi_internal, vzi_internal_condition

    monkeypatch.setattr(get_settings(), "vzi_internal_excluded_materials", "")
    session, table = _table()
    assert _rows(session, table, vzi_internal_condition(table.c.material, table.c.plant)) == []
    assert len(_rows(session, table, not_vzi_internal(table.c.material, table.c.plant))) == 4
