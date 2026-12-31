"""A planned release is a named group of stories, kept in git. A repo that plans none sees no change."""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from conftest import ROOT
from test_board_counts import board, configure
from test_board_pace import SIX_PARTS, merged
from test_close import approve_story, env  # noqa: F401 (pytest fixture)
from test_close_keeps_reviews_for_unchanged_branch_diffs import client

STORY = "PLANNED-RELEASES"
FILE = "plans/releases/v1-6.json"
REMINDER = [
    "No release is planned for this repo, so all its work sits in Ongoing. Planning one falls to its GitHub "
    "admins, and you are one.",
    "Ask the owner for a release name and a target date, then run: "
    'forge roadmap release "<name>" --target <YYYY-MM-DD>']
NAME_RULE = ("A release name is 1 to 40 letters, digits, spaces, dots, hyphens, or underscores, and starts with a "
             "letter or digit. Ongoing is always there and cannot be planned, dated, or closed.")
ADMIN = ("api", "repos/{owner}/{repo}", "--jq", "[.fork, .permissions.admin]")


def item(key, **more):
    return {"key": key, "title": f"The {key} story", **more}


def lane(repo, *items):
    """A fix branch Forge started, over a default branch with these roadmap items."""
    repo.write("plans/roadmap.json", json.dumps({"items": list(items)}, indent=2) + "\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Plan so far")
    repo.git("push", "-q", "origin", "main")
    repo.git("checkout", "-q", "-b", "fix/plan-it")
    repo.write(".factory/fixes/plan-it.json", json.dumps({
        "kind": "fix", "why": "Plan it", "done_when": "It is planned", "branch": "fix/plan-it",
        "status": "started", "touches": 0, "steps": [{"step": "start", "at": "2026-12-25T10:00:00+00:00"}]}))
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Start the fix")


def release(repo, *args):
    done = repo.forge("roadmap", "release", *args)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout.strip()


def refused(repo, *args):
    before = repo.git("rev-parse", "HEAD")
    done = repo.forge("roadmap", "release", *args)
    assert done.returncode == 1 and repo.git("rev-parse", "HEAD") == before
    assert repo.git("status", "--porcelain") == "", "a refusal writes nothing"
    return done.stderr.splitlines()


def labels(repo):
    items = json.loads((repo.path / "plans/roadmap.json").read_text("utf-8"))["items"]
    return {one["key"]: one.get("release") for one in items}


def changed(repo):
    return sorted(repo.git("show", "--name-only", "--format=", "HEAD").splitlines())


def saved(repo, path=FILE):
    return json.loads((repo.path / path).read_text("utf-8"))


def test_1_planning_writes_one_file_on_the_branch(repo, monkeypatch):
    done = repo.forge("roadmap", "release", "v1.6")
    assert done.returncode == 1 and not (repo.path / FILE).exists(), "never on the default branch"
    lane(repo, item("PAY-1"))
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T10:04:11+00:00")
    assert release(repo, "v1.6", "--target", "2027-02-15") == (
        "Planned the release v1.6, target 15 Feb 2027. New stories go into v1.6 once this branch merges.")
    text = (repo.path / FILE).read_text("utf-8")
    assert text == ('{\n  "name": "v1.6",\n  "target": "2027-02-15",\n  "created_at": "2026-12-31T10:04:11+00:00",\n'
                    '  "closed_at": null,\n  "version": null\n}\n')
    assert changed(repo) == [FILE]
    # The release planned first takes new stories, whatever the targets say.
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T11:00:00+00:00")
    assert release(repo, "v1.7") == (
        "Planned the release v1.7, no target date. New stories go into v1.6 once this branch merges.")
    # Case is ignored, and a key a later Forge wrote is kept.
    repo.write(FILE, json.dumps({**saved(repo), "purpose": "Cards"}))
    assert release(repo, "V1.6", "--target", "2027-03-01") == "v1.6 now has the target 1 Mar 2027."
    assert release(repo, "v1.6") == "v1.6 is already planned, target 1 Mar 2027."
    assert release(repo, "v1.6", "--no-target") == "v1.6 now has no target date."
    assert saved(repo)["target"] is None and saved(repo)["purpose"] == "Cards"


