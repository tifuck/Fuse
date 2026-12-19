"""assistant_avatar: the stored spec keeps only catalog ids and valid colours,
and a new user's default avatar and name are the same on every call."""
import pytest

from app import assistant_avatar as av


def test_unknown_keys_drop_and_bad_ids_default():
    spec = av.normalize({"v": 7, "style": "oil", "animal": "dragon", "palette": "plaid", "accessory": "cape",
                         "motion": "spin", "svg": "<svg/>", "name": "x"})
    assert spec == {"v": 1, "style": "dot", "animal": "cat", "palette": "mint", "accessory": "none", "motion": "lively"}


def test_catalog_ids_are_kept_in_stored_order():
    spec = av.normalize({"motion": "calm", "accessory": "crown", "palette": "sunset", "animal": "fox", "style": "punk"})
    assert list(spec) == ["v", "style", "animal", "palette", "accessory", "motion"]
    assert spec == {"v": 1, "style": "punk", "animal": "fox", "palette": "sunset", "accessory": "crown", "motion": "calm"}


def test_custom_palette_keeps_valid_colours_lowercased():
    spec = av.normalize({"palette": "custom", "body": "#7FDC8C", "accent": "#7ee6ff"})
    assert (spec["body"], spec["accent"]) == ("#7fdc8c", "#7ee6ff")
    bad = av.normalize({"palette": "custom", "body": "red", "accent": "#7ee6ff0"})
    assert "body" not in bad and "accent" not in bad


def test_preset_palette_drops_colours():
    spec = av.normalize({"palette": "mint", "body": "#7fdc8c", "accent": "#7ee6ff"})
    assert "body" not in spec and "accent" not in spec


@pytest.mark.parametrize("value", [None, "cat", ["dot"], 3])
def test_a_non_object_is_refused(value):
    with pytest.raises(av.AvatarError):
        av.normalize(value)


def test_default_avatar_and_name_are_deterministic_per_user(catalog):
    first = av.default_for(42)
    assert first == av.default_for(42)
    assert first["animal"] in catalog["favorites"]["animals"]
    assert first["style"] in catalog["favorites"]["styles"]
    assert first["palette"] in ("mint", "sunset")
    assert (first["accessory"], first["motion"]) == ("none", "lively")
    assert av.random_name(42) == av.random_name(42) in catalog["names"]
    assert len({av.random_name(uid) for uid in range(40)}) > 1


def test_storybook_starts_in_species_colours_without_changing_legacy_defaults(catalog, monkeypatch):
    monkeypatch.setitem(catalog, "styles", [*catalog["styles"], "story"])
    monkeypatch.setitem(catalog, "palettes", [*catalog["palettes"], "natural"])
    monkeypatch.setitem(catalog["favorites"], "styles", ["story"])
    new = av.default_for(42)
    assert (new["style"], new["palette"]) == ("story", "natural")
    assert av.normalize(new) == new
    assert av.normalize({})["style"] == "dot"


def test_stored_spec_is_compact_json():
    text = av.encode(av.normalize({"palette": "custom", "body": "#000000", "accent": "#ffffff"}))
    assert " " not in text and len(text) <= av.SPEC_MAX
