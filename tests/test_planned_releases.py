"""A planned release is a named group of stories, kept in git. A repo that plans none sees no change."""
import json
import re
import subprocess
import sys

import pytest

from conftest import ROOT
from test_close import env  # noqa: F401 -- pytest fixture

STORY = "FORGE-RELEASES-1"
SPRING_FILE = "plans/releases/spring-launch.json"
REMINDER = [
    "No release is planned for this repo, so all its work sits in Ongoing. Planning one falls to its GitHub "
    "admins, and you are one.",
    "Ask the owner for a release name and a target date, then run: "
    'forge roadmap release "<name>" --target <YYYY-MM-DD>',
]
NAME_RULE = ("A release name is 1 to 40 letters, digits, spaces, dots, hyphens, or underscores, and starts with a "
             "letter or digit. Ongoing is always there and cannot be planned, dated, or closed.")
ADMIN = ("api", "repos/{owner}/{repo}", "--jq", "[.fork, .permissions.admin]")
GITHUB_URL = "https://github.com/acme/shop.git"


def item(key, **more):
    return {"key": key, "title": f"The {key} story", **more}


def _py(script, *args):
    ran = subprocess.run(
        [sys.executable, "-c", script, str(ROOT / "src"), *map(str, args)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(ran.stdout)


def _scan_ref(path, ref):
    return _py(
        "import json, sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; from forge.state import release_records; "
        "print(json.dumps(release_records.scan_ref(Path(sys.argv[2]), sys.argv[3])))",
        path, ref,
    )


def _completed(path, key):
    return _py(
        "import json, sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; from forge.workflows import plan_records; "
        "p = Path(sys.argv[2]); print(json.dumps(plan_records.completed(p, sys.argv[3], plan_records.landed_ref(p))))",
        path, key,
    )


def _story_doc(title, *tasks):
    rows = "\n".join(
        f"| {tid} | {name} | Delivers {name} | 1 | `src/{tid.lower()}.py` | `tests/test_{tid.lower()}.py` | | no | |"
        for tid, name in tasks
    )
    return (
        f"# {title}\n\n"
        f"## What changes for you\n\n- {title}.\n\n"
        f"## Why\n\nNeeded.\n\n"
        f"## Done when\n\n1. {title} works.\n\n"
        f"## Risks\n\nNone.\n\n"
        f"## For the builders\n\n### Done-when details\n\n1. Build it.\n\n"
        f"## Tasks\n\n"
        f"| ID | Name | What it delivers | Covers | Scope | Tests | After | User-facing | Developer |\n"
        f"|---|---|---|---|---|---|---|---|---|\n"
        f"{rows}\n\n"
        f"New moving parts: none\n"
    )


def _lane(repo, *items, push=True):
    """A fix branch Forge started, over a default branch with these roadmap items."""
    repo.write("plans/roadmap.json", json.dumps({"items": list(items)}, indent=2) + "\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Plan so far")
    if push:
        repo.git("push", "-q", "origin", "main")
    repo.git("checkout", "-q", "-b", "fix/plan-it")
    repo.write(".factory/fixes/plan-it.json", json.dumps({
        "kind": "fix", "why": "Plan it", "done_when": "It is planned", "branch": "fix/plan-it",
        "status": "started", "touches": 0, "steps": [{"step": "start", "at": "2026-12-25T10:00:00+00:00"}]}))
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Start the fix")


def _release(repo, *args):
    done = repo.forge("roadmap", "release", *args)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout.strip()


def _refused(repo, *args):
    before = repo.git("rev-parse", "HEAD")
    done = repo.forge("roadmap", "release", *args)
    assert done.returncode == 1 and repo.git("rev-parse", "HEAD") == before
    assert repo.git("status", "--porcelain") == "", "a refusal writes nothing"
    return done.stderr.splitlines()


def _labels(repo):
    items = json.loads((repo.path / "plans/roadmap.json").read_text("utf-8"))["items"]
    return {one["key"]: one.get("release") for one in items}


def _changed(repo):
    return sorted(repo.git("show", "--name-only", "--format=", "HEAD").splitlines())


def _saved(repo, path=SPRING_FILE):
    return json.loads((repo.path / path).read_text("utf-8"))


def _committed(repo, path):
    assert repo.git("status", "--porcelain") == "", "committed state must leave a clean checkout"
    return json.loads(repo.git("show", f"HEAD:{path}"))


def _reminded(repo):
    done = repo.forge("next")
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if line in REMINDER]


def _asked(repo, name="asked-release"):
    return (repo.path / ".git/forge" / name).exists()


def _set_origin(repo, url=GITHUB_URL):
    local_remote = repo.git("remote", "get-url", "origin")
    repo.git("remote", "set-url", "origin", url)
    # Keep git fetch offline while git config --get remote.origin.url reports the hosted URL.
    repo.git("config", f"url.{local_remote}.insteadOf", url)


def _commit_on_main(repo, files, message):
    current = repo.git("rev-parse", "--abbrev-ref", "HEAD")
    repo.git("checkout", "-q", "main")
    for rel, content in files.items():
        repo.write(rel, content)
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", message)
    repo.git("push", "-q", "origin", "main")
    repo.git("checkout", "-q", current)


def test_1_spring_launch_create_scan_ref_update_clear_duplicate_and_listing(repo, monkeypatch):
    done = repo.forge("roadmap", "release", "Spring Launch")
    assert done.returncode == 1 and not (repo.path / SPRING_FILE).exists(), "never on the default branch"

    _lane(repo, item("PAY-1"), item("PAY-2", status="dropped"), item("PAY-3", status="superseded"))
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T10:04:11+00:00")
    assert _release(repo, "Spring Launch", "--target", "2027-02-15") == (
        "Planned the release Spring Launch, target 15 Feb 2027. "
        "New stories go into Spring Launch once this branch merges."
    )
    assert _saved(repo) == {
        "name": "Spring Launch",
        "target": "2027-02-15",
        "created_at": "2026-12-31T10:04:11+00:00",
        "closed_at": None,
        "version": None,
    }
    assert _committed(repo, SPRING_FILE) == _saved(repo)
    assert _changed(repo) == [SPRING_FILE]

    # scan_ref reads from git rather than working-tree files.
    (repo.path / SPRING_FILE).unlink()
    found, unreadable = _scan_ref(repo.path, "HEAD")
    assert unreadable == [] and len(found) == 1
    assert found[0]["name"] == "Spring Launch" and found[0]["slug"] == "spring-launch"
    repo.git("checkout", "-q", "--", SPRING_FILE)

    # Assigning a story writes its slug on the roadmap and updates listing counts.
    assert _release(repo, "Spring Launch", "--add", "PAY-1") == "Added PAY-1 to Spring Launch."
    assert _labels(repo) == {"PAY-1": "spring-launch", "PAY-2": None, "PAY-3": None}
    assert _committed(repo, "plans/roadmap.json")["items"][0]["release"] == "spring-launch"
    assert _release(repo) == "Spring Launch (target 15 Feb 2027): 1 story\nOngoing: 0 stories"
    assert _release(repo, "Spring Launch", "--add", "PAY-1") == "Spring Launch already has PAY-1."

    # Update target on open release keeps unknown future keys and commits the new target.
    repo.write(SPRING_FILE, json.dumps({**_saved(repo), "purpose": "Launch"}))
    repo.git("add", SPRING_FILE)
    repo.git("commit", "-q", "-m", "Add extra key")
    assert _release(repo, "spring launch", "--target", "2027-03-01") == (
        "Spring Launch now has the target 1 Mar 2027."
    )
    assert _committed(repo, SPRING_FILE)["target"] == "2027-03-01"
    assert _committed(repo, SPRING_FILE)["purpose"] == "Launch"
    assert _release(repo) == "Spring Launch (target 1 Mar 2027): 1 story\nOngoing: 0 stories"

    # Clear target with --no-target and verify committed null target + listing.
    assert _release(repo, "Spring Launch", "--no-target") == "Spring Launch now has no target date."
    assert _committed(repo, SPRING_FILE)["target"] is None
    assert _release(repo) == "Spring Launch (no target date): 1 story\nOngoing: 0 stories"

    # Bare duplicate reports already planned with zero new commit.
    head_before = repo.git("rev-parse", "HEAD")
    assert _release(repo, "Spring Launch") == "Spring Launch is already planned, no target date."
    assert repo.git("rev-parse", "HEAD") == head_before

    # Moving a story back to Ongoing removes the roadmap release key in git.
    assert _release(repo, "Ongoing", "--add", "PAY-1") == "Added PAY-1 to Ongoing."
    items = _committed(repo, "plans/roadmap.json")["items"]
    assert "release" not in items[0]
    assert _release(repo) == "Spring Launch (no target date): 0 stories\nOngoing: 1 story"


def test_2_wrong_name_date_flags_or_unreadable_file_is_refused(repo):
    _lane(repo, item("PAY-1"))
    for bad in ("", "   ", "Ongoing", "ongoing", "_lead", "a" * 41, "bad/slash"):
        assert _refused(repo, bad) == [NAME_RULE, 'Next: forge roadmap release "v1.6"']
    assert _refused(repo, "v1.6", "--target", "2027-13-01")[0] == "'2027-13-01' is not a date. Use year, month, day."
    assert _refused(repo, "v1.6", "--target", "tomorrow")[0] == "'tomorrow' is not a date. Use year, month, day."
    for flags in (
        ["--target", "2027-02-01"],
        ["--no-target"],
        ["--add", "PAY-1"],
        ["--close"],
    ):
        assert _refused(repo, *flags)[0].startswith("Use one of --target")
    for flags in (
        ["v1.6", "--target", "2027-02-01", "--no-target"],
        ["v1.6", "--target", "2027-02-01", "--close"],
        ["v1.6", "--rest-to", "Ongoing"],
        ["v1.6", "--version", "v1.0.0"],
    ):
        assert _refused(repo, *flags)[0].startswith("Use one of --target")
    assert _refused(repo, "Typo", "--no-target") == [
        "This repo has no open release called Typo. Open releases: none.", "Next: forge board"
    ]
    assert not (repo.path / "plans/releases/typo.json").exists()
    repo.write(SPRING_FILE, "not json\n")
    repo.git("add", SPRING_FILE)
    repo.git("commit", "-q", "-m", "Corrupt file")
    assert _refused(repo, "Spring Launch")[0] == f"{SPRING_FILE} is not a release file Forge can read, so it was left as it is."
    assert _refused(repo, "v9", "--add", "PAY-1")[0] == "This repo has no open release called v9. Open releases: none."
    _release(repo, "Summer")
    assert _refused(repo, "Summer", "--add", "NOPE-1")[0] == "NOPE-1 is not on the roadmap (plans/roadmap.json)."


@pytest.mark.parametrize("mark", ["FORGE_WORKER", "FORGE_RUNNER"])
def test_3_a_builder_and_the_runner_cannot_plan(repo, monkeypatch, mark):
    _lane(repo, item("PAY-1"))
    monkeypatch.setenv(mark, "1")
    assert _refused(repo, "Spring Launch")[0] == "Only the owner or their coordinator can plan a release."


def test_4_mixed_close_keeps_finished_excludes_dropped_and_moves_only_unfinished(repo):
    _lane(
        repo,
        item("DONE-1"),
        item("RM-DONE", status="done"),
        item("UNFIN-1"),
        item("SUPER-1", status="superseded"),
        item("DROP-1"),
    )
    # DONE-1: completed strictly via plan_records.completed() (all tasks merged + Forge-story-done:).
    _commit_on_main(
        repo,
        {
            "plans/DONE-1.md": _story_doc("Done story", ("T1", "Task one")),
            ".factory/stories/DONE-1/tasks/T1.json": json.dumps({
                "status": "merged", "steps": [{"step": "merge", "at": "2026-12-20T10:00:00+00:00"}]
            }) + "\n",
        },
        'Merge DONE-1/T1\n\nForge-story-done: {"key": "DONE-1", "outcome": "Shipped payments"}\n',
    )
    # UNFIN-1: last listed task (B) merged with a story-done trailer while earlier task (A) is unmerged.
    _commit_on_main(
        repo,
        {
            "plans/UNFIN-1.md": _story_doc("Unfinished story", ("A", "First"), ("B", "Last")),
            ".factory/stories/UNFIN-1/tasks/B.json": json.dumps({
                "status": "merged", "steps": [{"step": "merge", "at": "2026-12-21T10:00:00+00:00"}]
            }) + "\n",
        },
        'Merge UNFIN-1/B\n\nForge-story-done: {"key": "UNFIN-1", "outcome": "Premature"}\n',
    )
    assert _completed(repo.path, "DONE-1").get("status") == "done"
    assert _completed(repo.path, "UNFIN-1").get("status") != "done"

    # DROP-1: dropped only on its story branch (default branch roadmap still has no dropped status).
    repo.git("checkout", "-q", "-b", "story/DROP-1", "main")
    repo.write("plans/DROP-1.md", _story_doc("Dropped story", ("T1", "Dropped task")))
    repo.write(".factory/stories/DROP-1/story.json", json.dumps({"status": "dropped", "drop": {"reason": "Cut"}}) + "\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "Drop DROP-1")
    repo.git("checkout", "-q", "fix/plan-it")

    _release(repo, "Spring Launch", "--target", "2027-02-15")
    _release(repo, "Summer", "--target", "2027-05-01")
    _release(repo, "Spring Launch", "--add", "DONE-1", "RM-DONE", "UNFIN-1", "SUPER-1", "DROP-1")

    assert _refused(repo, "Spring Launch", "--close", "--rest-to", "Spring Launch")[0] == (
        "Spring Launch is closed, so nothing moves in or out of it."
    )
    assert _refused(repo, "Spring Launch", "--close", "--rest-to", "Summer", "--version", "latest")[0] == (
        "'latest' is not a version tag."
    )

    out = _release(repo, "Spring Launch", "--close", "--rest-to", "Summer", "--version", "v1.6.0")
    assert out == "Closed Spring Launch: 2 stories done, 1 moved to Summer, 2 dropped. New stories now go into Summer."
    assert _changed(repo) == [SPRING_FILE, "plans/roadmap.json"], "the close and its moves are one commit"
    assert _saved(repo)["closed_at"] and _saved(repo)["version"] == "v1.6.0"
    assert _labels(repo) == {
        "DONE-1": "spring-launch",
        "RM-DONE": "spring-launch",
        "UNFIN-1": "summer",
        "SUPER-1": "spring-launch",
        "DROP-1": "spring-launch",
    }
    assert _release(repo) == "Summer (target 1 May 2027): 1 story\nOngoing: 0 stories"

    # Closed release refuses mutations without altering files.
    for args in (
        ["Spring Launch"],
        ["Spring Launch", "--target", "2027-03-01"],
        ["Spring Launch", "--no-target"],
        ["Spring Launch", "--add", "UNFIN-1"],
        ["Spring Launch", "--close"],
    ):
        assert _refused(repo, *args) == [
            "Spring Launch is closed, so nothing moves in or out of it.", "Next: forge board"
        ]

    # Closing with no --rest-to defaults unfinished active stories to Ongoing.
    assert _release(repo, "Summer", "--close") == (
        "Closed Summer: 0 stories done, 1 moved to Ongoing. New stories now go into Ongoing."
    )
    items = json.loads((repo.path / "plans/roadmap.json").read_text("utf-8"))["items"]
    unfin = next(entry for entry in items if entry["key"] == "UNFIN-1")
    assert "release" not in unfin

    # An unfinished story still carrying a closed release slug is listed under Ongoing,
    # while finished stories stay on their closed release.
    roadmap_data = json.loads((repo.path / "plans/roadmap.json").read_text("utf-8"))
    roadmap_data["items"].append(item("STRANDED-1", release="spring-launch"))
    repo.write("plans/roadmap.json", json.dumps(roadmap_data, indent=2) + "\n")
    repo.git("add", "plans/roadmap.json")
    repo.git("commit", "-q", "-m", "Leave unfinished story on closed release")
    assert _release(repo) == "Ongoing: 2 stories"


@pytest.mark.parametrize("planned", [False, True])
def test_5_new_story_and_roadmap_add_pick_first_open_release(repo, planned):
    if planned:
        for name, day, closed in (("v1.5", 1, "2026-12-09T00:00:00+00:00"), ("v1.7", 3, None), ("v1.6", 2, None)):
            repo.write(f"plans/releases/{name.replace('.', '-')}.json", json.dumps({
                "name": name, "created_at": f"2026-12-0{day}T00:00:00+00:00", "closed_at": closed}))
        repo.git("add", "-A")
        repo.git("commit", "-q", "-m", "Plan releases")
        repo.git("push", "-q", "origin", "main")
    done = repo.forge("story", "new", "CARD-1", "Shoppers can buy gift cards")
    assert done.returncode == 0, done.stderr
    tree = repo.path.parent / f"{repo.path.name}-story-CARD-1"
    entry = json.loads((tree / "plans/roadmap.json").read_text("utf-8"))["items"][-1]
    assert entry["key"] == "CARD-1" and entry.get("release") == ("v1-6" if planned else None)
    assert ("release" in entry) is planned

    if planned:
        _lane(repo)
        spec = "docs/specs/wallet.md"
        repo.write(
            spec,
            "# Wallet\n\n## Why\nShoppers need a wallet.\n\n## Behaviour\nShows balance.\n\n"
            "## Acceptance criteria\n- Displays current balance.\n\n"
            "## Success measure\n- Metric: balance views\n- Baseline: 0\n- Target: 10\n- Check date: 2027-06-01\n\n"
            "## Roadmap\n- WALL-1: Wallet balance\n",
        )
        repo.git("add", spec)
        repo.git("commit", "-q", "-m", "Add spec")
        save = repo.forge("spec", "save", "wallet")
        assert save.returncode == 0, save.stderr
        read_hash = repo.git("hash-object", spec)
        repo.write(
            "docs/specs/wallet.read.md",
            f"---\nreader: codex\nread_at: 2026-12-25T10:00:00+00:00\nread_hash: {read_hash}\n"
            "round: 1\npassed: yes\n---\n\n## Round 1\n\nNo findings.\n",
        )
        confirm = repo.forge("spec", "confirm", "wallet", "--by", "Ravi")
        assert confirm.returncode == 0, confirm.stderr
        add = repo.forge("roadmap", "add", "wallet")
        assert add.returncode == 0, add.stderr
        assert _labels(repo)["WALL-1"] == "v1-6"


def test_6_forge_next_hides_unmerged_release_on_local_feature_branch(repo, monkeypatch):
    # Remove origin so landed_ref falls back to local default branch (never HEAD).
    repo.git("remote", "remove", "origin")
    _lane(repo, item("PAY-1"), push=False)
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T10:00:00+00:00")
    _release(repo, "Spring Launch", "--target", "2027-02-15")
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T11:00:00+00:00")
    _release(repo, "Summer")
    before = repo.forge("next")
    assert before.returncode == 0, before.stderr
    assert "Planned release Spring Launch" not in before.stdout
    assert "Planned release Summer" not in before.stdout

    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-edit", "fix/plan-it")
    after = repo.forge("next")
    assert after.returncode == 0, after.stderr
    release_lines = [line for line in after.stdout.splitlines() if line.startswith("Planned release ")]
    assert release_lines == [
        "Planned release Spring Launch, target 15 Feb 2027.",
        "Planned release Summer, no target date.",
    ]


@pytest.mark.parametrize("case", [
    "github-admin",
    "github-non-admin",
    "non-github-remote",
    "local-only",
    "github-zero-stories",
])
def test_7_reminder_permission_calls_across_all_five_cases(env, case):  # noqa: F811 -- pytest fixture
    repo = env.repo
    if case != "github-zero-stories":
        _commit_on_main(repo, {"plans/roadmap.json": json.dumps({"items": [item("PAY-1")]}) + "\n"}, "Add story")
    else:
        _commit_on_main(repo, {"plans/roadmap.json": json.dumps({"items": []}) + "\n"}, "Empty roadmap")

    local_remote = repo.git("remote", "get-url", "origin")
    if case in ("github-admin", "github-non-admin", "github-zero-stories"):
        _set_origin(repo, GITHUB_URL)
        env.gh.respond(*ADMIN, stdout="[false,true]\n" if case == "github-admin" else "[false,false]\n")
    elif case == "non-github-remote":
        _set_origin(repo, "https://gitlab.com/acme/shop.git")
        env.gh.respond(*ADMIN, stdout="[false,true]\n")
    elif case == "local-only":
        repo.git("remote", "remove", "origin")
        env.gh.respond(*ADMIN, stdout="[false,true]\n")

    lines = _reminded(repo)
    if case == "github-admin":
        assert lines == REMINDER and _asked(repo) and len(env.gh.calls(*ADMIN)) == 1
        assert _reminded(repo) == [] and len(env.gh.calls(*ADMIN)) == 1
    elif case == "github-non-admin":
        assert lines == [] and _asked(repo) and len(env.gh.calls(*ADMIN)) == 1
        assert _reminded(repo) == [] and len(env.gh.calls(*ADMIN)) == 1
    elif case == "non-github-remote":
        assert lines == [] and not _asked(repo) and not env.gh.calls(*ADMIN)
    elif case == "local-only":
        assert lines == [] and not _asked(repo) and not env.gh.calls(*ADMIN)
        # Adding a GitHub remote later still allows the admin reminder.
        repo.git("remote", "add", "origin", GITHUB_URL)
        repo.git("config", f"url.{local_remote}.insteadOf", GITHUB_URL)
        assert _reminded(repo) == REMINDER and _asked(repo) and len(env.gh.calls(*ADMIN)) == 1
    elif case == "github-zero-stories":
        assert lines == [] and not _asked(repo) and not env.gh.calls(*ADMIN)


@pytest.mark.parametrize("case", ["FORGE_WORKER", "FORGE_RUNNER", "FORGE_BOX_GUEST", "CI", "planned", "old-pin"])
def test_8_reminder_skips_quiet_env_old_pin_and_open_release(env, monkeypatch, case):  # noqa: F811 -- pytest fixture
    repo = env.repo
    _commit_on_main(repo, {"plans/roadmap.json": json.dumps({"items": [item("PAY-1")]}) + "\n"}, "Add story")
    if case == "planned":
        _commit_on_main(
            repo,
            {SPRING_FILE: json.dumps({"name": "Spring Launch", "created_at": "2026-12-01T00:00:00+00:00",
                                      "closed_at": None})},
            "Plan release",
        )
    elif case == "old-pin":
        toml = (repo.path / "forge.toml").read_text("utf-8")
        _commit_on_main(repo, {"forge.toml": re.sub(r"(?m)^version = .*$", 'version = "v1.2.3"', toml)}, "Old pin")
        repo.git("merge", "-q", "--ff-only", "origin/main")
    else:
        monkeypatch.setenv(case, "1")
    _set_origin(repo, GITHUB_URL)
    env.gh.respond(*ADMIN, stdout="[false,true]\n")
    assert _reminded(repo) == []
    assert not env.gh.calls(*ADMIN) and not _asked(repo)


def test_9_reminder_race_and_transient_gh_failure(env, monkeypatch):  # noqa: F811 -- pytest fixture
    repo = env.repo
    _commit_on_main(repo, {"plans/roadmap.json": json.dumps({"items": [item("PAY-1")]}) + "\n"}, "Add story")
    _set_origin(repo, GITHUB_URL)

    env.gh.respond(*ADMIN, stdout="", exit=1)
    monkeypatch.setenv("FORGE_NOW", "2026-12-31T10:00:00+00:00")
    assert _reminded(repo) == [] and _asked(repo, "asked-release-day") and not _asked(repo)
    assert _reminded(repo) == [] and len(env.gh.calls(*ADMIN)) == 1

    env.gh.respond(*ADMIN, stdout="[false,true]\n")
    monkeypatch.setenv("FORGE_NOW", "2027-01-01T10:00:00+00:00")
    both = [
        subprocess.Popen(
            [sys.executable, str(repo.bin / "forge"), "next"],
            cwd=repo.path, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        for _ in "ab"
    ]
    shown = "".join(run.communicate(timeout=120)[0] for run in both)
    assert [shown.count(line) for line in REMINDER] == [1, 1]
