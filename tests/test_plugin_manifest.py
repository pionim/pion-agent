from time import monotonic

import pytest
import yaml

MINIMAL = {"name": "hello", "version": "0.1.0", "description": "示例插件", "api_version": 1}
FULL = {
    **MINIMAL,
    "entry": "custom.py",
    "provides": {"tools": ["hello"], "commands": ["hello"], "channels": [], "hooks": ["turn_end"]},
    "requires": {"env": ["HELLO_TOKEN"]},
}


def test_minimal_and_full_manifest(tmp_path):
    from pion_agent.plugins.manifest import API_VERSION, Manifest, load_manifest

    path = tmp_path / "plugin.yaml"
    for entry in ("plugin.py", "custom.py"):
        (tmp_path / entry).touch()
    assert API_VERSION == 1
    path.write_text(yaml.safe_dump(MINIMAL))
    assert load_manifest(path) == Manifest("hello", "0.1.0", "示例插件", 1, "plugin.py",
                                           (), (), (), (), ())
    path.write_text(yaml.safe_dump(FULL))
    assert load_manifest(path) == Manifest("hello", "0.1.0", "示例插件", 1, "custom.py",
                                           ("hello",), ("hello",), (), ("turn_end",), ("HELLO_TOKEN",))


@pytest.mark.parametrize(("field", "overrides"), [
    *((key, {key: None}) for key in MINIMAL),
    *(("name", {"name": name}) for name in ("Hello", "1hello", "a" * 33, 123, ["hello"])),
    ("version", {"version": 1}),
    ("description", {"description": "a\nb"}),
    ("description", {"description": "a" * 201}),
    *(("api_version", {"api_version": version}) for version in (2, "1", True)),
    *(("entry", {"entry": entry}) for entry in ("../x.py", "/x.py", "bad.txt", "missing.py")),
    ("entry", {"entry": "plugin.py/"}),
    ("entry", {"entry": "bad\ud800.py"}),
    ("provides.hooks", {"provides": {"hooks": ["unknown"]}}),
    *(("provides.tools", {"provides": {"tools": [tool]}})
      for tool in ("terminal", "mcp__a__b", "Bad-Name", 123)),
    ("provides.commands", {"provides": {"commands": ["reset"]}}),
    *(("provides.channels", {"provides": {"channels": [channel]}})
      for channel in ("pion", "local", "api")),
    ("provides.tools", {"provides": {"tools": "hello"}}),
    ("provides.tools", {"provides": {"tools": ["hello", "hello"]}}),
    ("provides.typo", {"provides": {"typo": []}}),
    ("requires.typo", {"requires": {"typo": []}}),
    ("provide", {"provide": {}}),
    *(("requires.env", {"requires": {"env": [name]}}) for name in ("hello", "HELLO TOKEN")),
    ("plugin.yaml", b"[hello]"),
    ("plugin.yaml", b""),
    ("plugin.yaml", b"#" * (64 * 1024 + 1)),
    ("plugin.yaml", b"tools: &a [hello]\ncommands: *a\n"),
    ("plugin.yaml", b"tools: &a [hello]\n"),
    ("plugin.yaml", b"tools: *a\n"),
    ("plugin.yaml", b"\xff"),
])
def test_rejections(tmp_path, field, overrides):
    from pion_agent.plugins.manifest import ManifestError, load_manifest

    path = tmp_path / "plugin.yaml"
    (tmp_path / "plugin.py").touch()
    (tmp_path / "bad.txt").touch()
    data = overrides
    if isinstance(overrides, dict):
        data = yaml.safe_dump({key: value for key, value in (MINIMAL | overrides).items()
                               if value is not None}).encode()
    path.write_bytes(data)
    with pytest.raises(ManifestError) as error:
        load_manifest(path)
    assert field in str(error.value)


def test_alias_bomb_is_rejected_quickly(tmp_path):
    from pion_agent.plugins.manifest import ManifestError, load_manifest

    path = tmp_path / "plugin.yaml"
    layers = ["a0: &a0 [hello]"]
    for index in range(1, 25):
        aliases = ", ".join([f"*a{index - 1}"] * 10)
        layers.append(f"a{index}: &a{index} [{aliases}]")
    path.write_text("\n".join(layers))
    start = monotonic()
    with pytest.raises(ManifestError, match="锚点|别名"):
        load_manifest(path)
    assert monotonic() - start < 1
