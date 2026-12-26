"""The rules that keep Forge itself honest: one test per rule, small, pinned and fast.

Each test is named test_<criterion>_<rule>; numbers are unique within its story or fix.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_split_commands import callable_root_commands

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "docs" / "specs" / "lean-forge-v1.md"
WORKFLOW = ROOT / ".github" / "workflows" / "forge-next.yml"

# Every active criterion in the spec must have its test (on since ADOPT).
EVERY_CRITERION_TESTED = True
# The spec's own story: a test file without a STORY constant cites the spec's criteria too.
SPEC_STORY = "FORGE-NEXT-1"


def _check_forge_imports(tree: ast.AST, filename: str) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "forge.score":
            continue
        names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                 else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
        assert not any(name == "forge" or name.startswith("forge.") for name in names), (
            f"{filename}:{node.lineno} imports forge; run the forge command instead")


def test_4_one_test_per_rule():
    _check_forge_imports(ast.parse("from forge.score import parse, bar as score_bar"), "allowed.py")
    for source in ("import forge", "import forge.cli as app", "from forge import cli as app",
                   "from forge.cli import main as run", "import forge.score"):
        with pytest.raises(AssertionError, match=r"refused\.py:1 imports forge"):
            _check_forge_imports(ast.parse(source), "refused.py")

    cited: dict[tuple[str, int], str] = {}
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # Story and fix files set STORY = "<key>"; numbers stay unique across that item's files.
        story = next((node.value.value for node in tree.body if isinstance(node, ast.Assign)
                      and isinstance(node.value, ast.Constant)
                      and [getattr(target, "id", "") for target in node.targets] == ["STORY"]),
                     SPEC_STORY)
        _check_forge_imports(tree, path.name)
        for node in tree.body:
            assert not (isinstance(node, ast.ClassDef) and node.name.startswith("Test")), (
                f"{path.name}: {node.name} hides tests in a class; use test functions")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                # A fix's command renderer test carries its own numbered criterion too.
                match = re.fullmatch(r"test_(\d+)_\w+", node.name)
                assert match, f"{path.name}: {node.name} cites no criterion; name it test_<n>_<rule>"
                number = (story, int(match[1]))
                assert number not in cited, (
                    f"criterion {number[1]} {story} has two tests: {cited[number]} and "
                    f"{path.name}::{node.name}")
                cited[number] = f"{path.name}::{node.name}"
    if EVERY_CRITERION_TESTED:
        criteria = SPEC.read_text(encoding="utf-8").split("## Acceptance criteria")[1]
        numbers = {int(n) for n in re.findall(r"^(\d+)\. \*\*", criteria, re.M)}
        spec = {n for story, n in cited if story == SPEC_STORY}
        missing = numbers - spec - {30}  # Criterion 30 covered the retired migrate command.
        assert not missing, f"criteria with no test: {sorted(missing)}"
        assert not spec - numbers, f"tests citing no criterion: {sorted(spec - numbers)}"


MAX_FUNCTION_LINES = 200
# Grandfathered functions over 200 lines; ceilings may only shrink as functions are decomposed.
GRANDFATHERED_LONG_FUNCTIONS: dict[tuple[str, str], int] = {
    ("src/forge/adapters/antigravity.py", "turn"): 273,
    ("src/forge/adapters/codex.py", "turn"): 318,
    ("src/forge/adapters/codex_turn.py", "main"): 293,
    ("src/forge/state/slack_inbox.py", "LocalInbox._handle"): 248,
    ("src/forge/workflows/board_cto.py", "summary"): 281,
    ("src/forge/workflows/board_item_time.py", "machine_board"): 804,
    ("src/forge/workflows/board_item_time.py", "machine_board.derive"): 300,
    ("src/forge/workflows/close.py", "_close"): 601,
    ("src/forge/workflows/doctor.py", "doctor"): 298,
    ("src/forge/workflows/escapes.py", "collect"): 228,
    ("src/forge/workflows/feature_python.py", "_service_source"): 210,
    ("src/forge/workflows/feature_python_tests.py", "render_python_tests"): 798,
    ("src/forge/workflows/feature_tests.py", "render_api_tests"): 463,
    ("src/forge/workflows/feature_tests.py", "render_mcp_cases"): 500,
    ("src/forge/workflows/land.py", "_land_one"): 290,
    ("src/forge/workflows/land.py", "_queue"): 230,
    ("src/forge/workflows/merge.py", "merge"): 355,
    ("src/forge/workflows/prcheck_ships.py", "ships"): 392,
    ("src/forge/workflows/review.py", "run"): 241,
    ("src/forge/workflows/review_retry.py", "run"): 215,
    ("src/forge/workflows/runner.py", "_loop"): 904,
    ("src/forge/workflows/runner.py", "_loop.run_pass"): 679,
    ("src/forge/workflows/slack.py", "main"): 249,
    ("src/forge/workflows/slack_setup.py", "run_setup"): 360,
    ("src/forge/workflows/slack_transport.py", "listen"): 1063,
    ("src/forge/workflows/slack_transport.py", "listen._route_message"): 496,
    ("src/forge/workflows/story.py", "_read"): 236,
    ("src/forge/workflows/time_records.py", "item"): 318,
    ("src/forge/workflows/worker.py", "_work"): 447,
}


def _walk_function_lengths(node: ast.AST, prefix: str = ""):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qname = f"{prefix}.{child.name}" if prefix else child.name
            yield qname, (child.end_lineno or child.lineno) - child.lineno + 1
            yield from _walk_function_lengths(child, qname)
        elif isinstance(child, ast.ClassDef):
            qname = f"{prefix}.{child.name}" if prefix else child.name
            yield from _walk_function_lengths(child, qname)
        else:
            yield from _walk_function_lengths(child, prefix)


def _check_function_lengths(root: Path, ceilings: dict[tuple[str, str], int]) -> None:
    observed: dict[tuple[str, str], int] = {}
    for path in sorted((root / "src" / "forge").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith("src/forge/templates/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for qname, span in _walk_function_lengths(tree):
            if span > MAX_FUNCTION_LINES:
                observed[(rel, qname)] = span
    too_long = {
        key: (span, ceilings.get(key, MAX_FUNCTION_LINES))
        for key, span in observed.items()
        if span > ceilings.get(key, MAX_FUNCTION_LINES)
    }
    assert not too_long, f"functions over length ceiling ({MAX_FUNCTION_LINES} default): {too_long}"
    stale = [key for key in ceilings if key not in observed]
    assert not stale, f"remove shrunk functions from GRANDFATHERED_LONG_FUNCTIONS: {stale}"
    can_tighten = {
        key: (observed[key], ceiling)
        for key, ceiling in ceilings.items()
        if observed[key] < ceiling
    }
    assert not can_tighten, f"lower ceiling in GRANDFATHERED_LONG_FUNCTIONS: {can_tighten}"


def test_5_forge_stays_small(repo, tmp_path):
    # Decision 0106 removes the total ceiling; module, function and command limits still apply.
    sample = tmp_path / "src" / "forge" / "sample.py"
    sample.parent.mkdir(parents=True)
    # Independent 200-line (allowed) and 201-line (rejected) boundaries.
    sample.write_text("def at_limit():\n" + "\n".join("    x = 1" for _ in range(199)) + "\n", encoding="utf-8")
    _check_function_lengths(tmp_path, {})
    sample.write_text("def over_limit():\n" + "\n".join("    x = 1" for _ in range(200)) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="functions over length ceiling"):
        _check_function_lengths(tmp_path, {})
    _check_function_lengths(tmp_path, {("src/forge/sample.py", "over_limit"): 201})
    # Partial reduction above 200 lines must tighten the grandfathered ceiling permanently.
    with pytest.raises(AssertionError, match="lower ceiling"):
        _check_function_lengths(tmp_path, {("src/forge/sample.py", "over_limit"): 205})
    # Growth past a grandfathered ceiling must fail.
    sample.write_text("def over_limit():\n" + "\n".join("    x = 1" for _ in range(201)) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="functions over length ceiling"):
        _check_function_lengths(tmp_path, {("src/forge/sample.py", "over_limit"): 201})
    with pytest.raises(AssertionError, match="remove shrunk functions"):
        _check_function_lengths(tmp_path, {
            ("src/forge/sample.py", "over_limit"): 202,
            ("src/forge/sample.py", "gone"): 250,
        })

    files = (ROOT / "src" / "forge").rglob("*.py")
    lines = {p.relative_to(ROOT).as_posix(): p.read_bytes().count(b"\n") for p in files}
    too_long = {path: n for path, n in lines.items() if n > 1200}
    assert not too_long, f"modules over 1,200 lines: {too_long}"
    _check_function_lengths(ROOT, GRANDFATHERED_LONG_FUNCTIONS)

    commands = callable_root_commands(repo)
    # Decisions 0104/0105 add test/stop; FORGE-MOD-1 adds lanes; FORGE-BOARD-3 adds assign.
    # FORGE-INTAKE-1 adds start; the forge-ask fix adds ask; FORGE-RELEASEBRANCH-1 adds release.
    # FORGE-NOTES-1 adds note as the 27th command.
    assert len(commands) <= 27, f"{len(commands)} commands: {commands}"



@pytest.mark.platform
def test_10_version_pin(repo, tmp_path, monkeypatch):
    version = repo.forge("--version").stdout.split()[-1]
    # A mismatch runs the pinned release through uv; inside that run, a mismatch still refuses.
    monkeypatch.setenv("FORGE_PINNED_RUN", "v0.0.1")
    assert re.fullmatch(r"v\d+\.\d+\.\d+\S*", version), version

    repo.write("forge.toml", 'version = "v0.0.1"\n')
    refused = repo.forge("sync")
    assert refused.returncode != 0
    assert refused.stderr == (
        f"Forge {version} is installed, but this repo pins v0.0.1.\n"
        "Next: uv tool install symphony-forge==0.0.1\n")
    for read_only in (["--version"], ["doctor"], ["next"]):
        assert "uv tool install" not in repo.forge(*read_only).stderr

    repo.write("forge.toml", f'version = "{version}"\n')
    assert "uv tool install" not in repo.forge("sync").stderr

    # Installing from a tag prints that tag's version.
    uv = shutil.which("uv")
    assert uv, "the version pin rule needs uv, which Forge installs with"
    source = tmp_path / "release"
    shutil.copytree(ROOT / "src" / "forge", source / "src" / "forge",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "pyproject.toml", source)
    shutil.copy(ROOT / "README.md", source)
    for rel in (".codex/skills/app-baseline/SKILL.md",
                ".codex/skills/test-audit/SKILL.md", ".codex/skills/test-audit/NOTICE.md",
                ".codex/skills/forge/fde.md", ".claude/skills/remote-approval/SKILL.md"):
        (source / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, source / rel)
    repo.git("init", "-q", str(source))
    repo.git("add", "-A", cwd=source)
    repo.git("commit", "-q", "-m", "Release", cwd=source)
    repo.git("tag", version, cwd=source)
    env = {**os.environ, "UV_TOOL_DIR": str(tmp_path / "tools"),
           "UV_TOOL_BIN_DIR": str(tmp_path / "tool-bin")}
    subprocess.run([uv, "tool", "install", "-q", f"git+{source.as_uri()}@{version}"], env=env,
                   check=True, capture_output=True, timeout=120)
    # Not shutil.which: on Windows it searches the current folder first and finds the old forge.cmd.
    installed = next(p for p in (tmp_path / "tool-bin").iterdir() if p.stem.lower() == "forge")
    shown = subprocess.run([installed, "--version"], capture_output=True, text=True, check=True)
    assert shown.stdout.split()[-1] == version


def test_31_speed():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    # Check every Ubuntu label, including matrix entries and container routing.
    # A single pinned job must not hide another job that follows ubuntu-latest.
    for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
        labels = re.findall(r"\bubuntu-[\w.-]+\b", path.read_text(encoding="utf-8"))
        assert all(label == "ubuntu-24.04" for label in labels), (path.name, labels)
    assert "pytest tests" in workflow
    timeouts = [int(n) for n in re.findall(r"timeout-minutes: (\d+)", workflow)]
    # The suite's five-minute cap was replaced by ten when passing Ubuntu runs hit the limit.
    assert timeouts and max(timeouts) <= 10, f"job timeouts over ten minutes: {timeouts}"
