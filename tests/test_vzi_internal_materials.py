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
