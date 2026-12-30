"""Owner Slack story approval records and pushes natively outside a Git checkout.

Test-audit:
1. Protects the contract that sending `approve <KEY> <6-hex-digest>` from the configured Slack
   owner in the project channel (addressed, tracked thread, or bare in a single-project channel)
   records and pushes native story approval even when `forge-slack listen` runs outside a Git
   checkout, reports local-only when `origin` is missing or push fails, posts each confirmation
   or rejection in its own Slack thread, excludes passive `channel_all` copies on shared channels,
   and rejects bots, teammates, broadcasts, stale/replayed events, wrong repos, history catch-up,
   and changed/ineligible plans.
2. Regressions: `forge-slack listen` failing outside a Git checkout because `sdk_read._parsed`
   calls `repo.root()` without `top`; passive `channel_all` deliveries approving another project
   on a shared channel; bare commands failing in default addressed mode on a single-project
   channel; `_save_approval` reporting pushed=True when `origin` is missing; or missing/wrong
   per-thread refusal replies for history, stale, replayed, wrong-repo, or ineligible plans.
3. Closest existing tests: tests/test_codex_typed_approval.py and
   tests/test_resolve_mismatch_and_slack_thread_reply.py. Neither exercises Slack `approve <KEY>
   <digest>` through a real `forge-slack listen` running outside a Git checkout.
4. Drives real `forge` CLI commands and a real `forge-slack listen` process with third-party
   Slack socket/API edge fakes only.
"""
from __future__ import annotations

import hashlib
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


def _doc_digest(text: str) -> str:
    what = re.search(r"## What changes for you\s*(.*?)\n## ", text, re.S)
    done = re.search(r"## Done when\s*(.*?)\n## ", text, re.S)
    assert what and done
    return hashlib.sha256((what[1].strip() + "\n" + done[1].strip()).encode("utf-8")).hexdigest()[:6]


