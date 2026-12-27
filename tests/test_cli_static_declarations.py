"""Static CLI declaration loading refuses code execution and pyproject configures linters."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
import test_rules
from test_split_commands import _copy_forge

STORY = "replace-cli-eval-loader-and-add-arch-gua"
ROOT = Path(__file__).resolve().parents[1]


def test_1_cli_declaration_loader_refuses_code_execution(repo, tmp_path):
    """load_declarations parses valid COMMANDS/GROUP_HELP statically and refuses arbitrary calls."""
    package = _copy_forge(repo, tmp_path)
    owner = package / "probe.py"
    with (package / "cli.py").open("a", encoding="utf-8") as handle:
        handle.write('\nROUTES["probe run"] = "probe"\nGROUP_OWNERS["probe"] = "probe"\n')

    # Valid COMMANDS and GROUP_HELP load statically through the real CLI.
    owner.write_text(
        'import argparse\n'
        'def run(args):\n    print(f"count={args.count}")\n'
        'GROUP_HELP = {"probe": "Static probe group"}\n'
        'COMMANDS = [{"words": "probe run", "run": "run", "changes_state": False, '
        '"help": "Run the static probe", '
        '"args": [(("--count",), {"type": int, "default": 1}), '
        '(("--hidden",), {"help": argparse.SUPPRESS})], '
        '"position": 15, "listing": "| `forge probe run` | Run the static probe |"}]\n',
        encoding="utf-8",
    )
    group_help = repo.forge("probe", "--help")
    assert group_help.returncode == 0, group_help.stderr
    assert "Static probe group" in group_help.stdout
    ran = repo.forge("probe", "run", "--count", "4")
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == "count=4\n"

    # Executable expressions inside COMMANDS are refused without running.
    cmd_marker = tmp_path / "cmd-executed.txt"
    owner.write_text(
        'GROUP_HELP = {"probe": "Static probe group"}\n'
        f'COMMANDS = [{{"words": "probe run", "run": "run", "changes_state": False, '
        f'"help": __import__("pathlib").Path({str(cmd_marker)!r}).write_text("ran") or "bad", '
        f'"args": [], "position": 15, "listing": "| `forge probe run` | bad |"}}]\n',
        encoding="utf-8",
    )
    bad_cmd = repo.forge("probe", "run", "--help")
    assert bad_cmd.returncode != 0
    assert not cmd_marker.exists(), "COMMANDS declaration loader executed arbitrary code!"
    assert "Unsupported declaration expression" in bad_cmd.stderr

    # Executable expressions inside GROUP_HELP are also refused without running.
    group_marker = tmp_path / "group-executed.txt"
    owner.write_text(
        f'GROUP_HELP = {{"probe": __import__("pathlib").Path({str(group_marker)!r}).write_text("ran") or "bad"}}\n'
        'COMMANDS = [{"words": "probe run", "run": "run", "changes_state": False, '
        '"help": "Safe", "args": [], "position": 15, "listing": "| `forge probe run` | Safe |"}]\n',
        encoding="utf-8",
    )
    bad_group = repo.forge("probe", "--help")
    assert bad_group.returncode != 0
    assert not group_marker.exists(), "GROUP_HELP declaration loader executed arbitrary code!"
    assert "Unsupported declaration expression" in bad_group.stderr


def test_2_pyproject_configures_ruff_and_pyright():
    """pyproject.toml declares ruff and pyright configuration for src/forge."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ruff = data["tool"]["ruff"]
    pyright = data["tool"]["pyright"]
    assert ruff["target-version"] == "py311"
    assert "src/forge/templates" in ruff["extend-exclude"]
    assert pyright["pythonVersion"] == "3.11"
    assert "src/forge" in pyright["include"]
    assert "src/forge/templates" in pyright["exclude"]


def test_3_function_length_ratchet_enforces_200_line_ceiling(tmp_path):
    """Function-length guard allows 200 lines, rejects 201, and enforces tightening/removal."""
    assert test_rules.MAX_FUNCTION_LINES == 200
    sample = tmp_path / "src" / "forge" / "sample.py"
    sample.parent.mkdir(parents=True)
    sample.write_text("def at_limit():\n" + "\n".join("    x = 1" for _ in range(199)) + "\n", encoding="utf-8")
    test_rules._check_function_lengths(tmp_path, {})

    sample.write_text("def over_limit():\n" + "\n".join("    x = 1" for _ in range(200)) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="functions over length ceiling"):
        test_rules._check_function_lengths(tmp_path, {})
    test_rules._check_function_lengths(tmp_path, {("src/forge/sample.py", "over_limit"): 201})

    with pytest.raises(AssertionError, match="lower ceiling"):
        test_rules._check_function_lengths(tmp_path, {("src/forge/sample.py", "over_limit"): 205})

    sample.write_text("def over_limit():\n" + "\n".join("    x = 1" for _ in range(201)) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="functions over length ceiling"):
        test_rules._check_function_lengths(tmp_path, {("src/forge/sample.py", "over_limit"): 201})

    with pytest.raises(AssertionError, match="remove shrunk functions"):
        test_rules._check_function_lengths(tmp_path, {
            ("src/forge/sample.py", "over_limit"): 202,
            ("src/forge/sample.py", "gone"): 250,
        })
    test_rules._check_function_lengths(ROOT, test_rules.GRANDFATHERED_LONG_FUNCTIONS)
