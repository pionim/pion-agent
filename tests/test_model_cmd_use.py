import pytest

from pion_agent.cli.main import main
from pion_agent.config import ModelRef, load_config
from pion_agent.paths import Home

PURPOSES = [
    ("auxiliary", "auxiliary", "辅助"),
    ("image", "image_model", "图像"),
    ("transcription", "transcription_model", "语音转写"),
    ("speech", "speech_model", "语音合成"),
]


@pytest.fixture
def cli_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)
    home = Home(tmp_path, "default")
    home.config_file.write_text("""
providers:
  custom: {base_url: "http://127.0.0.1:1/v1", api_key_env: MEDIA_KEY}
models:
  chat: {provider: custom, model: chat-model}
""")
    return home


@pytest.mark.parametrize(("purpose", "field", "label"), PURPOSES)
def test_model_use_sets_and_clears(cli_home, capsys, purpose, field, label):
    model = f"{purpose}-model"
    assert main(["model", "use", purpose, "custom", model]) == 0
    assert getattr(load_config(cli_home), field) == ModelRef("custom", model)
    capsys.readouterr()
    assert main(["model"]) == 0
    assert f"{label}模型：custom/{model}" in capsys.readouterr().out

    assert main(["model", "use", purpose, "--clear"]) == 0
    config = load_config(cli_home)
    assert getattr(config, field) is None
    assert config.chat == ModelRef("custom", "chat-model")
    capsys.readouterr()
    assert main(["model"]) == 0
    assert f"{label}模型：未配置" in capsys.readouterr().out


def test_model_use_unknown_provider_does_not_write(cli_home, capsys):
    before = cli_home.config_file.read_bytes()
    inode = cli_home.config_file.stat().st_ino
    assert main(["model", "use", "image", "unknown", "draw"]) == 1
    assert "不存在的服务商" in capsys.readouterr().err
    assert cli_home.config_file.read_bytes() == before
    assert cli_home.config_file.stat().st_ino == inode


@pytest.mark.parametrize("arguments", [[], ["custom"], ["custom", "draw", "--clear"]])
def test_model_use_requires_a_complete_selection_or_clear(cli_home, arguments):
    before = cli_home.config_file.read_bytes()
    assert main(["model", "use", "image", *arguments]) == 1
    assert cli_home.config_file.read_bytes() == before


def test_model_use_local_transcription_needs_no_provider(cli_home, capsys, monkeypatch):
    """本地转写不需要在 providers 里登记服务商。"""
    from pion_agent.cli import model_cmd
    from pion_agent.media_models import LOCAL_TRANSCRIPTION_PROVIDER

    monkeypatch.setattr(model_cmd, "local_whisper_installed", lambda: False)
    assert main(["model", "use", "transcription", LOCAL_TRANSCRIPTION_PROVIDER, "small"]) == 0
    config = load_config(cli_home)
    assert config.transcription_model == ModelRef(LOCAL_TRANSCRIPTION_PROVIDER, "small")
    assert LOCAL_TRANSCRIPTION_PROVIDER not in config.providers
    assert "pip install" in capsys.readouterr().out


def test_local_provider_only_for_transcription(cli_home, capsys):
    from pion_agent.media_models import LOCAL_TRANSCRIPTION_PROVIDER

    assert main(["model", "use", "speech", LOCAL_TRANSCRIPTION_PROVIDER, "small"]) == 1
    assert "不存在的服务商" in capsys.readouterr().err
