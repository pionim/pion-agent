import pytest

from pion_agent.config import ModelRef, load_config
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path, "default")


def test_defaults(home):
    config = load_config(home)
    assert config.image_model is config.transcription_model is config.speech_model is None
    assert config.image_size == "1024x1024"
    assert config.image_timeout == 180
    assert config.voice_name == "alloy"
    assert config.voice_auto_reply == "off"
    assert config.voice_format == "mp3"
    assert config.voice_max_chars == 4000
    assert config.voice_language is None
    assert config.voice_timeout == 120
    assert config.browser_headless is True
    assert config.browser_idle_timeout == 600
    assert config.browser_max_contexts == 3
    assert config.browser_persist_login is False
    assert config.browser_navigation_timeout == 30
    assert config.browser_executable_path is None


@pytest.mark.parametrize("value", ["off", "on", "voice", "maybe"])
def test_auto_reply_yaml_booleans(home, value):
    home.config_file.write_text(f"voice: {{auto_reply: {value}}}\n")
    if value == "maybe":
        with pytest.raises(UserFacingError, match=r"voice\.auto_reply"):
            load_config(home)
    else:
        assert load_config(home).voice_auto_reply == value


@pytest.mark.parametrize(("yaml_text", "key"), [
    ("voice: {speech_format: flac}", r"voice\.speech_format"),
    ("browser: {idle_timeout: 0}", r"browser\.idle_timeout"),
    ("image: {size: 123}", r"image\.size"),
    ("models: {image: {provider: x}}", r"models\.image\.model"),
])
def test_invalid_values(home, yaml_text, key):
    home.config_file.write_text(yaml_text)
    with pytest.raises(UserFacingError, match=key):
        load_config(home)


def test_explicit_values(home):
    home.config_file.write_text("""
models:
  image: {provider: custom, model: draw}
  transcription: {provider: custom, model: listen}
  speech: {provider: custom, model: speak}
image: {size: "512x512", timeout: 10}
voice: {speech_voice: test, speech_format: opus, max_speech_chars: 100, language: zh, timeout: 12}
browser:
  headless: false
  idle_timeout: 20
  max_contexts: 5
  persist_login: true
  navigation_timeout: 40
  executable_path: /test/chromium
""")
    config = load_config(home)
    assert config.image_model == ModelRef("custom", "draw")
    assert config.transcription_model == ModelRef("custom", "listen")
    assert config.speech_model == ModelRef("custom", "speak")
    assert (config.image_size, config.image_timeout) == ("512x512", 10)
    assert (config.voice_name, config.voice_format, config.voice_max_chars) == ("test", "opus", 100)
    assert (config.voice_language, config.voice_timeout) == ("zh", 12)
    assert config.browser_headless is False
    assert config.browser_persist_login is True
    assert (config.browser_idle_timeout, config.browser_max_contexts) == (20, 5)
    assert (config.browser_navigation_timeout, config.browser_executable_path) == (
        40, "/test/chromium",
    )
