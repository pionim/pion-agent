import argparse
import re
import shlex
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pion_agent.cli.main import build_parser

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
EXAMPLES = ROOT / "examples"
DOC_FILES = [ROOT / "README.md", *sorted(DOCS.glob("*.md")),
             *sorted(EXAMPLES.rglob("*.md"))]

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_DEST = r"(?:<([^>]+)>|((?:[^\s()]|\([^()]*\))+))"
_LINK = re.compile(r"\[[^\[\]]*\]\(\s*" + _DEST + r"""(?:\s+["'][^"']*["'])?\s*\)""")
_REFERENCE = re.compile(r"^ {0,3}\[([^\]]+)\]:\s*" + _DEST)
_REFERENCE_USE = re.compile(r"(?<!\\)\[([^\[\]]+)\](?:\[([^\]]*)\])?(?![\[(])")


def _markdown_lines(source):
    fence = ""
    info = ""
    for number, line in enumerate(source.splitlines(), 1):
        match = _FENCE.match(line)
        if match:
            marker, tail = match.groups()
            if not fence:
                fence, info = marker, tail.strip()
                yield number, None, ""
                continue
            if marker[0] == fence[0] and len(marker) >= len(fence) and not tail.strip():
                fence, info = "", ""
                yield number, None, ""
                continue
        yield number, info if fence else None, line


def _links(source):
    lines = []
    references = {}
    for number, info, line in _markdown_lines(source):
        if info is not None:
            continue
        line = _CODE.sub("", line)
        if match := _REFERENCE.match(line):
            label, angle, plain = match.groups()
            references.setdefault(label.casefold(), angle or plain)
        else:
            lines.append((number, line))
    for number, line in lines:
        for match in _LINK.finditer(line):
            angle, plain = match.groups()
            yield number, angle or plain
        for match in _REFERENCE_USE.finditer(_LINK.sub("", line)):
            label, reference = match.groups()
            if target := references.get((reference or label).casefold()):
                yield number, target


def _relative_target(document, destination):
    url = urlsplit(destination)
    if url.scheme or url.netloc or url.path.startswith("/"):
        return None
    path = (document.parent / unquote(url.path)).resolve() if url.path else document
    return path, unquote(url.fragment)


def _heading_anchors(source):
    anchors = set()
    previous = ""
    previous_number = 0
    for number, info, line in _markdown_lines(source):
        if info is not None:
            previous = ""
            continue
        if match := re.match(r"^ {0,3}#{1,6}\s+(.+?)\s*$", line):
            heading = re.sub(r"\s+#+$", "", match[1])
        elif previous and number == previous_number + 1 and re.fullmatch(r" {0,3}(=+|-+) *", line):
            heading = previous.strip()
        else:
            previous, previous_number = line, number
            continue
        previous = ""
        heading = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading)
        heading = re.sub(r"<[^>]+>", "", heading)
        slug = "".join(
            char for char in heading.lower()
            if char in " _-" or unicodedata.category(char)[0] in "LMN"
        ).replace(" ", "-")
        anchor = slug
        suffix = 1
        while anchor in anchors:
            anchor = f"{slug}-{suffix}"
            suffix += 1
        anchors.add(anchor)
    return anchors


def test_relative_links_resolve():
    errors = []
    for document in DOC_FILES:
        for line, destination in _links(document.read_text()):
            target = _relative_target(document, destination)
            if target is None:
                continue
            path, anchor = target
            if not path.exists() or (
                anchor and path.suffix == ".md"
                and (not path.is_file() or anchor not in _heading_anchors(path.read_text()))
            ):
                errors.append(f"{document.relative_to(ROOT)}:{line} → {destination}")
    assert not errors, "\n".join(errors)


def _shell_lines(source):
    parts = []
    for number, info, line in _markdown_lines(source):
        if info is None or info.split()[:1] != ["sh"]:
            parts.clear()
            continue
        if not parts:
            start = number
        if line.endswith("\\"):
            parts.append(line[:-1])
        else:
            yield start, "".join([*parts, line]).lstrip()
            parts.clear()


