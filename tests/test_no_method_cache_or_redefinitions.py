"""Regression checks for method @cache leaks, loop shadowing, and duplicate top-level definitions."""
import ast
import subprocess
import sys
from pathlib import Path

STORY = "FIX-CLEAN-RUFF-METHOD-CACHE-AND-REDEFS"
ROOT = Path(__file__).resolve().parents[1]


def _run_python(code: str) -> None:
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr or result.stdout


def _top_level_bindings(path: Path) -> dict[str, list[int]]:
    tree = ast.parse(path.read_text("utf-8"), filename=str(path))
    seen: dict[str, list[int]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        names: list[str] = []
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.append(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.append(target.id)
                elif isinstance(target, (ast.Tuple, ast.List)):
                    names.extend(elt.id for elt in target.elts if isinstance(elt, ast.Name))
        for name in names:
            seen.setdefault(name, []).append(node.lineno)
    return {name: lines for name, lines in seen.items() if len(lines) > 1}


def test_1_recorder_identify_is_staticmethod_and_maps_forge_files():
    _run_python(
        "import inspect\n"
        "from forge.state import Recorder\n"
        "assert isinstance(inspect.getattr_static(Recorder, 'identify'), staticmethod)\n"
        "assert Recorder.identify('/repo/src/forge/state/__init__.py') == 'src/forge/state/__init__.py'\n"
        "assert Recorder.identify(r'C:\\repo\\src\\forge\\cli.py') == 'src/forge/cli.py'\n"
        "assert Recorder.identify('/other/package/mod.py') is None\n"
    )


def test_2_example_spans_does_not_shadow_loop_variable_and_preserves_spans():
    source = (ROOT / "src/forge/workflows/feature_remove.py").read_text("utf-8")
    tree = ast.parse(source)
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_example_spans")
    for node in ast.walk(func):
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            iter_names = {n.id for n in ast.walk(node.iter) if isinstance(n, ast.Name)}
            assert node.target.id not in iter_names

    _run_python(
        "from forge.workflows.feature_remove import _example_spans\n"
        "text = 'example: [a, [b]]\\nexample = \"unclosed\\nexample: (x'\n"
        "assert _example_spans(text) == [\n"
        "    (0, text.index(']]') + 1),\n"
        "    (text.index('example ='), text.index('\\nexample:')),\n"
        "    (text.index('example: (x'), len(text) - 1),\n"
        "]\n"
    )


def test_3_workflows_have_no_duplicate_top_level_bindings():
    for rel in (
        "src/forge/workflows/native.py",
        "src/forge/workflows/sync.py",
        "src/forge/workflows/sync_output.py",
    ):
        assert _top_level_bindings(ROOT / rel) == {}, rel

    _run_python(
        "from forge.workflows import native, sync, sync_output\n"
        "assert sync_output.BEGIN == '<!-- forge:begin -->'\n"
        "assert sync_output.END == '<!-- forge:end -->'\n"
        "assert sync_output.FORGE_COMMAND.search('forge hook run')\n"
        "assert hasattr(native, 'Path') and hasattr(sync, 'repo')\n"
    )
