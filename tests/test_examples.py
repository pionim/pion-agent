import os
import re
import shlex
import shutil
from pathlib import Path
from unittest.mock import patch

from pion_agent.cli.main import main
from pion_agent.identity import Role
from pion_agent.prompt import build_system_prompt
from pion_agent.skills import SkillLibrary

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def install(home, relative, dest):
    shutil.copytree(EXAMPLES / relative, home.root / dest, dirs_exist_ok=True)


def test_persona_example_shapes_the_prompt(home):
    shutil.copyfile(EXAMPLES / "persona" / "SOUL.md", home.soul_file)
    install(home, "persona/skills", "skills")
    skills, broken = SkillLibrary(home.skills_dir, env={}, toolsets=()).scan()

    assert not broken
    assert [skill.name for skill in skills] == ["weekly-report"]
    description = skills[0].description
    prompt = build_system_prompt(
        home, channel="console", role=Role.OWNER, toolsets=("skills",), skills=skills,
    )

    assert "先说结论，再列依据和下一步。" in prompt.splitlines()
    assert "当前渠道：console。对方是主人。" in prompt
    assert f"- weekly-report: {description}" in prompt.splitlines()


def test_persona_skill_lists_clean(home, capsys):
    install(home, "persona/skills", "skills")
    with patch.dict(os.environ, PION_AGENT_HOME=str(home.root), PION_AGENT_PROFILE=home.profile):
        assert main(["skills", "list"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("weekly-report  ") for line in lines)
    assert not any("缺少" in line for line in lines)


def test_persona_readme_steps_are_copy_commands():
    readme = (EXAMPLES / "persona" / "README.md").read_text(encoding="utf-8")
    blocks = re.finditer(
        r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*sh\b[^\n]*\n"
        r"(?P<body>.*?)^ {0,3}(?P=fence)[`~]*[ \t]*$",
        readme,
        re.MULTILINE | re.DOTALL,
    )
    commands = [line for block in blocks for line in block["body"].splitlines() if line.strip()]
    assert commands
    copy_count = 0
    for line in commands:
        assert not re.search(r"[;&|<>`\\]|\$\(", line), line
        words = shlex.split(line, comments=True)
        if words:
            assert words[0] in {"cp", "mkdir", "pion-agent"}, line
            assert not {"curl", "pip", "sudo"}.intersection(words), line
            copy_count += words[0] == "cp"
    assert copy_count == 2
