"""Static CLI declaration loading refuses code execution and pyproject configures linters."""
from __future__ import annotations

import tomllib
from pathlib import Path

from test_split_commands import _copy_forge

STORY = "replace-cli-eval-loader-and-add-arch-gua"
ROOT = Path(__file__).resolve().parents[1]


def test_1_cli_declaration_loader_refuses_code_execution(repo, tmp_path):
    """load_declarations parses COMMANDS statically and never evaluates arbitrary calls."""
    package = _copy_forge(repo, tmp_path)
    marker = tmp_path / "executed.txt"
    (package / "probe.py").write_text(
        f'COMMANDS = [{{"words": "probe", "run": "probe", "changes_state": False, '
        f'"help": __import__("pathlib").Path({str(marker)!r}).write_text("ran") or "bad", '
        f'"args": [], "position": 15, "listing": "| `forge probe` | bad |"}}]\n',
        encoding="utf-8",
    )
    with (package / "cli.py").open("a", encoding="utf-8") as handle:
        handle.write('\nROUTES["probe"] = "probe"\n')
    result = repo.forge("probe", "--help")
    assert result.returncode != 0
    assert not marker.exists(), "declaration loader executed arbitrary code!"
    assert "Unsupported declaration expression" in result.stderr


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