def test_2_a_wrong_name_date_or_mix_of_options_is_refused(repo):
    lane(repo, item("PAY-1"))
    release(repo, "a" * 40)
    for args in (["a" * 41], ["ongoing"], ["Ongoing", "--target", "2027-02-15"], ["ONGOING", "--close"], ["../x"], [""]):
        assert refused(repo, *args) == [NAME_RULE, 'Next: forge roadmap release "v1.6"']
    for value in ("2027-02-30", "15/02/2027", "20270215"):
        assert refused(repo, "v1.6", "--target", value) == [
            f"'{value}' is not a date. Use year, month, day.",
            'Next: forge roadmap release "v1.6" --target 2027-02-15']
    for args in (["--target", "2027-02-15", "--close"], ["--rest-to", "Ongoing"], ["--add", "PAY-1", "--version", "v1.0.0"]):
        assert refused(repo, "v1.6", *args)[0].startswith("Use one of --target")
    # A damaged file is named, never written over.
    repo.write(FILE, "{")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Damage it")
    assert refused(repo, "v1.6")[0] == f"{FILE} is not a release file Forge can read, so it was left as it is."


@pytest.mark.parametrize("mark", ["FORGE_WORKER", "FORGE_RUNNER"])
def test_3_a_builder_and_the_runner_cannot_plan(repo, monkeypatch, mark):
    lane(repo, item("PAY-1"))
    monkeypatch.setenv(mark, "1")
    assert refused(repo, "v1.6")[0] == "Only the owner or their coordinator can plan a release."


def test_4_stories_are_added_and_taken_out_by_name(repo):
    lane(repo, item("PAY-1"), item("PAY-2"), item("PAY-3"))
    release(repo, "v1.6")
    assert release(repo, "v1.6", "--add", "PAY-1", "PAY-3") == "Added PAY-1 and PAY-3 to v1.6."
    assert labels(repo) == {"PAY-1": "v1-6", "PAY-2": None, "PAY-3": "v1-6"} and changed(repo) == ["plans/roadmap.json"]
    assert release(repo, "v1.6", "--add", "PAY-1") == "v1.6 already has PAY-1."
    assert release(repo, "Ongoing", "--add", "PAY-3") == "Added PAY-3 to Ongoing."
    assert "release" not in json.loads((repo.path / "plans/roadmap.json").read_text("utf-8"))["items"][2]
    assert refused(repo, "v9", "--add", "PAY-1") == [
        "This repo has no open release called v9. Open releases: v1.6.", "Next: forge board"]
    assert refused(repo, "v1.6", "--add", "PAY-2", "NOPE-1")[0] == "NOPE-1 is not on the roadmap (plans/roadmap.json)."


def test_5_closing_says_where_unfinished_stories_go(repo):
    lane(repo, item("PAY-1", status="done"), item("PAY-2"), item("PAY-3", status="dropped"), item("PAY-4"))
    release(repo, "v1.6")
    release(repo, "v1.7")
    release(repo, "v1.6", "--add", "PAY-1", "PAY-2", "PAY-3")
    assert refused(repo, "v1.6", "--close") == [
        "1 story in v1.6 is not finished: PAY-2.",
        'Next: forge roadmap release "v1.6" --close --rest-to "<other name>"']
    assert refused(repo, "v1.6", "--close", "--rest-to", "V1.6")[0] == "v1.6 is closed, so nothing moves in or out of it."
    assert refused(repo, "v1.6", "--close", "--rest-to", "v1.7", "--version", "latest")[0] == "'latest' is not a version tag."
    assert release(repo, "v1.6", "--close", "--rest-to", "v1.7", "--version", "v1.6.0") == (
        "Closed v1.6: 1 story done, 1 moved to v1.7, 1 dropped. New stories now go into v1.7.")
    assert labels(repo) == {"PAY-1": "v1-6", "PAY-2": "v1-7", "PAY-3": "v1-6", "PAY-4": None}
    assert changed(repo) == [FILE, "plans/roadmap.json"], "the close and its moves are one commit"
    assert saved(repo)["closed_at"] and saved(repo)["version"] == "v1.6.0"
    # Nothing moves in or out of it, and it is not planned again.
    for args in (["v1.6"], ["v1.6", "--add", "PAY-4"], ["v1.7", "--add", "PAY-1"], ["v1.6", "--close"]):
        assert refused(repo, *args) == ["v1.6 is closed, so nothing moves in or out of it.", "Next: forge board"]
    assert release(repo, "v1.7", "--close", "--rest-to", "Ongoing") == (
        "Closed v1.7: 0 stories done, 1 moved to Ongoing. New stories now go into Ongoing.")
    assert labels(repo)["PAY-2"] is None


