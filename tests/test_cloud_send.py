"""After forge-cloud connect, Forge reports work in progress for repositories Cloud holds, and no others.

The real commands run against a small fake Cloud. Rows are sent by the sender in the foreground
(forge hook cloud-flush), so no test waits on a detached process.
"""
import ast
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from cloud_fake import cloud, cloud_files, connect, forge_cloud, github_origin, record  # noqa: F401
from conftest import ROOT
from test_close import env  # noqa: F401 (pytest fixture)

STORY = "CLOUD-SEND"
MARK = "zq7marker"
ENDED = "The Symphony Cloud connection has ended. Next: forge-cloud connect"

# Section 5 of the contract, kept here apart from the code it checks: every key a row may carry.
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HEX32 = re.compile(r"[0-9a-f]{32}")


def _uuid(value):
    return isinstance(value, str) and UUID.fullmatch(value)


def _time(value):
    return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None


def _whole(low, high):
    return lambda value: type(value) is int and low <= value <= high


def _one_of(*values):
    return lambda value: value in values


def _name(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", value)


def _model(value):
    return (isinstance(value, str) and len(value) <= 64 and ".." not in value and re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:-]*(/[A-Za-z0-9][A-Za-z0-9._:-]*)?", value))


RUN_KIND = _one_of("worker", "work", "read", "review", "test", "ci", "forge", "other")
OUTCOME = _one_of("completed", "failed", "interrupted", "cancelled", "clean", "blocked", "passed",
                  "rerun", "unknown", "other")
TOKENS = {key: _whole(0, 100_000_000_000) for key in ("input_tokens", "cached_input_tokens", "output_tokens")}
ENVELOPE = ({"id": _uuid, "at": _time, "item": lambda v: isinstance(v, str) and HEX32.fullmatch(v),
             "story": lambda v: v is None or HEX32.fullmatch(v), "kind": _one_of("story", "task", "fix")},
            {"round": _whole(1, 1_000_000)})
TYPES = {  # type: (required keys, optional keys)
    "lane": ({"lane_id": _uuid, "phase": _one_of("joined", "waiting", "admitted", "left"),
              "lane": _one_of("agents", "tests"), "run_kind": RUN_KIND},
             {"wait_reason": _one_of("memory_low", "load_high", "test_line_full", "test_places_full",
                                     "worker_places_full", "other")}),
    "run": ({"run_id": _uuid, "phase": _one_of("start", "end"), "run_kind": RUN_KIND},
            {"family": _name, "model": _model, "effort": _name, "outcome": OUTCOME, **TOKENS}),
    "beat": ({"run_id": _uuid}, {"model": _model, **TOKENS, "done": _whole(0, 1_000_000),
                                 "total": _whole(0, 1_000_000)}),
    "phase": ({"phase": _one_of("building", "fixing_findings")}, {}),
    "review": ({"outcome": _one_of("clean", "blocked", "failed"), "findings": _whole(0, 1_000_000)},
               {"review_round": _whole(1, 1_000_000)}),
    "pr": ({"number": _whole(1, 2_147_483_647)}, {}),
    "wait": ({"phase": _one_of("start", "end"), "wait_kind": _one_of("owner", "dependency")},
             {"wait_id": _uuid, "reason": _one_of("merge", "review_loop", "size", "stuck", "merge_conflict",
                                                  "approval", "question", "dependency", "other")}),
    "finished": ({}, {}),
}


def assert_in_contract(row):
    required = {**ENVELOPE[0], **TYPES[row["type"]][0]}
    allowed = {**required, **ENVELOPE[1], **TYPES[row["type"]][1]}
    assert set(required) <= set(row) - {"type"} <= set(allowed), row
    for key, value in row.items():
        assert key == "type" or allowed[key](value), (key, row)


def event(name, order, item="tidy-readme", **fields):
    return {"id": f"00000000-0000-4000-8000-{order:012d}", "item": item, "event": name,
            "at": datetime.now(UTC).isoformat(), "round": 1, **fields}


def flush(repo):
    done = repo.forge("hook", "cloud-flush")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", ""), done
    return done


def batches(cloud):
    return [request["body"] for request in cloud.seen("POST", "/api/forge/events")]


def flush_state(repo):
    return json.loads((repo.path / ".git" / "forge" / "cloud-flush.json").read_text("utf-8"))


def waiting(repo):
    return [name for name in cloud_files(repo) if name.startswith(("cloud-spool-", "cloud-sending-"))]


def test_4_a_machine_that_is_not_connected_sends_and_writes_nothing(env, cloud):
    github_origin(env.repo)
    item, _ = env.start_fix()
    assert env.close(item).returncode == 0
    assert cloud_files(env.repo) == [] and cloud.requests == []
    flush(env.repo)
    assert cloud_files(env.repo) == [] and cloud.requests == []


def test_5_a_connected_checkout_reports_its_run_once(env, cloud, tmp_path):
    repo = env.repo
    github_origin(repo)
    connect(repo, cloud, "acme/billing", "acme/shop")
    token = json.loads((tmp_path / "config" / "forge" / "cloud.json").read_text("utf-8"))["token"]
    item, _ = env.start_fix()
    closed = env.close(item)
    assert closed.returncode == 0, closed.stderr
    assert "Symphony Cloud" not in closed.stderr + closed.stdout
    assert cloud.seen("POST", "/api/forge/events") == [], "a run only writes to a local file"
    # What the person is shown is exactly what leaves.
    shown = [json.loads(line) for line in forge_cloud(repo, "show", "--tail", "500").stdout.splitlines()]
    flush(repo)

    sent = cloud.seen("POST", "/api/forge/events")
    assert sent and all(request["headers"]["authorization"] == f"Bearer {token}" for request in sent)
    assert all(request["headers"]["user-agent"].startswith("symphony-forge/") for request in sent)
    for body in batches(cloud):
        assert set(body) == {"v", "repo_id", "forge_version", "sent_at", "events"}
        assert body["v"] == 1 and body["repo_id"] == cloud.repo_id("acme/shop")
        assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+-]{0,16}", body["forge_version"])
    assert cloud.events == shown
    for row in cloud.events:
        assert_in_contract(row)
    assert {"run", "lane", "review", "pr", "wait"} <= {row["type"] for row in cloud.events}
    assert [row["number"] for row in cloud.events if row["type"] == "pr"] == [7]
    history = [json.loads(line) for line in
               (repo.path / ".git" / "forge" / "events.jsonl").read_text("utf-8").splitlines()]
    ended = [row["run_id"] for row in cloud.events if row["type"] == "run" and row["phase"] == "end"]
    assert sorted(ended) == sorted(e["run_id"] for e in history if e["event"] == "run end")
    assert len(set(ended)) == len(ended) > 0, "each run end is sent once"

    # Delivered rows are gone from this machine, and another sender run sends nothing again.
    assert waiting(repo) == []
    flush(repo)
    assert len(cloud.seen("POST", "/api/forge/events")) == len(sent)
    assert "Last sent 0 minutes ago. 0 rows wait to be sent." in forge_cloud(repo, "status").stdout


