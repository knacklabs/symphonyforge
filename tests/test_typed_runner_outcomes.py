"""Typed runner outcomes replace printed-English matching for plan stops and queued PRs."""
from __future__ import annotations

import json
import os
import subprocess
import sys

from test_terminal_approval import ready, setup

STORY = "use-typed-runner-outcomes-for-plan-stops"


def test_1_planrun_publishes_typed_owner_outcome(repo, tmp_path):
    """planrun writes a structured owner outcome file when invoked by the background runner."""
    setup(repo)
    ready(repo, "SHOP")
    result_file = tmp_path / "plan-SHOP.result"
    env = {
        **os.environ,
        "FORGE_RUNNER": "1",
        "_FORGE_LAND_RESULT": json.dumps([str(result_file), "SHOP"]),
    }
    env.pop("SSH_CONNECTION", None)
    ran = subprocess.run(
        [sys.executable, "-c", "from forge.planrun import main; raise SystemExit(main())", "SHOP"],
        cwd=repo.path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert ran.returncode == 1, ran.stdout + ran.stderr
    assert "The plan for SHOP needs you." in ran.stdout
    assert result_file.is_file(), "planrun did not publish a typed outcome file"
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload[:4] == [result_file.name, "SHOP", "owner", "question"]
    assert "The plan is ready for your approval." in payload[5]
