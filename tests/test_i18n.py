import pytest

from pion_agent.i18n import MESSAGES, detect_language, localize_error, t


@pytest.mark.parametrize(("env", "expected"), [
    ({"LANG": "zh_CN.UTF-8"}, "zh"),
    ({"LANG": "en_US.UTF-8"}, "en"),
    ({}, "en"),
    ({"LC_ALL": "en_US", "LANG": "zh_CN"}, "en"),
    ({"LC_ALL": "", "LANG": "zh_TW.UTF-8"}, "zh"),
    ({"LC_MESSAGES": "ZH_TW", "LANG": "en_US"}, "zh"),
    ({"LANG": "C"}, "en"),
])
def test_detect_language(env, expected):
    assert detect_language(env) == expected


def test_t_formats_and_missing_key():
    assert t("en", "welcome", name="Ada") == "Welcome, Ada!"
    assert t("zh", "welcome", name="Ada") == "欢迎，Ada！"
    with pytest.raises(KeyError):
        t("en", "missing")
    assert all(set(translations) == {"en", "zh"} for translations in MESSAGES.values())


def test_message_placeholders_match_across_languages():
    from string import Formatter

    def placeholders(message):
        return {field for _, field, _, _ in Formatter().parse(message) if field is not None}

    for key, translations in MESSAGES.items():
        assert placeholders(translations["en"]) == placeholders(translations["zh"]), key


def test_localize_error_preserves_unrecognized_provider_text():
    assert localize_error("en", ValueError("服务商自定义提示")) == "服务商自定义提示"