@pytest.mark.parametrize("planned", [False, True])
def test_6_a_new_story_goes_into_the_open_release_planned_first(repo, planned):
    if planned:
        for name, at, closed in (("v1.5", 1, "2026-12-09T00:00:00+00:00"), ("v1.7", 3, None), ("v1.6", 2, None)):
            repo.write(f"plans/releases/{name.replace('.', '-')}.json", json.dumps({
                "name": name, "created_at": f"2026-12-0{at}T00:00:00+00:00", "closed_at": closed}))
        repo.git("add", "-A")
        repo.git("commit", "-q", "-m", "Plan releases")
        repo.git("push", "-q", "origin", "main")
    done = repo.forge("story", "new", "CARD-1", "Shoppers can buy gift cards")
    assert done.returncode == 0, done.stderr
    tree = repo.path.parent / f"{repo.path.name}-story-CARD-1"
    entry = json.loads((tree / "plans/roadmap.json").read_text("utf-8"))["items"][-1]
    assert entry["key"] == "CARD-1" and entry.get("release") == ("v1-6" if planned else None)
    assert ("release" in entry) is planned
    line = [one for one in repo.forge("next").stdout.splitlines() if one.startswith("Planned release")]
    assert line == (["Planned release v1.6, no target date."] if planned else [])


def test_7_branches_that_label_different_stories_merge(repo):
    lane(repo, item("PAY-1", order=1), item("PAY-2", order=2))
    repo.write("forge.toml", 'version = "v1.2.73"\ntest = "echo ok"\nchecks = ["tests", "forge-pr-check"]\n')
    assert repo.forge("sync").returncode == 0
    repo.git("add", "-A")
    subprocess.run(["git", "-c", "core.hooksPath=no-hooks", "commit", "-q", "-m", "Sync"], cwd=repo.path, check=True)
    items = json.loads((repo.path / "plans/roadmap.json").read_text("utf-8"))

    def branch(name, *moves):
        repo.git("checkout", "-q", "-b", name, "fix/plan-it")
        for one in items["items"]:
            one.pop("release", None)
            if one["key"] in dict(moves):
                one["release"] = dict(moves)[one["key"]]
        repo.write("plans/roadmap.json", json.dumps(items, indent=2) + "\n")
        repo.write(f"plans/releases/{name}.json", "{}\n")
        repo.git("add", "-A")
        subprocess.run(["git", "-c", "core.hooksPath=no-hooks", "commit", "-q", "-m", name], cwd=repo.path, check=True)

    def merge(name):
        return subprocess.run(["git", "-c", "core.hooksPath=no-hooks", "merge", "-q", "--no-edit", name],
                              cwd=repo.path, capture_output=True, text=True)

    branch("v1-7", ("PAY-2", "v1-7"))
    branch("v1-8", ("PAY-1", "v1-8"))
    branch("v1-6", ("PAY-1", "v1-6"))
    assert merge("v1-7").returncode == 0
    assert labels(repo) == {"PAY-1": "v1-6", "PAY-2": "v1-7"}
    assert merge("v1-8").returncode != 0, "one story in two releases is a person's to settle"


def reminded(repo):
    done = repo.forge("next")
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if line in REMINDER]


def asked(repo, name="asked-release"):
    return (repo.path / ".git/forge" / name).exists()


