from dataclasses import dataclass

from pion_agent.cli.prompts import Option
from pion_agent.i18n import Lang


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: dict[Lang, str]
    base_url: str = ""
    api_key_env: str = ""
    fetch_models: bool = True
    default_name: str = ""


PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="custom",
        label={"en": "Custom (OpenAI-compatible)", "zh": "自定义（OpenAI 兼容）"},
    ),
)


def preset_options(lang: Lang) -> list[Option]:
    return [(preset.id, preset.label[lang]) for preset in PRESETS]


def get_preset(preset_id: str) -> ProviderPreset:
    for preset in PRESETS:
        if preset.id == preset_id:
            return preset
    raise KeyError(preset_id)
