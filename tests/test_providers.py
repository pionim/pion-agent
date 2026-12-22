import pytest

from pion_agent.providers import PRESETS, get_preset, preset_options


def test_preset_ids_are_unique():
    assert len({preset.id for preset in PRESETS}) == len(PRESETS)


def test_presets_have_both_languages():
    assert all(set(preset.label) == {"en", "zh"} for preset in PRESETS)


@pytest.mark.parametrize(("language", "label"), [
    ("en", "Custom (OpenAI-compatible)"),
    ("zh", "自定义（OpenAI 兼容）"),
])
def test_preset_options_includes_single_custom_entry(language, label):
    options = preset_options(language)
    assert options == [("custom", label)]
    assert len(options) == len(PRESETS)


def test_get_custom_preset():
    preset = get_preset("custom")
    assert preset.id == "custom"
    assert preset.base_url == ""
    assert preset.api_key_env == ""
    assert preset.fetch_models is True
    assert preset.default_name == ""


def test_get_unknown_preset_raises():
    with pytest.raises(KeyError, match="nope"):
        get_preset("nope")