def test_8_a_github_admin_is_reminded_once_per_checkout(env):  # noqa: F811
    repo = env.repo
    env.gh.respond(*ADMIN, stdout="[false,true]\n")
    assert repo.forge("next", "--queue").returncode == 0 and not env.gh.calls(*ADMIN)
    assert reminded(repo) == REMINDER and asked(repo)
    assert reminded(repo) == [] and len(env.gh.calls(*ADMIN)) == 1
    (repo.path / ".git/forge/asked-release").unlink()
    both = [subprocess.Popen([sys.executable, str(repo.bin / "forge"), "next"], cwd=repo.path, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8") for _ in "ab"]
    shown = "".join(run.communicate(timeout=120)[0] for run in both)
    assert [shown.count(line) for line in REMINDER] == [1, 1]


@pytest.mark.parametrize("answer", ["[false,false]", "[true,true]", "", "failed"])
def test_9_anyone_else_reads_nothing(env, monkeypatch, answer):  # noqa: F811
    repo = env.repo
    env.gh.respond(*ADMIN, stdout="" if answer == "failed" else answer, exit=int(answer == "failed"))
    known = answer.startswith("[")
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T10:00:00+00:00")
    for _ in range(2):
        assert reminded(repo) == []
    assert asked(repo) is known and asked(repo, "asked-release-day") is not known
    assert len(env.gh.calls(*ADMIN)) == 1, "an answer is final, and no answer is asked for once a day"
    monkeypatch.setenv("FORGE_NOW", "2027-01-01T10:00:00+00:00")
    assert reminded(repo) == [] and len(env.gh.calls(*ADMIN)) == (1 if known else 2)


@pytest.mark.platform
@pytest.mark.skipif(os.name == "nt", reason="the slow gh is a shell script")
def test_10_a_slow_gh_costs_three_seconds_once_a_day(env):  # noqa: F811
    repo = env.repo
    asks = repo.path.parent / "asks"
    stub = repo.bin / "gh"
    stub.rename(repo.bin / "gh-stub")
    stub.write_text(f"""#!/bin/sh
case "$*" in *permissions.admin*) echo asked >> '{asks}'; exec sleep 30;; esac
exec '{repo.bin}/gh-stub' "$@"
""", encoding="utf-8")
    stub.chmod(0o755)
    began = time.monotonic()
    assert reminded(repo) == [] and time.monotonic() - began < 20
    assert reminded(repo) == [] and asks.read_text("utf-8") == "asked\n"
    assert asked(repo, "asked-release-day") and not asked(repo)


@pytest.mark.parametrize("case", ["FORGE_WORKER", "FORGE_RUNNER", "FORGE_BOX_GUEST", "CI", "planned", "old-pin"])
def test_11_github_is_not_asked_when_the_reminder_cannot_show(env, monkeypatch, case):  # noqa: F811
    repo = env.repo
    env.gh.respond(*ADMIN, stdout="[false,true]\n")
    if case == "planned":
        env.commit(repo.path, FILE, json.dumps({"name": "v1.6", "created_at": "2026-12-01T00:00:00+00:00",
                                                "closed_at": "2026-12-02T00:00:00+00:00"}))
    elif case == "old-pin":
        toml = (repo.path / "forge.toml").read_text("utf-8")
        env.commit(repo.path, "forge.toml", re.sub(r"(?m)^version = .*$", 'version = "v1.2.3"', toml))
    else:
        monkeypatch.setenv(case, "1")
    assert reminded(repo) == []
    assert not env.gh.calls(*ADMIN) and not asked(repo)


def test_12_forge_and_cloud_give_the_same_estimate():
    """The shared vectors: the same file is checked into Symphony Cloud."""
    vectors = json.loads((ROOT / "tests/fixtures/release-forecast.json").read_text("utf-8"))
    script = """
import json, sys
sys.path.insert(0, sys.argv[1])
from datetime import date
from forge.workflows import release_forecast

for case in json.load(sys.stdin):
    facts = release_forecast.forecast(date.fromisoformat(case["today"]), case["samples"], case["remaining"], **{
        key: case[key] for key in ("ahead", "beside", "unplanned", "cycle")})
    print(json.dumps({**facts, "words": release_forecast.words(facts, merged=sum(case["samples"]))}))
"""
    ran = subprocess.run([sys.executable, "-c", script, str(ROOT / "src")], input=json.dumps(vectors),
                         capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    said = [json.loads(line) for line in ran.stdout.splitlines()]
    assert len(said) == len(vectors) >= 19
    for case, facts in zip(vectors, said):
        assert {key: facts[key] for key in case["expected"]} == case["expected"], case["name"]


def test_13_the_board_shows_each_release_with_its_stories_parts_and_estimate(env, monkeypatch):  # noqa: F811
    client(env, False)
    configure(env, "agent")
    repo = env.repo
    today = datetime.now(timezone.utc)
    monkeypatch.setenv("FORGE_NOW", today.isoformat())
    monday = datetime(today.year, today.month, today.day, tzinfo=timezone.utc) - timedelta(days=today.weekday())
    env.commit(repo.path, ".factory/stories/OLD/story.json", '{"status": "done"}', "An older story is done")
    # One part before the eight weeks starts the history; then two parts merge in each of them.
    for week in range(9, 0, -1):
        for n in range(2 if week < 9 else 1):
            merged(env, monkeypatch, monday - timedelta(weeks=week) + timedelta(days=1, hours=n),
                   f".factory/stories/OLD/tasks/P{week}{n}.json", {"kind": "task", "status": "merged", "steps": [
                       {"step": "start", "at": (monday - timedelta(weeks=week, days=2)).isoformat()}]})
    approve_story(repo, SIX_PARTS)

    def plan(*items, **files):
        path = repo.path / "plans/roadmap.json"
        kept = [one for one in json.loads(path.read_text("utf-8"))["items"] if one["key"] not in {i["key"] for i in items}]
        for slug, text in files.items():
            repo.write(f"plans/releases/{slug.replace('_', '-')}.json", text)
        repo.write("plans/roadmap.json", json.dumps({"items": [*kept, *items]}))
        repo.git("add", "-A", "plans")
        repo.git("-c", "core.hooksPath=no-hooks", "commit", "-q", "-m", "Plan")
        repo.git("push", "-q", "origin", "main")

    plan(item("GIFT"), item("GONE", status="superseded"))
    before = board(repo)
    only = before["planned_releases"]
    assert [one["slug"] for one in only] == ["ongoing"] and before["planned_release_note"] is None
    assert {row["id"]: row["planned_release"] for row in before["items"] if row["kind"] == "story"}["SHOP"] == "ongoing"

    def file(name, day, **more):
        return json.dumps({"name": name, "created_at": f"2026-12-0{day}T00:00:00+00:00", **more})

    due = (monday + timedelta(weeks=3)).date()
    target = (due + timedelta(days=6)).isoformat()
    plan(item("SHOP", release="v1-6"), item("GIFT", release="v1-7"), item("LATE", release="v1-5"),
         item("GONE", status="superseded", release="v1-6"),
         v1_5=file("v1.5", 1, closed_at="2026-12-05T00:00:00+00:00"), v1_6=file("v1.6", 2, target=target),
         v1_7=file("v1.7", 3), broken="{")
    after = board(repo)
    # The view that leaves out older work and the one that keeps it give the same dates.
    assert repo.forge("board", "--out", str(repo.path.parent / "all.json")).returncode == 0
    everything = json.loads((repo.path.parent / "all.json").read_text("utf-8"))
    assert everything["planned_releases"] == after["planned_releases"]
    # Nothing that was on the board changes.
    for key in ("releases", "release_note"):
        assert after[key] == before[key]
    assert after["team"]["go_live"]["remaining_parts"] == before["team"]["go_live"]["remaining_parts"] == 6
    shown = {one["slug"]: one for one in after["planned_releases"]}
    assert list(shown) == ["v1-5", "v1-6", "v1-7", "ongoing"]
    assert after["planned_release_note"] == "Forge could not read plans/releases/broken.json, so it is not shown."
    stated = {row["id"]: row["planned_release"] for row in after["items"] if row["kind"] == "story"}
    assert (stated["SHOP"], stated["GIFT"], stated["LATE"]) == ("v1-6", "v1-7", "ongoing"), "unfinished leaves a closed one"
    first = shown["v1-6"]
    assert first["stories"] == {"total": 1, "done": 0, "unplanned": 0, "dropped": 1}
    assert first["parts"] == {"total": 6, "merged": 0, "in_progress": 0, "to_do": 6}
    words = f"{due.day} {due:%b} {due.year}"
    assert first["forecast"] == {
        "status": "estimate", "likely": due.isoformat(), "cautious": due.isoformat(), "remaining_parts": 6,
        "ahead_parts": 0, "beside_parts": 0, "unplanned_stories": 0, "weeks_used": 8, "week_low": 2, "week_high": 2,
        "words": f"Estimate: all work merged in the week of {words}."}
    assert (first["status"], first["target_state"]) == ("not_started", "on_track")
    # The later release waits for the earlier one, and its unplanned story makes the date a floor.
    assert shown["v1-7"]["target_state"] == "none" and shown["v1-7"]["forecast"]["words"] == (
        f"Estimate: all work merged no earlier than the week of {words}. 1 story has no approved plan and is not "
        "counted. This assumes v1.6 (6 parts left) is finished first.")
    assert (shown["v1-5"]["status"], shown["v1-5"]["forecast"]["words"]) == ("closed", "Closed on 5 Dec 2026.")
    assert {key: shown["ongoing"][key] for key in ("target", "created_at", "closed_at", "version", "target_state")} == (
        dict.fromkeys(("target", "created_at", "closed_at", "version", "target_state")))
    assert shown["ongoing"]["forecast"]["words"] == "Ongoing has no end date."