@pytest.mark.platform
def test_6_no_free_text_path_prompt_or_email_can_leave(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    run, lane = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-0000000000aa"
    secret = {"checkout": f"/Users/{MARK}/code/shop", "command": f"claude --prompt 'fix {MARK}'",
              "chat": f"chat-{MARK}", "thread_id": f"thr-{MARK}", "starter": f"{MARK}@example.com",
              "commit": f"{MARK}c0ffee", "note": f"Customer said {MARK}"}
    record(
        repo,
        event("run start", 1, kind="worker", family="claude", effort="high",
              model=f"src/{MARK}/payments/keys.py", process={"pid": os.getpid(), "started": MARK}, **secret),
        {"event": "progress", "item": "tidy-readme", "run_id": run,
         "fields": {"step": f"Editing src/{MARK}.py", "input_tokens": 1200, "done": 1, "total": 3,
                    "model": f"../{MARK}"}},
        event("lane joined", 2, lane_id=lane, kind="work", lane="agents", title=f"Plan {MARK}", **secret),
        event("lane waiting", 3, lane_id=lane, kind="work", wait_reason=f"this laptop: {MARK}"),
        event("lane admitted", 4, lane_id=lane, kind="work", wait_reason="memory_low"),
        event("work phase", 5, phase="building", lane_id=lane, prompt=f"Do {MARK}"),
        event("worker question", 6, question=f"Should {MARK} ship?"),
        event("owner wait start", 7, reason=f"because {MARK}", question=f"Is {MARK} fine?", **secret),
        event("owner wait end", 8, wait_id="00000000-0000-4000-8000-000000000007", answer=f"Yes, {MARK}"),
        event("review result", 9, review_round=2, outcome="blocked", **secret, findings=[
            {"title": f"P1 {MARK} leaks", "file": f"src/{MARK}/keys.py", "reason": f"{MARK} is exposed"}]),
        event("dependency wait start", 10, item="SHOP/T2", wait_id="00000000-0000-4000-8000-0000000000bb",
              dependency=f"SHOP/{MARK.upper()}", blocker=f"waits for {MARK}", phase=f"phase {MARK}"),
        event("pull request published", 11, number=7, repo="acme/shop", title=f"Fix {MARK}", url=f"https://x/{MARK}"),
        event("run end", 12, kind="worker", run_id=run, family="claude", model=f"a/b/{MARK}",
              outcome=f"failed: {MARK}", reason=f"Traceback in {MARK}.py", output_tokens=40),
        event("item finished", 13, outcome=f"Shipped {MARK}"),
        event("item finished", 14, item=f"{MARK}-fix"),          # the item name itself
        event("usage attempt", 15, starter=f"{MARK}@example.com"),  # not in the allow-list
        event("CI result", 16, reason=f"job {MARK} failed"),
        event("work phase", 17, item=f"Not an item {MARK}", phase="building"),
    )
    preview = forge_cloud(repo, "show", "--preview", "--tail", "100").stdout
    on_disk = "".join(path.read_text("utf-8") for path in (repo.path / ".git" / "forge").glob("cloud-*"))
    flush(repo)
    sent = json.dumps([[request["path"], request["headers"], request["body"]] for request in cloud.requests])
    for text in (preview, on_disk, sent):
        assert MARK not in text.lower()
    assert "@" not in json.dumps(batches(cloud)) and "/" not in json.dumps([
        {key: value for key, value in row.items() if key != "at"} for row in cloud.events])

    # The rows themselves still arrived, each inside the contract, with the bad values left out.
    for row in cloud.events:
        assert_in_contract(row)
    by_type = {}
    for row in cloud.events:
        by_type.setdefault(row["type"], []).append(row)
    assert {kind: len(rows) for kind, rows in by_type.items()} == {
        "run": 2, "beat": 1, "lane": 3, "phase": 1, "wait": 4, "review": 1, "pr": 1, "finished": 2}
    start, end = by_type["run"]
    assert "model" not in start and "model" not in end and "model" not in by_type["beat"][0]
    assert (start["family"], start["effort"], end["outcome"], end["output_tokens"]) == ("claude", "high", "other", 40)
    assert by_type["beat"][0]["input_tokens"] == 1200 and by_type["beat"][0]["done"] == 1
    assert [row.get("wait_reason") for row in by_type["lane"]] == [None, "other", "memory_low"]
    assert [row.get("reason") for row in by_type["wait"]] == ["question", "other", None, "dependency"]
    assert by_type["review"][0] == {**by_type["review"][0], "review_round": 2, "outcome": "blocked", "findings": 1}


def test_7_a_repository_cloud_does_not_hold_sends_nothing(repo, cloud, tmp_path):
    github_origin(repo, "acme/secret-project")
    connect(repo, cloud, "acme/shop")
    # A checkout nobody has matched yet keeps its first rows on disk until a sender has looked.
    (repo.path / ".git" / "forge" / "cloud-repo.json").unlink()
    record(repo, event("work phase", 1, phase="building"), event("item finished", 2))
    assert waiting(repo)
    seen = len(cloud.requests)
    flush(repo)
    assert waiting(repo) == []
    assert [(request["method"], request["path"]) for request in cloud.requests[seen:]] == [("GET", "/api/forge/repos")]
    # Once matched as not held, nothing is written at all, and no name crossed the wire.
    record(repo, event("work phase", 3, phase="fixing_findings"))
    flush(repo)
    assert waiting(repo) == [] and not cloud.seen("POST", "/api/forge/events")
    assert "secret-project" not in json.dumps(cloud.requests)

    # An hour on it is looked at again, against the list another checkout fetched in the meantime.
    binding = repo.path / ".git" / "forge" / "cloud-repo.json"
    saved = json.loads(binding.read_text("utf-8"))
    hour_ago = (datetime.now(UTC) - timedelta(hours=1, minutes=1)).isoformat()
    binding.write_text(json.dumps({**saved, "checked_at": hour_ago, "recheck_at": hour_ago}), "utf-8")
    seen = len(cloud.requests)
    flush(repo)
    assert len(cloud.requests) == seen and json.loads(binding.read_text("utf-8"))["checked_at"] > hour_ago
    # With no newer list it asks Cloud, and a repository added since starts to report.
    cloud.names = ["acme/shop", "acme/secret-project"]
    listed = tmp_path / "config" / "forge" / "cloud-repos.json"
    listed.write_text(json.dumps({**json.loads(listed.read_text("utf-8")), "fetched_at": hour_ago}), "utf-8")
    binding.write_text(json.dumps({**saved, "checked_at": hour_ago, "recheck_at": hour_ago}), "utf-8")
    flush(repo)
    assert [(request["method"], request["path"]) for request in cloud.requests[seen:]] == [("GET", "/api/forge/repos")]
    assert json.loads(binding.read_text("utf-8"))["state"] == "tracked"


def test_8_a_checkout_is_matched_by_its_origin_remote_only(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")

    def line():
        return forge_cloud(repo, "status").stdout.splitlines()[1]

    assert line() == "This repository reports to Symphony Cloud as acme/shop."
    repo.git("remote", "set-url", "origin", "git@github.com:Acme/Shop.git")
    assert line() == "This repository reports to Symphony Cloud as acme/shop."
    # A fork: only origin is read, though upstream is in the list.
    repo.git("remote", "add", "upstream", "https://github.com/acme/shop.git")
    repo.git("remote", "set-url", "origin", "https://github.com/someone/shop.git")
    assert line() == "This repository does not report: Symphony Cloud does not hold it."
    repo.git("remote", "set-url", "origin", "https://gitlab.com/acme/shop.git")
    assert line() == "This repository does not report: its origin remote is not on github.com."
    # A release older than the first one that reports runs its commands without the hook.
    repo.git("remote", "set-url", "origin", "https://github.com/acme/shop.git")
    repo.write("forge.toml", 'version = "v1.2.0"\n')
    assert re.fullmatch(r"This repository does not report: forge\.toml pins a Forge release older than "
                        r"\d+\.\d+\.\d+\.", line())
    record(repo, event("work phase", 1, phase="building"))
    assert waiting(repo) == []
    repo.git("remote", "remove", "origin")
    assert line() == "This repository does not report: it has no origin remote."
    assert not cloud.seen("POST", "/api/forge/events")


@pytest.mark.platform
def test_9_a_slow_cloud_never_slows_a_run(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    cloud.answer("POST /api/forge/events", {"sleep": 8})
    began = time.monotonic()
    record(repo, event("work phase", 1, phase="building"))
    assert time.monotonic() - began < 5, "recording an event never waits on Cloud"
    if os.name == "posix":
        # While another process holds the spool's lock, recording drops the row and moves on.
        import fcntl

        folder = repo.path / ".git" / "forge"
        with (folder / "cloud-spool.lock").open("ab") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            began = time.monotonic()
            record(repo, event("work phase", 2, phase="fixing_findings"))
            assert time.monotonic() - began < 5
        # While a sender is alive, steady work starts no second one.
        (folder / "cloud-flush.json").unlink()
        with (folder / "cloud-flush.lock").open("ab") as alive:
            fcntl.flock(alive, fcntl.LOCK_EX)
            record(repo, event("usage attempt", 3))
        assert not (folder / "cloud-flush.json").exists()
    began = time.monotonic()
    flush(repo)
    assert 4 < time.monotonic() - began < 8, "the sender gives up at its five-second timeout"
    kept = (repo.path / ".git" / "forge" / waiting(repo)[0]).read_text("utf-8").splitlines()
    assert [json.loads(line)["phase"] for line in kept] == ["building"]
    assert waiting(repo)[0].startswith("cloud-sending-") and flush_state(repo)["fail_count"] == 1


def test_10_rows_wait_while_cloud_is_down_and_arrive_when_it_returns(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    cloud.stop()
    record(repo, event("work phase", 1, phase="building"), event("item finished", 2))
    flush(repo)
    assert len(waiting(repo)) == 1 and cloud.events == []
    first = flush_state(repo)
    assert first["fail_count"] == 1
    wait = datetime.fromisoformat(first["next_try_at"]) - datetime.now(UTC)
    assert timedelta(seconds=20) < wait <= timedelta(seconds=30)
    flush(repo)
    assert flush_state(repo)["fail_count"] == 2  # the wait doubles: 30 seconds, then 60

    cloud.start()
    record(repo, event("work phase", 3, phase="fixing_findings"))
    flush(repo)
    assert [row["id"][-1] for row in cloud.events] == ["1", "2", "3"], "every row arrives, once, in order"
    assert waiting(repo) == [] and flush_state(repo)["fail_count"] == 0

    # Cloud answered the sign-in but not the list: the checkout is not matched yet, so its rows wait.
    unknown = {"status": 503, "body": {"error": "github_unavailable"}}
    cloud.polls = 0
    cloud.answer("GET /api/forge/repos", unknown, unknown)
    assert "Symphony Cloud could not check your repositories just now." in connect(repo, cloud, "acme/shop").stdout
    record(repo, event("item finished", 4))
    flush(repo)
    assert len(waiting(repo)) == 1 and flush_state(repo)["fail_count"] == 1
    flush(repo)
    assert cloud.events[-1]["id"][-1] == "4" and waiting(repo) == []


def test_11_a_lost_answer_sends_the_same_rows_again(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    record(repo, event("work phase", 1, phase="building"), event("item finished", 2))
    cloud.answer("POST /api/forge/events", {"drop": True})
    flush(repo)
    assert len(waiting(repo)) == 1
    flush(repo)
    first, second = batches(cloud)
    assert first["events"] == second["events"] and len(first["events"]) == 2
    assert waiting(repo) == []


def test_12_a_full_spool_and_a_batch_cloud_cannot_store_do_not_pile_up(repo, cloud, tmp_path):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    token_id = json.loads((tmp_path / "config" / "forge" / "cloud.json").read_text("utf-8"))["token_id"]
    spool = repo.path / ".git" / "forge" / f"cloud-spool-{token_id[:8]}.jsonl"
    spool.write_bytes(b"\n" * (2 * 1024 * 1024))
    record(repo, event("work phase", 1, phase="building"))
    assert spool.stat().st_size == 2 * 1024 * 1024, "at the cap, newer rows are dropped"
    assert forge_cloud(repo, "status").stdout.splitlines()[2].endswith(
        "0 rows wait to be sent. The spool is full, so new rows are being dropped.")
    spool.unlink()

    record(repo, event("work phase", 2, phase="building"))
    for _ in range(4):
        cloud.answer("POST /api/forge/events", {"status": 500, "body": {"error": "server_error"}})
        flush(repo)
    assert len(waiting(repo)) == 1 and flush_state(repo)["head_fails"] == 4
    record(repo, event("item finished", 3))
    cloud.answer("POST /api/forge/events", {"status": 500, "body": {"error": "server_error"}})
    flush(repo)
    # The fifth refusal drops that batch, and the rows behind it go through.
    assert [row["id"][-1] for row in cloud.events] == ["3"] and waiting(repo) == []
    assert len(batches(cloud)) == 6


def test_13_a_revoked_token_stops_everything_and_tells_the_person_in_two_places(env, cloud, tmp_path):
    repo = env.repo
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    config = tmp_path / "config" / "forge"
    before = (config / "cloud.json").read_bytes()
    cloud.revoked.add(json.loads(before)["token"])
    record(repo, event("work phase", 1, phase="building"))
    flush(repo)
    assert (config / "cloud-needs-connect").exists()
    assert (config / "cloud.json").read_bytes() == before, "no background process rewrites the token file"

    seen, kept = len(cloud.requests), waiting(repo)
    record(repo, event("item finished", 2))
    flush(repo)
    listed = repo.forge("lanes")
    assert len(cloud.requests) == seen and waiting(repo) == kept, "nothing more is spooled or sent"
    assert "Symphony" not in listed.stderr + listed.stdout
    assert forge_cloud(repo, "status").stdout == ENDED + "\n"
    doctor = repo.forge("doctor")
    assert f"- Note: {ENDED}\n" in doctor.stdout and "Symphony" not in doctor.stderr
    assert len(cloud.requests) == seen

    # Connecting again is the way back, and it tells Forge at once.
    cloud.polls = 0
    connect(repo, cloud, "acme/shop")
    assert not (config / "cloud-needs-connect").exists()
    assert ENDED not in forge_cloud(repo, "status").stdout + repo.forge("doctor").stdout


def test_14_a_refused_repository_is_checked_once_and_its_rows_deleted(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    record(repo, event("work phase", 1, phase="building"))
    cloud.names = ["acme/other"]  # the person lost access, or the workspace turned live work off
    seen = len(cloud.requests)
    flush(repo)
    assert [(request["method"], request["path"]) for request in cloud.requests[seen:]] == [
        ("POST", "/api/forge/events"), ("GET", "/api/forge/repos")]
    assert waiting(repo) == [] and cloud.events == []
    assert "This repository does not report: Symphony Cloud does not hold it." in forge_cloud(repo, "status").stdout


def test_16_status_says_what_this_machine_and_repository_do(repo, cloud, tmp_path):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    record(repo, event("work phase", 1, phase="building"))
    shown = forge_cloud(repo, "status").stdout.splitlines()
    assert re.fullmatch(rf"Connected to {re.escape(cloud.url)} as @ravi since \d{{1,2}} [A-Z][a-z]{{2}} \d{{4}}\. "
                        r"Machine name: [A-Za-z0-9][A-Za-z0-9 ._-]*\.", shown[0])
    assert shown[1:] == ["This repository reports to Symphony Cloud as acme/shop.",
                         "Nothing sent yet. 1 row waits to be sent.",
                         "This connection lasts until 30 Dec 2027."]
    # Outside a repository there is no repository line.
    outside = forge_cloud(repo, "status", cwd=tmp_path).stdout.splitlines()
    assert len(outside) == 2 and outside[1] == "This connection lasts until 30 Dec 2027."

    cloud.answer("GET /api/forge/repos", {"status": 503, "body": {"error": "github_unavailable"}},
                 {"status": 503, "body": {"error": "sign_in_required"}})
    unknown = forge_cloud(repo, "status").stdout.splitlines()
    # A list Cloud could not refresh keeps the last one, so the repository still reports.
    assert unknown[1] == "This repository reports to Symphony Cloud as acme/shop."
    assert unknown[-1] == "Symphony Cloud could not check your repositories just now."
    assert forge_cloud(repo, "status").stdout.splitlines()[-1] == (
        f"Sign in at {cloud.url} once so Symphony Cloud can check your repositories.")


def test_19_rows_from_an_earlier_sign_in_or_another_repository_never_leave(repo, cloud, tmp_path):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    folder = repo.path / ".git" / "forge"
    stale = folder / "cloud-spool-0badc0de.jsonl"
    stale.write_text(json.dumps({"id": "00000000-0000-4000-8000-000000000099", "type": "finished"}) + "\n", "utf-8")
    record(repo,
           event("pull request published", 1, number=11, repo="someone/fork"),  # gh opened it elsewhere
           event("pull request published", 2, number=12),                       # an older record: unknown
           event("pull request published", 3, number=13, repo="Acme/Shop"))
    # A spool edited on disk is checked again on the way out: no new key, and no row outside the contract.
    row = {"id": "00000000-0000-4000-8000-000000000004", "type": "finished", "at": datetime.now(UTC).isoformat(),
           "item": "0" * 32, "story": None, "kind": "fix"}
    spool, = (path for path in folder.glob("cloud-spool-*.jsonl") if path != stale)
    with spool.open("a", encoding="utf-8") as out:
        out.write(json.dumps({**row, "note": f"Customer said {MARK}"}) + "\n"
                  + json.dumps({**row, "item": f"src/{MARK}.py"}) + "\nnot json\n")
    flush(repo)
    assert not stale.exists()
    assert [(row["type"], row.get("number")) for row in cloud.events] == [("pr", 13), ("finished", None)]
    assert MARK not in json.dumps(batches(cloud)) and cloud.events[1] == row

    # A sender still alive from the earlier sign-in stops, and Cloud refusing it does not end the new one.
    record(repo, event("item finished", 5))
    sent = len(batches(cloud))
    cloud.answer("POST /api/forge/events", {"sleep": 3, "status": 401, "body": {"error": "invalid_token"}})
    earlier = subprocess.Popen([sys.executable, str(repo.bin / "forge"), "hook", "cloud-flush"], cwd=repo.path)
    try:
        deadline = time.monotonic() + 30
        while len(batches(cloud)) == sent and time.monotonic() < deadline:
            time.sleep(0.05)
        cloud.polls = 0
        connect(repo, cloud, "acme/shop")
    finally:
        assert earlier.wait(timeout=30) == 0
    assert not (tmp_path / "config" / "forge" / "cloud-needs-connect").exists()
    assert forge_cloud(repo, "status").stdout.startswith("Connected to ")
    flush(repo)
    assert len(cloud.events) == 2 and waiting(repo) == [], "the earlier sign-in's row is deleted unsent"


@pytest.mark.platform
def test_21_the_hook_is_hidden_follows_no_redirect_and_sees_a_later_connect(repo, cloud):
    assert "cloud-flush" not in repo.forge("--help").stdout
    # The state layer only appends to a file: no process, no socket, no higher layer.
    tree = ast.parse((ROOT / "src" / "forge" / "state" / "cloud_spool.py").read_text("utf-8"))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not {name for name in imported if name.split(".")[0] in ("subprocess", "socket", "urllib", "http")
                or name.startswith(("forge.workflows", "forge.adapters", "forge.git"))}

    # A process that started before the person connected begins to report by itself.
    github_origin(repo)
    early = subprocess.Popen([sys.executable, "-c", f"""
import json, sys
sys.path.insert(0, {str(ROOT / "src")!r})
from pathlib import Path
from forge.state import cloud_spool
from forge.workflows import event_log
cloud_spool.CHECK_SECONDS = 0.2  # thirty seconds, shortened for the test
for line in sys.stdin:
    event_log.append(Path.cwd(), json.loads(line))
    print("recorded", flush=True)
"""], cwd=repo.path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        early.stdin.write(json.dumps(event("work phase", 1, phase="building")) + "\n")
        early.stdin.flush()
        assert early.stdout.readline() == "recorded\n" and cloud_files(repo) == []
        connect(repo, cloud, "acme/shop")
        time.sleep(0.3)
        early.stdin.write(json.dumps(event("work phase", 2, phase="fixing_findings")) + "\n")
        early.stdin.flush()
        assert early.stdout.readline() == "recorded\n"
    finally:
        early.stdin.close()
        early.wait(timeout=30)
    assert len(waiting(repo)) == 1

    # A redirect is an error: the token never follows one to another address.
    cloud.answer("POST /api/forge/events", {"status": 302, "headers": {"Location": f"{cloud.url}/elsewhere"}})
    flush(repo)
    assert not [request for request in cloud.requests if request["path"] == "/elsewhere"]
    assert len(waiting(repo)) == 1 and flush_state(repo)["fail_count"] == 1
    flush(repo)
    assert [row["phase"] for row in cloud.events] == ["fixing_findings"]


@pytest.mark.parametrize("case", ["person", "worker", "backing-off"])
def test_22_only_a_persons_command_starts_the_sender_and_not_too_often(repo, cloud, monkeypatch, case):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    state = repo.path / ".git" / "forge" / "cloud-flush.json"
    if case == "worker":
        # A sandboxed worker may have no network. Its rows wait for the next sender.
        monkeypatch.setenv("FORGE_WORKER", "1")
    elif case == "backing-off":
        state.write_text(json.dumps({"fail_count": 3, "next_try_at": (
            datetime.now(UTC) + timedelta(minutes=2)).isoformat()}), "utf-8")
    record(repo, event("work phase", 1, phase="building"))
    assert len(waiting(repo)) == 1, "the row is spooled either way"
    started = json.loads(state.read_text("utf-8")).get("last_spawn_at") if state.exists() else None
    assert bool(started) == (case == "person")
    if case == "backing-off":
        # Once the wait is over, the next recorded event starts a sender again.
        monkeypatch.setenv("FORGE_NOW", (datetime.now(UTC) + timedelta(minutes=3)).isoformat())
        record(repo, event("item finished", 2))
        assert json.loads(state.read_text("utf-8"))["last_spawn_at"]


@pytest.mark.platform
def test_23_a_run_whose_process_died_is_reported_as_interrupted(repo, cloud):
    github_origin(repo)
    connect(repo, cloud, "acme/shop")
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    record(repo, event("run start", 1, kind="worker", family="claude",
                       process={"pid": gone.pid, "started": "UTC Wed Dec 30 09:00:00 2026"}))
    # Reading the history is what notices the dead process and writes its end.
    read = subprocess.run([sys.executable, "-c", f"""
import sys
sys.path.insert(0, {str(ROOT / "src")!r})
from pathlib import Path
from forge.workflows import event_log
print([row["outcome"] for row in event_log.read(Path.cwd()) if row["event"] == "run end"])
"""], cwd=repo.path, capture_output=True, text=True, timeout=60)
    assert read.returncode == 0 and read.stdout == "['interrupted']\n", read.stderr
    flush(repo)
    start, end = cloud.events
    assert (end["type"], end["phase"], end["outcome"], end["run_id"]) == ("run", "end", "interrupted", start["run_id"])
    assert_in_contract(end)