def _command_errors(document, source):
    root = build_parser()
    for number, command in _shell_lines(source):
        if not command.startswith("pion-agent "):
            continue
        try:
            words = shlex.split(command, comments=True)
        except ValueError as error:
            yield f"{document}:{number} → {command} ({error})"
            continue

        parser = root
        options = []
        pending_value = False
        for word in words[1:]:
            if word.startswith("-"):
                option, equals, _ = word.partition("=")
                if option.startswith("--"):
                    options.append(option)
                action = parser._option_string_actions.get(option)
                if action is None:
                    action = root._option_string_actions.get(option)
                pending_value = not equals and action is not None and action.nargs != 0
                continue
            if pending_value:
                pending_value = False
                continue
            subcommands = next(
                (action.choices for action in parser._actions
                 if isinstance(action, argparse._SubParsersAction)),
                None,
            )
            if subcommands is not None:
                if word not in subcommands:
                    yield f"{document}:{number} → {word}"
                    break
                parser = subcommands[word]

        for option in options:
            if option not in parser._option_string_actions and option not in root._option_string_actions:
                yield f"{document}:{number} → {option}"


def test_documented_commands_exist():
    errors = [
        error
        for document in DOC_FILES
        for error in _command_errors(document.relative_to(ROOT), document.read_text())
    ]
    assert not errors, "\n".join(errors)


def test_guard_catches_a_bad_command(tmp_path):
    document = tmp_path / "bad.md"
    document.write_text(
        "pion-agent ignored\n"
        "```sh run\n"
        "pion-agent nosuch\n"
        "pion-agent mcp add x \\\n"
        "  --nosuch 1\n"
        "pion-agent --profile work mcp list\n"
        "```\n"
    )
    assert list(_command_errors(document.name, document.read_text())) == [
        "bad.md:3 → nosuch",
        "bad.md:4 → --nosuch",
    ]


def test_no_forbidden_words():
    files = set(DOC_FILES) | {path for path in EXAMPLES.rglob("*") if path.is_file()}
    errors = []
    for path in sorted(files):
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            if path in DOC_FILES:
                raise
            continue
        for number, line in enumerate(source.splitlines(), 1):
            if "上游" in line:
                errors.append(f"{path.relative_to(ROOT)}:{number} → 上游")
    assert not errors, "\n".join(errors)


def _indexed_paths(index):
    if not index.is_file():
        return set()
    return {
        target[0]
        for _, destination in _links(index.read_text())
        if (target := _relative_target(index, destination)) is not None
    }


def test_every_doc_is_indexed():
    docs_index = DOCS / "README.md"
    examples_index = EXAMPLES / "README.md"
    docs = _indexed_paths(docs_index)
    examples = _indexed_paths(examples_index)
    missing = sorted(
        {path for path in DOCS.glob("*.md") if path != docs_index and path not in docs}
        | {path for path in EXAMPLES.rglob("README.md")
           if path != examples_index and path not in examples and path.parent not in examples}
        | {path for path in (docs_index, examples_index) if not path.is_file()}
    )
    assert not missing, "\n".join(str(path.relative_to(ROOT)) for path in missing)


def test_readme_names_four_paths():
    document = ROOT / "README.md"
    source = document.read_text()
    section = re.search(r"^## 在它上面做自己的 Agent[ \t]*\n(.*?)(?=^#{1,2} |\Z)",
                        source, re.MULTILINE | re.DOTALL)
    assert section, "README.md 缺少「在它上面做自己的 Agent」"
    paragraphs = re.split(r"\n\s*\n", section[1].strip())
    cursor = 0
    for name in ("人设与技能", "MCP", "插件", "改内核"):
        for index in range(cursor, len(paragraphs)):
            paragraph = paragraphs[index]
            if name in paragraph and any(
                _relative_target(document, destination) is not None
                for _, destination in _links(paragraph)
            ):
                cursor = index + 1
                break
        else:
            raise AssertionError(f"README.md 缺少按顺序排列且含相对链接的「{name}」段落")


