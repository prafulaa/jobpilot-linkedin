"""Tests for the unified config loader."""
import pytest

from core import config


def test_load_merges_defaults_without_losing_user_values(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text(
        "safety:\n  daily_cap: 25\nsearch:\n  keyword_groups:\n"
        "    Searches:\n      - IT Support\n", encoding="utf-8")
    cfg = config.load(f)
    assert cfg["safety"]["daily_cap"] == 25          # user value wins
    assert cfg["safety"]["delay_min_seconds"] == 15  # default filled in
    assert cfg["search"]["keyword_groups"]["Searches"] == ["IT Support"]
    assert cfg["apply"]["workers"] == 1              # default
    assert config.last_warnings() == []


def test_missing_file_gives_defaults_with_warning(tmp_path):
    cfg = config.load(tmp_path / "nope.yaml")
    assert cfg["safety"]["daily_cap"] == 15
    assert any("nope" in w for w in config.last_warnings())


def test_malformed_yaml_never_raises(tmp_path):
    f = tmp_path / "bad.yaml"
    f.write_text("safety: [unclosed\n  bad: {", encoding="utf-8")
    cfg = config.load(f)
    assert cfg["safety"]["daily_cap"] == 15
    assert config.last_warnings()


def test_validation_fixes_and_warns(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text(
        "safety:\n  daily_cap: 99999\n  delay_min_seconds: 60\n"
        "  delay_max_seconds: 10\n"
        "apply:\n  workers: 12\n"
        "automation:\n  run_hour: 99\n"
        "scoring:\n  threshold: banana\n", encoding="utf-8")
    cfg = config.load(f)
    assert cfg["safety"]["daily_cap"] == 200          # clamped
    assert cfg["safety"]["delay_min_seconds"] == 10   # swapped
    assert cfg["safety"]["delay_max_seconds"] == 60
    assert cfg["apply"]["workers"] == 5
    assert cfg["automation"]["run_hour"] == 23
    warns = config.last_warnings()
    assert any("delay_min" in w for w in warns)
    assert any("threshold" in w for w in warns)


def test_resume_variant_paths_validated(tmp_path, monkeypatch):
    import core.resume_variants as rv
    monkeypatch.setattr(rv, "ROOT", tmp_path)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "good.pdf").write_bytes(b"x")
    f = tmp_path / "config.yaml"
    f.write_text(
        "profile:\n  resume_path: missing.pdf\n"
        "  resume_variants:\n    SOC: good.pdf\n    Cloud: gone.pdf\n",
        encoding="utf-8")
    cfg = config.load(f)
    warns = config.last_warnings()
    assert any("resume_path" in w for w in warns)
    assert any("gone.pdf" in w for w in warns)
    assert not any("good.pdf" in w for w in warns)
    assert cfg["profile"]["resume_variants"]["SOC"] == "good.pdf"


def test_invalid_settings_use_safe_defaults(tmp_path):
    f = tmp_path / "bad-values.yaml"
    f.write_text("safety:\n  daily_cap: nope\n  delay_min_seconds: bad\napply: broken\nautomation:\n  run_hour: bad\nscoring:\n  threshold: bad\n", encoding="utf-8")
    cfg = config.load(f)
    assert cfg["safety"]["daily_cap"] == 15
    assert cfg["safety"]["delay_min_seconds"] == 15
    assert cfg["apply"]["workers"] == 1
    assert cfg["automation"]["run_hour"] == 9
    assert cfg["scoring"]["threshold"] == 45
    assert config.last_warnings()


def test_profile_section_always_present(tmp_path):
    """A config without a profile: block must still yield cfg["profile"]
    -- triage/doctor call sites index it directly."""
    f = tmp_path / "config.yaml"
    f.write_text(
        "search:\n  keyword_groups:\n    Searches:\n      - IT Support\n",
        encoding="utf-8")
    cfg = config.load(f)
    assert cfg["profile"] == {}
    assert config.last_warnings() == []


def test_profile_default_does_not_shadow_base_or_site(tmp_path):
    """The new "profile": {} default must merge, not replace: base and
    site profile keys still reach the loaded config."""
    (tmp_path / "profile_base.yaml").write_text(
        "profile:\n  city: Springfield\n", encoding="utf-8")
    f = tmp_path / "config.yaml"
    f.write_text("profile:\n  phone: 555-0100\n", encoding="utf-8")
    cfg = config.load(f)
    assert cfg["profile"]["city"] == "Springfield"   # base layer survives
    assert cfg["profile"]["phone"] == "555-0100"     # site layer survives


def test_bool_is_never_silently_coerced_to_int(tmp_path):
    """daily_cap: true used to become 1 with no warning; booleans must
    fall back to the default instead."""
    f = tmp_path / "config.yaml"
    f.write_text(
        "safety:\n  daily_cap: true\n  delay_min_seconds: false\n"
        "apply:\n  workers: false\n", encoding="utf-8")
    cfg = config.load(f)
    assert cfg["safety"]["daily_cap"] == 15
    assert cfg["safety"]["delay_min_seconds"] == 15
    assert cfg["apply"]["workers"] == 1
    warns = config.last_warnings()
    assert any("daily_cap" in w and "boolean" in w for w in warns)
    assert any("workers" in w and "boolean" in w for w in warns)


def test_facts_merge_from_the_base_layer_and_default_to_empty(tmp_path):
    """facts: feeds the form engine's grounded answers. It must exist
    (empty) with no base file, come from profile_base.yaml when present,
    and let a site config override individual facts."""
    f = tmp_path / "config.yaml"
    f.write_text("profile:\n  phone: 555-0100\n", encoding="utf-8")
    assert config.load(f)["facts"] == {}
    (tmp_path / "profile_base.yaml").write_text(
        "facts:\n  state: Virginia\n  consents: [background_check]\n",
        encoding="utf-8")
    assert config.load(f)["facts"] == {"state": "Virginia",
                                       "consents": ["background_check"]}
    f.write_text("facts:\n  state: Texas\n", encoding="utf-8")
    cfg = config.load(f)["facts"]
    assert cfg["state"] == "Texas"                 # the site wins
    assert cfg["consents"] == ["background_check"]  # the base survives
