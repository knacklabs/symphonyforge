"""Prove forge-slack wait kind filtering and proactive missing files:read status reporting."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from test_slack_delivery_modes import _ListenerHarness, _bot_payload, _human_payload
from test_slack_ux2 import FAKE_THREAD_FOLLOW_CLIENT, _init_git_repo
from test_slack_wake import SOURCE, _wait_until

STORY = "slack-wait-actionable-and-scope"
pytestmark = pytest.mark.platform

_SCOPE_SITE_SUFFIX = """
_orig_auth_test = _ThreadFollowWebClient.auth_test

def _scoped_auth_test(self, **kwargs):
    data = _orig_auth_test(self, **kwargs)
    raw_scopes = _os.environ.get("FORGE_TEST_OAUTH_SCOPES")
    if raw_scopes is None:
        return data
    from slack_sdk.web.slack_response import SlackResponse
    return SlackResponse(
        client=self,
        http_verb="POST",
        api_url="https://slack.com/api/auth.test",
        req_args={},
        data=data,
        headers={"x-oauth-scopes": raw_scopes},
        status_code=200,
    )

_ThreadFollowWebClient.auth_test = _scoped_auth_test
"""


def _start_wait_filtered(harness: _ListenerHarness, session: str, *flags: str, cwd: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "forge.slack", "wait", session, *flags],
        cwd=cwd, env=harness.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    harness.child_procs.append(proc)
    _wait_until(
        lambda: harness.status_sessions(cwd=cwd).get(session, {}).get("mode") == "wait",
        message=f"wait {session} {' '.join(flags)} did not arm",
    )
    return proc


def _wait_rearmed(harness: _ListenerHarness, session: str, *, cwd: Path) -> None:
    _wait_until(
        lambda: harness.status_sessions(cwd=cwd).get(session, {}).get("mode") == "wait",
        message=f"wait {session} did not re-arm after skipping non-matching message",
    )


@pytest.mark.skipif(os.name != "posix", reason="forge-slack wait uses Unix sockets")
def test_1_wait_actionable_and_kinds_filter_without_replay():
    # 1. Protects forge-slack wait --actionable/--kinds filtering, refusal validation, and no replay on reconnect.
    # 2. Regression: wait wakes on fyi/shipped/claimed, drops untyped human replies, or replays skipped receipts.
    # 3. Closest: tests/test_slack_service_and_wait_reconnect.py (new contract: kind filtering in wait).
    with tempfile.TemporaryDirectory(prefix="swait-kind-", dir="/tmp") as tmp:
        root = Path(tmp)
        repo = _init_git_repo(root / "repo")
        harness = _ListenerHarness(root, user_id="U1", bot_user_id="UBOT1", bot_id="B1")
        harness.default_cwd = repo
        harness.write_config(
            'app_token = "xapp-kind-test"\n'
            'bot_token = "xoxb-kind-test"\n'
            'team_id = "T1"\n'
            'user_id = "U1"\n'
            'bot_user_id = "UBOT1"\n'
            'people_confirmed = true\n\n'
            "[bots]\n"
            'B1 = "U1"\n'
            'B2 = "U2"\n\n'
            "[people]\n"
            'bob = "U2"\n\n'
            f"[projects.{json.dumps(str(repo))}]\n"
            'channel = "C1"\n'
            'sessions = ["main"]\n'
        )
        try:
            # Invalid flag combinations refuse cleanly before starting the listener.
            for bad_flags, expected in (
                (("--actionable", "--kinds", "ask"), "not both"),
                (("--kinds", ""), "comma-separated"),
                (("--kinds", "ask,"), "comma-separated"),
                (("--kinds", "unknown"), "Invalid --kinds"),
            ):
                refused = harness.run("wait", "main", *bad_flags, cwd=repo)
                assert refused.returncode == 1
                assert expected in refused.stderr
            assert json.loads(harness.run("status", "--json", cwd=repo).stdout)["running"] is False

            started = harness.run("listen", "--background", cwd=repo)
            assert started.returncode == 0, started.stderr

            # --actionable skips fyi, shipped, claimed and wakes on all four actionable kinds
            # (ask, blocked, handoff, decision), including untyped human messages routed as ask.
            w_act = _start_wait_filtered(harness, "main", "--actionable", cwd=repo)
            for idx, kind in enumerate(("fyi", "shipped", "claimed"), start=1):
                harness.push_event(
                    f"ev-skip-{kind}",
                    _bot_payload(
                        f"ev-skip-{kind}", "B2",
                        f"<@U1> main:\nFrom U2 peer\n[{kind}] status {idx}",
                        f"1700010000.000{idx}00",
                    ),
                )
                _wait_rearmed(harness, "main", cwd=repo)
                assert w_act.poll() is None, f"--actionable wrongly woke on [{kind}]"

            harness.push_event(
                "ev-ask",
                _human_payload("ev-ask", "U2", "<@U1> main: quick question here", "1700010000.000400"),
            )
            ask_rec = harness.finish_wait(w_act)
            assert ask_rec["event_id"] == "ev-ask"
            assert ask_rec["kind"] == "ask"

            # After listener restart, re-arm WITHOUT a filter to prove skipped receipts were consumed.
            assert harness.run("stop", "--for-restart", cwd=repo).returncode == 0
            assert harness.run("listen", "--background", cwd=repo).returncode == 0
            w_unfiltered = _start_wait_filtered(harness, "main", cwd=repo)
            harness.push_event(
                "ev-after-restart",
                _bot_payload(
                    "ev-after-restart", "B2",
                    "<@U1> main:\nFrom U2 peer\n[fyi] fresh post",
                    "1700010000.000500",
                ),
            )
            fresh_rec = harness.finish_wait(w_unfiltered)
            assert fresh_rec["event_id"] == "ev-after-restart"

            for idx, kind in enumerate(("blocked", "handoff", "decision"), start=6):
                w_each = _start_wait_filtered(harness, "main", "--actionable", cwd=repo)
                harness.push_event(
                    f"ev-act-{kind}",
                    _bot_payload(
                        f"ev-act-{kind}", "B2",
                        f"<@U1> main:\nFrom U2 peer\n[{kind}] action {idx}",
                        f"1700010000.000{idx}00",
                    ),
                )
                act_rec = harness.finish_wait(w_each)
                assert act_rec["event_id"] == f"ev-act-{kind}"
                assert act_rec["kind"] == kind

            # Explicit --kinds matches every requested kind (both blocked and handoff) and skips others.
            w_kinds = _start_wait_filtered(harness, "main", "--kinds", "blocked,handoff", cwd=repo)
            for idx, kind in enumerate(("ask", "fyi"), start=1):
                harness.push_event(
                    f"ev-kskip-{kind}",
                    _bot_payload(
                        f"ev-kskip-{kind}", "B2",
                        f"<@U1> main:\nFrom U2 peer\n[{kind}] skip me",
                        f"1700010001.000{idx}00",
                    ),
                )
                _wait_rearmed(harness, "main", cwd=repo)
                assert w_kinds.poll() is None, f"--kinds blocked,handoff wrongly woke on [{kind}]"
            harness.push_event(
                "ev-blocked",
                _bot_payload(
                    "ev-blocked", "B2",
                    "<@U1> main:\nFrom U2 peer\n[blocked] waiting on API",
                    "1700010001.000300",
                ),
            )
            blk_rec = harness.finish_wait(w_kinds)
            assert blk_rec["event_id"] == "ev-blocked"
            assert blk_rec["kind"] == "blocked"

            w_handoff = _start_wait_filtered(harness, "main", "--kinds", "blocked,handoff", cwd=repo)
            harness.push_event(
                "ev-handoff",
                _bot_payload(
                    "ev-handoff", "B2",
                    "<@U1> main:\nFrom U2 peer\n[handoff] over to you",
                    "1700010001.000400",
                ),
            )
            hoff_rec = harness.finish_wait(w_handoff)
            assert hoff_rec["event_id"] == "ev-handoff"
            assert hoff_rec["kind"] == "handoff"
            harness.stop()

            # Legacy/untyped receipts (kind="message", kind="", or omitted):
            # both --actionable and explicit --kinds strictly match the four/requested kinds.
            forge_dir = harness.xdg / "forge"
            ready = root / "legacy-ready"
            seq_script = (
                "import json, os, signal, sys\n"
                "from pathlib import Path\n"
                "from forge import slack_inbox\n"
                "msgs = json.loads(sys.argv[3])\n"
                "inbox_path = slack_inbox.inbox(Path(sys.argv[1]), 'U1')\n"
                "stop = False\n"
                "signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__('stop', True))\n"
                "with slack_inbox.open_inbox(inbox_path) as server:\n"
                "    server.settimeout(0.1)\n"
                "    Path(sys.argv[2]).write_text('ready', encoding='utf-8')\n"
                "    while not stop:\n"
                "        try:\n"
                "            conn, _ = server.accept()\n"
                "        except TimeoutError:\n"
                "            continue\n"
                "        with conn:\n"
                "            req = json.loads(conn.recv(4096).decode() or '{}')\n"
                "            if req.get('action') == 'status':\n"
                "                conn.sendall(json.dumps({'ok': True, 'running': True, 'connected': True, 'pid': os.getpid(), 'sessions': []}).encode() + b'\\n')\n"
                "            elif req.get('action') == 'wait' and msgs:\n"
                "                conn.sendall(b'{\"ok\":true,\"dropped_before\":0}\\n')\n"
                "                conn.sendall(json.dumps({'message': msgs.pop(0)}).encode() + b'\\n')\n"
                "            else:\n"
                "                conn.sendall(b'{\"ok\":true}\\n')\n"
            )
            legacy_msgs = [
                {"event_id": "leg-fyi", "text": "[fyi] untyped tag"},
                {"event_id": "leg-msg", "text": "owner reply", "kind": "message"},
                {"event_id": "leg-empty", "text": "owner follow-up", "kind": ""},
                {"event_id": "leg-ask", "text": "[ask] parsed from text"},
                {"event_id": "leg-untyped", "text": "no kind here"},
                {"event_id": "leg-shipped", "text": "merged", "kind": "shipped"},
            ]
            legacy_proc = subprocess.Popen(
                [sys.executable, "-P", "-c", seq_script, str(forge_dir), str(ready), json.dumps(legacy_msgs)],
                cwd=root, env=harness.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            harness.child_procs.append(legacy_proc)
            _wait_until(ready.exists, message="legacy wait stub did not start")
            res1 = harness.run("wait", "main", "--actionable", cwd=repo)
            assert res1.returncode == 0, res1.stderr
            assert json.loads(res1.stdout)["event_id"] == "leg-ask"
            res2 = harness.run("wait", "main", "--kinds", "shipped", cwd=repo)
            assert res2.returncode == 0, res2.stderr
            assert json.loads(res2.stdout)["event_id"] == "leg-shipped"
            legacy_proc.terminate()
            legacy_proc.wait(timeout=5)
        finally:
            harness.stop()


@pytest.mark.skipif(os.name != "posix", reason="forge-slack listener uses Unix sockets")
def test_2_status_reports_missing_files_read_scope_proactively():
    # 1. Protects proactive missing files:read reporting in forge-slack status (--json and plain text).
    # 2. Regression: status stays silent when auth.test X-OAuth-Scopes omits files:read (including lowercase header).
    # 3. Closest: tests/test_slack_files.py::test_1_missing_scope_degrades_cleanly_without_saving_login_pages.
    with tempfile.TemporaryDirectory(prefix="sscope-", dir="/tmp") as tmp:
        root = Path(tmp)
        repo = _init_git_repo(root / "repo")
        harness = _ListenerHarness(root, user_id="U1", bot_user_id="UBOT1", bot_id="B1")
        harness.default_cwd = repo
        (harness.stub / "sitecustomize.py").write_text(
            FAKE_THREAD_FOLLOW_CLIENT + _SCOPE_SITE_SUFFIX, encoding="utf-8",
        )
        harness.write_config(
            'app_token = "xapp-scope-test"\n'
            'bot_token = "xoxb-scope-test"\n'
            'team_id = "T1"\n'
            'user_id = "U1"\n'
            'bot_user_id = "UBOT1"\n\n'
            "[bots]\n"
            'B1 = "U1"\n\n'
            f"[projects.{json.dumps(str(repo))}]\n"
            'channel = "C1"\n'
            'sessions = ["main"]\n'
        )
        try:
            # Missing files:read in auth.test X-OAuth-Scopes (lowercase header) surfaces before any file_share event.
            harness.env["FORGE_TEST_OAUTH_SCOPES"] = "channels:history,channels:read,chat:write"
            started = harness.run("listen", "--background", cwd=repo)
            assert started.returncode == 0, started.stderr

            st_json = json.loads(harness.run("status", "--json", cwd=repo).stdout)
            assert st_json["missing_scopes"] == ["files:read"]
            st_plain = harness.run("status", cwd=repo)
            assert st_plain.returncode == 0, st_plain.stderr
            assert "Missing scopes: files:read" in st_plain.stdout
            assert "forge-slack manifest" in st_plain.stdout
            assert "reinstall" in st_plain.stdout
            assert "forge-slack stop && forge-slack listen --background" in st_plain.stdout

            # After adding files:read and reinstalling (restart picks up updated scopes), warning clears.
            assert harness.run("stop", "--for-restart", cwd=repo).returncode == 0
            harness.env["FORGE_TEST_OAUTH_SCOPES"] = "channels:history,channels:read,chat:write,files:read"
            restarted = harness.run("listen", "--background", cwd=repo)
            assert restarted.returncode == 0, restarted.stderr

            ok_json = json.loads(harness.run("status", "--json", cwd=repo).stdout)
            assert ok_json["missing_scopes"] == []
            ok_plain = harness.run("status", cwd=repo)
            assert ok_plain.returncode == 0, ok_plain.stderr
            assert "Missing scopes:" not in ok_plain.stdout
        finally:
            harness.stop()