def _complete_config_example():
    source = (DOCS / "config.md").read_text()
    blocks = re.findall(r"^`{3}yaml[ \t]*\n# 完整示例\n(.*?)^`{3}[ \t]*$",
                        source, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 1, "config.md 必须有且只有一个「完整示例」YAML 围栏"
    return blocks[0]


def _table_keys(source):
    return {
        match[1] for _, info, line in _markdown_lines(source)
        if info is None and (match := re.match(r"^\|\s*`([^`]+)`\s*\|", line))
    }


def test_config_example_loads_and_covers_every_field(home):
    from dataclasses import fields

    from pion_agent.config import load_config

    EXEMPT = {"unknown_keys": "由加载时的诊断生成，没有对应配置键"}
    baseline = load_config(home)
    home.config_file.write_text(_complete_config_example())
    example = load_config(home)
    assert example.unknown_keys == ()
    unchanged = {
        field.name for field in fields(example)
        if field.name != "raw" and getattr(example, field.name) == getattr(baseline, field.name)
    }
    assert len(EXEMPT) <= 5 and all(reason.strip() for reason in EXEMPT.values())
    assert unchanged == EXEMPT.keys(), (
        f"仍使用默认值: {sorted(unchanged - EXEMPT.keys())}; "
        f"可移除的豁免: {sorted(EXEMPT.keys() - unchanged)}"
    )


def test_documented_yaml_config_blocks_have_no_unknown_keys(home):
    from itertools import groupby

    from pion_agent.config import load_config
    from pion_agent.errors import UserFacingError

    for document in [ROOT / "README.md", *sorted(DOCS.glob("*.md"))]:
        lines = _markdown_lines(document.read_text())
        for info, block in groupby(lines, key=lambda item: item[1]):
            language, *attributes = (info or "").split() or [""]
            if language.lower() not in ("yaml", "yml"):
                continue
            # 插件清单由插件加载器读取。
            if any(attr.startswith("file=") and attr.endswith("/plugin.yaml") for attr in attributes):
                continue
            yaml_lines = list(block)
            number = yaml_lines[0][0]
            home.config_file.write_text("\n".join(line for _, _, line in yaml_lines))
            try:
                config = load_config(home)
            except UserFacingError:
                continue
            assert config.unknown_keys == (), (document.name, number, config.unknown_keys)


def _config_leaf_paths(value, path=""):
    named_maps = {
        "providers", "providers.<名字>.models", "mcp_servers", "groups", "dms",
        "plugins.config", "plugins.config.<名字>",
        "mcp_servers.<名字>.headers", "mcp_servers.<名字>.env",
    }
    if isinstance(value, dict) and value:
        for key, child in value.items():
            segment = "<名字>" if path in named_maps else str(key)
            yield from _config_leaf_paths(child, f"{path}.{segment}" if path else segment)
    elif isinstance(value, list) and any(isinstance(child, dict) for child in value):
        for child in value:
            yield from _config_leaf_paths(child, path)
    else:
        yield path


def test_config_tables_match_example():
    import yaml

    example = yaml.safe_load(_complete_config_example())
    assert isinstance(example, dict) and example
    actual = set(_config_leaf_paths(example))
    source = (DOCS / "config.md").read_text()
    documented = _table_keys(source.partition("\n## 密钥\n")[0])
    assert actual == documented, (
        f"示例缺键: {sorted(documented - actual)}; 表格缺键: {sorted(actual - documented)}"
    )


def test_prepared_compression_description_is_outside_the_table():
    source = (DOCS / "config.md").read_text()
    table, separator, _ = source.partition("\n启用 `compression.prepare: true`")
    assert separator and table.endswith("\n")


def test_env_names_are_real():
    source = (DOCS / "config.md").read_text()
    section = re.search(r"^## 密钥[ \t]*\n(.*?)(?=^#{1,2} |\Z)", source, re.MULTILINE | re.DOTALL)
    assert section, "config.md 缺少「密钥」节"
    names = _table_keys(section[1])
    assert names, "密钥节缺少环境变量"
    code = "\n".join(path.read_text() for path in (ROOT / "pion_agent").rglob("*.py"))
    missing = {name for name in names if not re.search(rf'["\']{re.escape(name)}["\']', code)}
    assert not missing, sorted(missing)


def test_architecture_names_real_modules():
    for name in ("architecture.md", "contributing.md"):
        source = (DOCS / name).read_text()
        paths = set(re.findall(r"`((?:pion_agent|tests)/[\w./-]*)`", source))
        assert paths, f"{name} 缺少源码或测试路径"
        missing = sorted(path for path in paths if not (ROOT / path).exists())
        assert not missing, f"{name}: {missing}"


def test_tools_doc_lists_every_builtin_toolset(home):
    from pion_agent.tools import build_registry

    registry = build_registry()
    builtins = {name for name in registry.toolsets() if not name.startswith(("plugin:", "mcp:"))}
    source = (DOCS / "tools.md").read_text()
    section = source.partition("\n## 内置工具集\n")[2].partition("\n## ")[0]
    names = _table_keys(section)
    assert names == builtins, (
        f"未列出的工具集: {sorted(builtins - names)}; 多列的工具集: {sorted(names - builtins)}"
    )


def test_channels_doc_covers_the_interface():
    from dataclasses import fields
    from inspect import getmembers, isfunction

    from pion_agent.channels.base import Channel, InboundMessage

    source = (DOCS / "channels.md").read_text()
    names = {name for name, _ in getmembers(Channel, isfunction) if not name.startswith("_")}
    names.update(field.name for field in fields(InboundMessage))
    missing = {name for name in names if not re.search(rf"\b{re.escape(name)}\b", source)}
    assert not missing, sorted(missing)
