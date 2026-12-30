"""Owner Slack story approval records and pushes natively outside a Git checkout.

Test-audit:
1. Protects the contract that sending `approve <KEY> <6-hex-digest>` from the configured Slack
   owner in the project channel records and pushes native story approval even when `forge-slack
   listen` runs outside a Git checkout, posts confirmation or rejection in the Slack thread, and
   rejects bots, teammates, broadcasts, stale/replayed events, wrong repos, history catch-up, and
   changed/ineligible plans.
2. Regressions: `forge-slack listen` failing outside a Git checkout because `sdk_read._parsed`
   calls `repo.root()` without `top`, missing Slack approval recording/push/thread reply, or
   accepting unauthorized, broadcast, stale, replayed, wrong-repo, history, or ineligible plans.
3. Closest existing tests: tests/test_codex_typed_approval.py and
   tests/test_resolve_mismatch_and_slack_thread_reply.py. Neither exercises Slack `approve <KEY>
   <digest>` through a real `forge-slack listen` running outside a Git checkout.
4. Drives real `forge` CLI commands and a real `forge-slack listen` process with third-party
   Slack socket/API edge fakes only.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from test_slack_wake import ROOT, _open_channel, _setup_workspace, _stop_listener, _wait_until
from test_story import DOC, ready, setup

STORY = "FORGE-SLACKAPPROVE-1"

_SITE_EXT = '''
def _chat_postMessage(self, *, channel, text, thread_ts=None, blocks=None, **kwargs):
    posts = Path(os.environ["FORGE_TEST_POSTS"])
    seq = len(posts.read_text(encoding="utf-8").splitlines()) + 1 if posts.exists() else 1
    ts = f"{int(os.environ['FORGE_TEST_POST_EPOCH'])}.{seq:06d}"
    with posts.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"channel": channel, "text": text, "ts": ts, "thread_ts": thread_ts}) + "\\n")
    return {"ok": True, "channel": channel, "ts": ts}

_StubWebClient.chat_postMessage = _chat_postMessage

def _conversations_history(self, *, channel, **kwargs):
    hist = os.environ.get("FORGE_TEST_HISTORY")
    if hist and Path(hist).is_file():
        msgs = json.loads(Path(hist).read_text(encoding="utf-8"))
        Path(hist).unlink(missing_ok=True)
        return {"ok": True, "messages": msgs, "has_more": False}
    return {"ok": True, "messages": [], "has_more": False}

_StubWebClient.conversations_history = _conversations_history

def _tracked_read_events(self):
    for line in sys.stdin:
        value = json.loads(line)
        if value.get("type") == "disconnect":
            print("RECONNECTED", flush=True)
            continue
        request = SimpleNamespace(
            type="events_api",
            envelope_id=value["envelope_id"],
            payload=value["payload"],
        )
        self.socket_mode_request_listeners[0](self, request)
        processed = os.environ.get("FORGE_TEST_PROCESSED")
        if processed:
            with Path(processed).open("a", encoding="utf-8") as handle:
                handle.write(value["envelope_id"] + "\\n")

FakeSocketModeClient.read_events = _tracked_read_events
'''


def _start_outside_listener(
    root: Path, home: Path, outside_cwd: Path, cfg: Path, fake: Path,
    posts_log: Path, processed_log: Path, now_epoch: int,
    *, history_file: Path | None = None,
):
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(cfg),
        "PYTHONPATH": os.pathsep.join((str(fake), str(ROOT / "src"), os.environ.get("PYTHONPATH", ""))),
        "FORGE_TEST_APP_TOKEN": "xapp-test-secret",
        "FORGE_TEST_ACKS": str(root / "acks.log"),
        "FORGE_TEST_CLOSED": str(root / "closed"),
        "FORGE_TEST_POSTS": str(posts_log),
        "FORGE_TEST_POST_EPOCH": str(now_epoch - 5),
        "FORGE_TEST_PROCESSED": str(processed_log),
    }
    if history_file is not None:
        env["FORGE_TEST_HISTORY"] = str(history_file)
    proc = subprocess.Popen(
        [sys.executable, "-m", "forge.slack", "listen"],
        cwd=outside_cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout_lines: queue.Queue[str] = queue.Queue()
    stderr_lines: list[str] = []
    stderr_lock = threading.Lock()

    def _read_stdout():
        for line in proc.stdout:
            stdout_lines.put(line.rstrip("\n"))

    def _read_stderr():
        for line in proc.stderr:
            with stderr_lock:
                stderr_lines.append(line)

    threads = [
        threading.Thread(target=_read_stdout, daemon=True),
        threading.Thread(target=_read_stderr, daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        ready_line = stdout_lines.get(timeout=8.0)
        assert ready_line == "READY", f"unexpected listener stdout: {ready_line!r}"
    except BaseException:
        _stop_listener(proc, threads)
        with stderr_lock:
            err = "".join(stderr_lines)
        raise AssertionError(f"listener failed to start: {err}") from None
    return proc, env, threads


def _story_code(repo, key: str) -> str:
    shown = repo.forge("next").stdout
    match = re.search(rf"show plans/{re.escape(key)}\.md[^\n]+approve_plan_([0-9a-f]{{6}})", shown)
    assert match, f"no approval code for {key} in:\n{shown}"
    return match[1]


def _read_posts(posts_log: Path) -> list[dict]:
    if not posts_log.is_file():
        return []
    return [json.loads(line) for line in posts_log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _prepare_slack(slack_root: Path, checkout: Path):
    s_home, _unused, s_cfg, s_fake = _setup_workspace(slack_root)
    site = s_fake / "sitecustomize.py"
    site.write_text(site.read_text(encoding="utf-8") + _SITE_EXT, encoding="utf-8")
    toml_path = s_cfg / "forge" / "slack.toml"
    toml_path.write_text(
        "people_confirmed = true\n"
        + toml_path.read_text(encoding="utf-8").replace(
            json.dumps(str(_unused.resolve())),
            json.dumps(str(checkout.resolve())),
        )
        + '\n[people]\nteammate = "U3"\n',
        encoding="utf-8",
    )
    os.chmod(toml_path, 0o600)
    outside = slack_root / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    return s_home, s_cfg, s_fake, outside


def _send_event(proc, event_id: str, *, text: str, ts: str, user: str = "U1",
                thread_ts: str | None = None, bot_id: str | None = None, subtype: str | None = None) -> None:
    event: dict[str, object] = {
        "type": "message",
        "channel": "C1",
        "user": user,
        "text": text,
        "ts": ts,
    }
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    if bot_id is not None:
        event["bot_id"] = bot_id
    if subtype is not None:
        event["subtype"] = subtype
    payload = {
        "envelope_id": f"env-{event_id}",
        "payload": {"team_id": "T1", "event_id": event_id, "event": event},
    }
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()


def _stop_channels(ch_procs: list, ch_readers: list) -> None:
    for ch_proc in ch_procs:
        if ch_proc.stdin:
            ch_proc.stdin.close()
        if ch_proc.poll() is None:
            ch_proc.terminate()
        ch_proc.wait(timeout=5)
        for stream in (ch_proc.stdout, ch_proc.stderr):
            if stream:
                stream.close()
    for reader in ch_readers:
        reader.join(timeout=5)
        assert not reader.is_alive()


def test_1_owner_slack_approve_records_and_pushes_outside_git_checkout(repo, tmp_path, monkeypatch):
    setup(repo, keys=("SHOP",))
    ready(repo, "SHOP")
    bare = Path(repo.git("remote", "get-url", "origin"))
    repo.git("push", "-q", "origin", "story/SHOP")
    shop_code = _story_code(repo, "SHOP")
    head_before = repo.git("rev-parse", "story/SHOP")

    # Separate repo with its own reviewed story to verify wrong-repo isolation.
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "Test"], check=True)
    (other / "forge.toml").write_text((repo.path / "forge.toml").read_text(encoding="utf-8"), encoding="utf-8")
    (other / "plans").mkdir()
    (other / "plans" / "OTHER.md").write_text(DOC.replace("save a basket", "other item"), encoding="utf-8")
    subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(other), "commit", "-qm", "init"], check=True)
    wrong_code = "deadbe" if shop_code != "deadbe" else "cafeba"

    for var in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_RUNNER", "FORGE_WORKER"):
        monkeypatch.delenv(var, raising=False)

    now_epoch = int(datetime.now(timezone.utc).timestamp())
    tmp_dir = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="sa-", dir=tmp_dir) as temporary:
        slack_root = Path(temporary)
        s_home, s_cfg, s_fake, outside = _prepare_slack(slack_root, repo.path)
        posts_log = slack_root / "posts.log"
        processed_log = slack_root / "processed.log"
        proc, ch_env, threads = _start_outside_listener(
            slack_root, s_home, outside, s_cfg, s_fake, posts_log, processed_log, now_epoch,
        )
        ch_procs: list = []
        ch_readers: list = []
        try:
            _open_channel(repo.path, ch_env, "main", ch_procs, ch_readers)
            # Bot, teammate, broadcast -> ignored with no approval.
            _send_event(proc, "101", text=f"<@U1> main: approve SHOP {shop_code}",
                        ts=f"{now_epoch + 1}.000101", user="U1", bot_id="B2", subtype="bot_message")
            _send_event(proc, "102", text=f"<@U1> main: approve SHOP {shop_code}",
                        ts=f"{now_epoch + 2}.000102", user="U3")
            _send_event(proc, "103", text=f"<@U1> forge-all: approve SHOP {shop_code}",
                        ts=f"{now_epoch + 3}.000103", user="U1")
            # Stale event, wrong digest, wrong repo key, ordinary prose.
            _send_event(proc, "104", text=f"<@U1> main: approve SHOP {shop_code}",
                        ts=f"{now_epoch - 1200}.000104", user="U1")
            _send_event(proc, "105", text=f"<@U1> main: approve SHOP {wrong_code}",
                        ts=f"{now_epoch + 4}.000105", user="U1")
            _send_event(proc, "106", text=f"<@U1> main: approve OTHER {shop_code}",
                        ts=f"{now_epoch + 5}.000106", user="U1")
            _send_event(proc, "107", text="<@U1> main: approve the plan please",
                        ts=f"{now_epoch + 6}.000107", user="U1")
            _wait_until(
                lambda: processed_log.is_file() and all(
                    f"env-{eid}" in processed_log.read_text(encoding="utf-8")
                    for eid in ("101", "102", "103", "104", "105", "106", "107")
                ),
                timeout=8.0,
                message="expected rejected Slack approval events to finish processing",
            )
            assert repo.git("rev-parse", "story/SHOP") == head_before
            posts = _read_posts(posts_log)
            assert any("stale" in p["text"].lower() for p in posts), posts
            assert sum(1 for p in posts if p["text"].startswith("Could not approve")) == 3, posts
            assert not any("Approved" in p["text"] for p in posts), posts

            # Valid live approval from the configured owner outside any Git checkout.
            live_ts = f"{now_epoch + 7}.000108"
            _send_event(proc, "108", text=f"<@U1> main: approve SHOP {shop_code}", ts=live_ts, user="U1")
            _wait_until(
                lambda: processed_log.is_file() and "env-108" in processed_log.read_text(encoding="utf-8"),
                timeout=8.0,
                message="expected valid Slack approval event to finish processing",
            )
            head_after = repo.git("rev-parse", "story/SHOP")
            assert head_after != head_before
            origin_head = subprocess.run(
                ["git", "--git-dir", str(bare), "rev-parse", "story/SHOP"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            assert origin_head == head_after
            assert "Next: forge task start SHOP/SAVE" in repo.forge("next").stdout
            posts = _read_posts(posts_log)
            assert any(
                p["thread_ts"] == live_ts and "recorded and pushed the approval" in p["text"]
                for p in posts
            ), posts

            # Replay with same event_id (different ts) or same ts (different event_id) is rejected.
            _send_event(proc, "108", text=f"<@U1> main: approve SHOP {shop_code}",
                        ts=f"{now_epoch + 8}.000109", user="U1")
            _send_event(proc, "110", text=f"<@U1> main: approve SHOP {shop_code}",
                        ts=live_ts, user="U1")
            _wait_until(
                lambda: processed_log.is_file() and "env-110" in processed_log.read_text(encoding="utf-8"),
                timeout=8.0,
                message="expected replayed Slack approval events to finish processing",
            )
            assert repo.git("rev-parse", "story/SHOP") == head_after
        finally:
            _stop_channels(ch_procs, ch_readers)
            _stop_listener(proc, threads)


def test_2_owner_slack_approve_rejects_history_and_changed_plan(repo, monkeypatch):
    setup(repo, keys=("SHOP",))
    shop_folder = ready(repo, "SHOP")
    shop_code = _story_code(repo, "SHOP")
    head_before = repo.git("rev-parse", "story/SHOP")
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_RUNNER", "FORGE_WORKER"):
        monkeypatch.delenv(var, raising=False)

    now_epoch = int(datetime.now(timezone.utc).timestamp())
    tmp_dir = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="sh-", dir=tmp_dir) as temporary:
        slack_root = Path(temporary)
        s_home, s_cfg, s_fake, outside = _prepare_slack(slack_root, repo.path)
        posts_log = slack_root / "posts.log"
        processed_log = slack_root / "processed.log"
        # Seed a cursor just before the history message so catch-up replays it with from_history=True.
        cursors_path = s_cfg / "forge" / "slack-cursors.json"
        cursors_path.parent.mkdir(parents=True, exist_ok=True)
        cursors_path.write_text(json.dumps({"C1": f"{now_epoch - 2}.000001"}), encoding="utf-8")
        history_file = slack_root / "history.json"
        history_file.write_text(
            json.dumps([{
                "type": "message",
                "channel": "C1",
                "user": "U1",
                "text": f"<@U1> main: approve SHOP {shop_code}",
                "ts": f"{now_epoch - 1}.000001",
            }]),
            encoding="utf-8",
        )
        proc, ch_env, threads = _start_outside_listener(
            slack_root, s_home, outside, s_cfg, s_fake, posts_log, processed_log, now_epoch,
            history_file=history_file,
        )
        ch_procs: list = []
        ch_readers: list = []
        try:
            _open_channel(repo.path, ch_env, "main", ch_procs, ch_readers)
            # Mutate the plan after cold read so it is changed/ineligible.
            (shop_folder / "plans" / "SHOP.md").write_text(
                DOC.replace("can save a basket", "can save two baskets"), encoding="utf-8",
            )
            _send_event(proc, "201", text=f"<@U1> main: approve SHOP {shop_code}",
                        ts=f"{now_epoch + 1}.000201", user="U1")
            _wait_until(
                lambda: processed_log.is_file() and "env-201" in processed_log.read_text(encoding="utf-8"),
                timeout=8.0,
                message="expected changed-plan Slack approval event to finish processing",
            )
            assert repo.git("rev-parse", "story/SHOP") == head_before
            posts = _read_posts(posts_log)
            assert any("Could not approve SHOP" in p["text"] for p in posts), posts
        finally:
            _stop_channels(ch_procs, ch_readers)
            _stop_listener(proc, threads)