def _read_posts(posts_log: Path) -> list[dict]:
    if not posts_log.is_file():
        return []
    return [json.loads(line) for line in posts_log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _thread_texts(posts_log: Path, thread_ts: str) -> list[str]:
    return [p["text"] for p in _read_posts(posts_log) if p.get("thread_ts") == thread_ts]


def _prepare_slack(slack_root: Path, projects_toml: str):
    s_home, _unused, s_cfg, s_fake = _setup_workspace(slack_root)
    site = s_fake / "sitecustomize.py"
    site.write_text(site.read_text(encoding="utf-8") + _SITE_EXT, encoding="utf-8")
    toml_path = s_cfg / "forge" / "slack.toml"
    base = toml_path.read_text(encoding="utf-8").split("[projects.", 1)[0]
    toml_path.write_text(
        "people_confirmed = true\n" + base + projects_toml + '\n[people]\nteammate = "U3"\n',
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


def _wait_processed(processed_log: Path, *event_ids: str) -> None:
    _wait_until(
        lambda: processed_log.is_file() and all(
            f"env-{eid}" in processed_log.read_text(encoding="utf-8") for eid in event_ids
        ),
        timeout=8.0,
        message=f"timed out waiting for Slack events {event_ids}",
    )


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


def test_1_owner_slack_approve_records_and_pushes_outside_git_checkout(repo, monkeypatch):
    setup(repo, keys=("SHOP",))
    ready(repo, "SHOP")
    bare = Path(repo.git("remote", "get-url", "origin"))
    repo.git("push", "-q", "origin", "story/SHOP")
    shop_code = _story_code(repo, "SHOP")
    head_before = repo.git("rev-parse", "story/SHOP")
    wrong_code = "deadbe" if shop_code != "deadbe" else "cafeba"
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_RUNNER", "FORGE_WORKER"):
        monkeypatch.delenv(var, raising=False)

    now_epoch = int(datetime.now(timezone.utc).timestamp())
    tmp_dir = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="sa-", dir=tmp_dir) as temporary:
        slack_root = Path(temporary)
        projects = f'[projects.{json.dumps(str(repo.path.resolve()))}]\nchannel = "C1"\nsessions = ["main"]\n'
        s_home, s_cfg, s_fake, outside = _prepare_slack(slack_root, projects)
        posts_log = slack_root / "posts.log"
        processed_log = slack_root / "processed.log"
        proc, ch_env, threads = _start_outside_listener(
            slack_root, s_home, outside, s_cfg, s_fake, posts_log, processed_log, now_epoch,
        )
        ch_procs: list = []
        ch_readers: list = []
        try:
            _, inbox_q, _ = _open_channel(repo.path, ch_env, "main", ch_procs, ch_readers)
            ts_bot = f"{now_epoch + 1}.000101"
            ts_mate = f"{now_epoch + 2}.000102"
            ts_bcast = f"{now_epoch + 3}.000103"
            ts_stale = f"{now_epoch - 1200}.000104"
            ts_wrong = f"{now_epoch + 4}.000105"
            ts_prose = f"{now_epoch + 5}.000106"
            # Routable listed-bot, addressed listed-teammate, and owner broadcast deliveries all
            # reach deliver_routed_message and must be rejected by the approval guard itself.
            _send_event(
                proc, "101",
                text=f"<@U1> main:\nFrom U1 helper\n[ask] approve SHOP {shop_code}",
                ts=ts_bot, user="U1", bot_id="B1", subtype="bot_message",
            )
            _send_event(proc, "102", text=f"<@U1> main: approve SHOP {shop_code}", ts=ts_mate, user="U3")
            _send_event(proc, "103", text=f"forge-all approve SHOP {shop_code}", ts=ts_bcast, user="U1")
            _send_event(proc, "104", text=f"approve SHOP {shop_code}", ts=ts_stale, user="U1")
            _send_event(proc, "105", text=f"approve SHOP {wrong_code}", ts=ts_wrong, user="U1")
            _send_event(proc, "106", text="approve the plan please", ts=ts_prose, user="U1")
            _wait_processed(processed_log, "101", "102", "103", "104", "105", "106")
            delivered_meta: dict[str, dict] = {}
            while len(delivered_meta) < 5:
                note = inbox_q.get(timeout=5)
                meta = (note.get("params") or {}).get("meta") or {}
                if meta.get("ts"):
                    delivered_meta[meta["ts"]] = meta
            for routed_ts in (ts_bot, ts_mate, ts_bcast):
                assert routed_ts in delivered_meta, (routed_ts, delivered_meta)
                assert "approval" not in delivered_meta[routed_ts], delivered_meta[routed_ts]
            assert repo.git("rev-parse", "story/SHOP") == head_before
            for ignored in (ts_bot, ts_mate, ts_bcast, ts_prose):
                assert _thread_texts(posts_log, ignored) == [], ignored
            assert any("stale" in t.lower() for t in _thread_texts(posts_log, ts_stale))
            assert any("matches no story doc" in t.lower() for t in _thread_texts(posts_log, ts_wrong))

            # Bare command in an unambiguous single-project channel (default addressed mode).
            live_ts = f"{now_epoch + 6}.000107"
            _send_event(proc, "107", text=f"approve SHOP {shop_code}", ts=live_ts, user="U1")
            _wait_processed(processed_log, "107")
            head_after = repo.git("rev-parse", "story/SHOP")
            assert head_after != head_before
            origin_head = subprocess.run(
                ["git", "--git-dir", str(bare), "rev-parse", "story/SHOP"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            assert origin_head == head_after
            assert "Next: forge task start SHOP/SAVE" in repo.forge("next").stdout
            assert any("recorded and pushed the approval" in t for t in _thread_texts(posts_log, live_ts))

            # In-process live replay by event_id (new ts) and by ts (new event_id) are silently
            # deduplicated by record_event_once: no duplicate reply, branch unchanged.
            replay_id_ts = f"{now_epoch + 7}.000108"
            _send_event(proc, "107", text=f"approve SHOP {shop_code}", ts=replay_id_ts, user="U1")
            _send_event(proc, "109", text=f"approve SHOP {shop_code}", ts=live_ts, user="U1")
            _wait_processed(processed_log, "109")
            assert repo.git("rev-parse", "story/SHOP") == head_after
            assert _thread_texts(posts_log, replay_id_ts) == []
            assert not any("replay" in t.lower() for t in _thread_texts(posts_log, live_ts))

            # Across a listener restart, approval.py's persistent event_id marker rejects replay
            # and posts the refusal in the Slack thread.
            _stop_channels(ch_procs, ch_readers)
            ch_procs.clear()
            ch_readers.clear()
            _stop_listener(proc, threads)
            proc, ch_env, threads = _start_outside_listener(
                slack_root, s_home, outside, s_cfg, s_fake, posts_log, processed_log, now_epoch,
            )
            _open_channel(repo.path, ch_env, "main", ch_procs, ch_readers)
            replay_restart_ts = f"{now_epoch + 8}.000110"
            _send_event(proc, "107", text=f"approve SHOP {shop_code}", ts=replay_restart_ts, user="U1")
            _wait_processed(processed_log, "107")
            _wait_until(
                lambda: any("replay" in t.lower() for t in _thread_texts(posts_log, replay_restart_ts)),
                timeout=8.0,
                message="expected persistent replay refusal in Slack thread after restart",
            )
            assert repo.git("rev-parse", "story/SHOP") == head_after
        finally:
            _stop_channels(ch_procs, ch_readers)
            _stop_listener(proc, threads)


def test_2_owner_slack_approve_rejects_history_and_ineligible_plan(repo, monkeypatch):
    setup(repo, keys=("SHOP",))
    shop_folder = ready(repo, "SHOP")
    old_code = _story_code(repo, "SHOP")
    head_before = repo.git("rev-parse", "story/SHOP")
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_RUNNER", "FORGE_WORKER"):
        monkeypatch.delenv(var, raising=False)

    now_epoch = int(datetime.now(timezone.utc).timestamp())
    hist_ts = f"{now_epoch - 1}.000001"
    tmp_dir = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="sh-", dir=tmp_dir) as temporary:
        slack_root = Path(temporary)
        projects = f'[projects.{json.dumps(str(repo.path.resolve()))}]\nchannel = "C1"\nsessions = ["main"]\n'
        s_home, s_cfg, s_fake, outside = _prepare_slack(slack_root, projects)
        posts_log = slack_root / "posts.log"
        processed_log = slack_root / "processed.log"
        cursor_path = s_cfg / "forge" / "slack" / "cursor-U1.json"
        cursor_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(cursor_path.parent, 0o700)
        cursor_path.write_text(json.dumps({"C1": f"{now_epoch - 2}.000001"}), encoding="utf-8")
        os.chmod(cursor_path, 0o600)
        history_file = slack_root / "history.json"
        history_file.write_text(
            json.dumps([{
                "type": "message", "channel": "C1", "user": "U1",
                "text": f"approve SHOP {old_code}", "ts": hist_ts,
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
            _wait_until(
                lambda: any("history catch-up" in t.lower() for t in _thread_texts(posts_log, hist_ts)),
                timeout=8.0,
                message="expected history catch-up approval rejection in Slack thread",
            )
            # Edit plan after cold read and send its MATCHING current digest so only cold-read gate rejects.
            edited_doc = DOC.replace("can save a basket", "can save two baskets")
            (shop_folder / "plans" / "SHOP.md").write_text(edited_doc, encoding="utf-8")
            edited_code = _doc_digest(edited_doc)
            assert edited_code != old_code
            ts_edited = f"{now_epoch + 1}.000201"
            ts_old = f"{now_epoch + 2}.000202"
            _send_event(proc, "201", text=f"approve SHOP {edited_code}", ts=ts_edited, user="U1")
            _send_event(proc, "202", text=f"approve SHOP {old_code}", ts=ts_old, user="U1")
            _wait_processed(processed_log, "201", "202")
            assert repo.git("rev-parse", "story/SHOP") == head_before
            assert any("changed after its last round of cold read" in t.lower()
                       for t in _thread_texts(posts_log, ts_edited))
            assert any("matches no story doc" in t.lower() for t in _thread_texts(posts_log, ts_old))
        finally:
            _stop_channels(ch_procs, ch_readers)
            _stop_listener(proc, threads)


def test_3_owner_slack_approve_shared_channel_and_no_origin_remote(repo, tmp_path, monkeypatch):
    setup(repo, keys=("SHOP", "WISH"))
    ready(repo, "SHOP")
    ready(repo, "WISH", DOC.replace("save a basket", "keep a wish list"))
    shop_code = _story_code(repo, "SHOP")
    wish_code = _story_code(repo, "WISH")
    # Clone into a second registered project with the same SHOP digest and WISH story.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(repo.path), str(other)], check=True)
    for branch in ("story/SHOP", "story/WISH"):
        wt = tmp_path / f"other-{branch.split('/')[1]}"
        subprocess.run(["git", "-C", str(other), "worktree", "add", "-q", "-b", branch,
                        str(wt), f"origin/{branch}"], check=True)
    other_shop_before = subprocess.run(
        ["git", "-C", str(other), "rev-parse", "story/SHOP"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    other_wish_before = subprocess.run(
        ["git", "-C", str(other), "rev-parse", "story/WISH"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    # Remove WISH and origin from proj_a so proj_a proves wrong-repo rejection and local-only push warning.
    wt_wish_a = tmp_path / "wish-wt-remove"
    wish_wt = subprocess.run(
        ["git", "-C", str(repo.path), "worktree", "list", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout
    for block in wish_wt.strip().split("\n\n"):
        if "branch refs/heads/story/WISH" in block:
            wt_wish_a = Path(block.splitlines()[0].split(" ", 1)[1])
            repo.git("worktree", "remove", "-f", str(wt_wish_a))
    repo.git("branch", "-D", "story/WISH")
    repo.git("remote", "remove", "origin")
    a_shop_before = repo.git("rev-parse", "story/SHOP")
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE", "CODEX_THREAD_ID", "FORGE_RUNNER", "FORGE_WORKER"):
        monkeypatch.delenv(var, raising=False)

    now_epoch = int(datetime.now(timezone.utc).timestamp())
    tmp_dir = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="sm-", dir=tmp_dir) as temporary:
        slack_root = Path(temporary)
        projects = (
            f'[projects.{json.dumps(str(repo.path.resolve()))}]\n'
            f'channel = "C1"\nalias = "proj-a"\nsessions = ["main_a"]\nmain = true\n\n'
            f'[projects.{json.dumps(str(other.resolve()))}]\n'
            f'channel = "C1"\nalias = "proj-b"\nsessions = ["main_b"]\nmain = false\ndeliver = "all"\n'
        )
        s_home, s_cfg, s_fake, outside = _prepare_slack(slack_root, projects)
        posts_log = slack_root / "posts.log"
        processed_log = slack_root / "processed.log"
        proc, ch_env, threads = _start_outside_listener(
            slack_root, s_home, outside, s_cfg, s_fake, posts_log, processed_log, now_epoch,
        )
        ch_procs: list = []
        ch_readers: list = []
        try:
            _open_channel(repo.path, ch_env, "main_a", ch_procs, ch_readers)
            _open_channel(other, ch_env, "main_b", ch_procs, ch_readers)
            # 1. Bare command on a shared channel with deliver="all" on proj_b must NOT approve proj_b.
            ts_bare_shared = f"{now_epoch + 1}.000301"
            _send_event(proc, "301", text=f"approve WISH {wish_code}", ts=ts_bare_shared, user="U1")
            # 2. Addressed command to proj_a with proj_b's valid WISH key+digest rejects on proj_a.
            ts_wrong_repo = f"{now_epoch + 2}.000302"
            _send_event(proc, "302", text=f"<@U1> main_a: approve WISH {wish_code}", ts=ts_wrong_repo, user="U1")
            # 3. Tracked thread on proj_a: reply approves proj_a (local-only, no origin) while
            #    proj_b's passive channel_all copy leaves proj_b's matching SHOP untouched.
            thread_a = f"{now_epoch + 3}.000303"
            _send_event(proc, "303", text="<@U1> main_a: checking SHOP", ts=thread_a, user="U1")
            _wait_processed(processed_log, "301", "302", "303")
            _send_event(proc, "304", text=f"approve SHOP {shop_code}",
                        ts=f"{now_epoch + 4}.000304", thread_ts=thread_a, user="U1")
            _wait_processed(processed_log, "304")
            assert _thread_texts(posts_log, ts_bare_shared) == []
            assert any("matches no story doc" in t.lower() for t in _thread_texts(posts_log, ts_wrong_repo))
            a_replies = _thread_texts(posts_log, thread_a)
            assert any("locally, but could not push story/SHOP to origin" in t for t in a_replies), a_replies
            assert not any("recorded and pushed" in t for t in a_replies), a_replies
            assert repo.git("rev-parse", "story/SHOP") != a_shop_before
            assert subprocess.run(
                ["git", "-C", str(other), "rev-parse", "story/SHOP"], check=True, capture_output=True, text=True,
            ).stdout.strip() == other_shop_before
            assert subprocess.run(
                ["git", "-C", str(other), "rev-parse", "story/WISH"], check=True, capture_output=True, text=True,
            ).stdout.strip() == other_wish_before
        finally:
            _stop_channels(ch_procs, ch_readers)
            _stop_listener(proc, threads)
