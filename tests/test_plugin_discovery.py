import sys

import pytest
import yaml


@pytest.fixture(autouse=True)
def plugin_search_path(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])


def directory_plugin(home, name, **overrides):
    path = home.root / "plugins" / name
    path.mkdir(parents=True)
    (path / "plugin.yaml").write_text(yaml.safe_dump({
        "name": name, "version": "1", "description": "目录示例", "api_version": 1,
        **overrides,
    }, allow_unicode=True))
    (path / "plugin.py").touch()
    return path


def package_plugin(tmp_path, name, *, manifest=True, **overrides):
    module = "pion_test_fixture_plugin"
    marker = tmp_path / "imported"
    package = tmp_path / module
    package.mkdir()
    (package / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    dist = tmp_path / f"{module}-1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: {module}\nVersion: 1\n")
    (dist / "entry_points.txt").write_text(f"[pion_agent.plugins]\n{name} = {module}.entry:register\n")
    if manifest:
        (package / "plugin.yaml").write_text(yaml.safe_dump({
            "name": name, "version": "2", "description": "包示例", "api_version": 1, **overrides,
        }, allow_unicode=True))
    (dist / "RECORD").write_text(
        f"{module}/__init__.py,,\n" + (f"{module}/plugin.yaml,,\n" if manifest else "")
    )
    return module, marker


def test_directory_plugins_found_sorted(home):
    from pion_agent.plugins.discovery import discover

    directory_plugin(home, "zebra")
    directory_plugin(home, "alpha")
    directory_plugin(home, "broken", api_version=2)
    (home.root / "plugins" / "ordinary").mkdir()
    (home.root / "plugins" / "file").touch()
    found = [item for item in discover(home) if item.source == "directory"]
    assert [item.name for item in found] == ["alpha", "broken", "zebra"]
    assert found[0].manifest.name == "alpha" and found[0].problem is None
    assert found[1].manifest is None and "api_version" in found[1].problem
    assert found[2].manifest.name == "zebra" and found[2].problem is None


def test_plugins_dir_is_private(home):
    assert home.plugins_dir == home.root / "plugins"
    assert home.plugins_dir.stat().st_mode & 0o777 == 0o700


def test_name_must_match_directory(home):
    from pion_agent.plugins.discovery import discover

    directory_plugin(home, "different")
    path = home.root / "plugins" / "different" / "plugin.yaml"
    path.write_text(path.read_text().replace("name: different", "name: hello"))
    item = next(item for item in discover(home) if item.name == "different")
    assert "name" in item.problem


def test_package_plugin_found_without_import(home, tmp_path):
    from pion_agent.plugins.discovery import discover

    module, marker = package_plugin(tmp_path, "package")
    item = next(item for item in discover(home) if item.name == "package")
    assert (item.source, item.location, item.problem) == ("package", f"{module}.entry:register", None)
    assert (item.manifest.name, item.manifest.version, item.manifest.description) == (
        "package", "2", "包示例",
    )
    assert not marker.exists()
    assert module not in sys.modules


def test_package_plugin_without_manifest_is_listed_with_problem(home, tmp_path):
    from pion_agent.plugins.discovery import discover

    package_plugin(tmp_path, "missing", manifest=False)
    item = next(item for item in discover(home) if item.name == "missing")
    assert item.problem == "缺少清单"
    assert item.manifest is None


def test_malformed_distribution_metadata_does_not_hide_other_plugins(home, tmp_path):
    from pion_agent.cli.main import build_parser
    from pion_agent.plugins.discovery import discover

    build_parser()
    broken = tmp_path / "broken-1.dist-info"
    broken.mkdir()
    (broken / "METADATA").write_text("Name: broken\nVersion: 1\n")
    (broken / "entry_points.txt").write_text("[pion_agent.plugins]\nmissing-equals\n")
    package_plugin(tmp_path, "healthy")
    item = next(item for item in discover(home) if item.name == "healthy")
    assert item.source == "package" and item.manifest is not None and item.problem is None


def test_package_plugin_with_entry_is_invalid(home, tmp_path):
    from pion_agent.plugins.discovery import discover

    package_plugin(tmp_path, "package", entry="plugin.py")
    item = next(item for item in discover(home) if item.name == "package")
    assert "entry" in item.problem


def test_directory_shadows_package(home, tmp_path):
    from pion_agent.plugins.discovery import discover

    directory_plugin(home, "shadow")
    package_plugin(tmp_path, "shadow")
    directory, package = [item for item in discover(home) if item.name == "shadow"]
    assert directory.source == "directory" and directory.problem is None
    assert package.source == "package" and package.problem == "被同名的目录插件遮住"


def test_unsafe_directory_is_flagged(home, tmp_path):
    from pion_agent.plugins.discovery import discover

    external = tmp_path / "external"
    external.mkdir()
    (home.root / "plugins" / "outside").symlink_to(external, target_is_directory=True)
    (directory_plugin(home, "writable") / "plugin.py").chmod(0o606)
    directory_plugin(home, "group_writable").chmod(0o720)
    escape = directory_plugin(home, "escape") / "plugin.py"
    escape.unlink()
    (external / "plugin.py").touch()
    escape.symlink_to(external / "plugin.py")
    problems = {item.name: item.problem for item in discover(home)}
    assert "目录外" in problems["outside"]
    assert "写" in problems["writable"]
    assert "写" in problems["group_writable"]
    assert "目录外" in problems["escape"]


def test_discover_never_imports_plugin_code(home, tmp_path, monkeypatch, capsys):
    from pion_agent.cli.main import main
    from pion_agent.plugins.discovery import discover

    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    names = ["alpha", "beta", "gamma"]
    markers = [tmp_path / name for name in names]
    for name, marker in zip(names, markers):
        (directory_plugin(home, name) / "plugin.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        )
    found_names = {item.name for item in discover(home) if item.manifest and item.problem is None}
    assert found_names >= set(names)
    assert main(["plugins", "list"]) == 0
    listing = capsys.readouterr().out
    assert all(f"{name}\t" in listing for name in names)
    for name in names:
        for action in ("info", "enable", "disable"):
            assert main(["plugins", action, name]) == 0
    assert not any(marker.exists() for marker in markers)
