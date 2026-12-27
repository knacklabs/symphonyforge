"""Drive the pinned Codex SDK in its own process and record its turn events."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from forge.adapters import sdk_env as sdk
from forge.adapters.process_control import GROUP as GROUP
from forge.adapters.process_control import _alive as _alive
from forge.adapters.process_control import _stop as _stop
from forge.adapters.process_control import identity as identity
from forge.adapters.process_control import kill_driver_group
from forge.adapters.sdk_env import READY as READY
from forge.git.item_records import _item_file as _item_file
from forge.git.transport import git, run
from forge.state import refuse
from forge.state.event_log import record_progress
from forge.state.item_records import now
from forge.state.locks import _one_at_a_time as _one_at_a_time
from forge.state.run_files import RECORD_REFUSAL
from forge.state.run_files import append_turn as _append
from forge.state.run_files import read_record as _json
from forge.state.run_files import write_record as _record

# The one SDK version Forge drives. Moving it is a deliberate change that reruns the contract and
# smoke tests.
SDK_PIN = "0.179.0"
# Written last by the install, so a half-finished install never looks ready.
# Loads the SDK and makes its client, which starts no server, to see it has the approval handler
# Forge replaces. Then runs its bundled Codex program with --version (a missing program, a failing
# one or a hang raises), and prints both package versions and what the program said.
PROBE = ("import importlib.metadata as m, subprocess, sys, openai_codex, openai_codex.client, "
         "codex_cli_bin; "
         "hasattr(openai_codex.client.CodexClient(), '_approval_handler') or "
         "sys.exit('the SDK client has no _approval_handler for Forge to replace'); "
         "said = subprocess.run([codex_cli_bin.bundled_codex_path(), '--version'], "
         "capture_output=True, text=True, timeout=30, check=True).stdout.split(); "
         "print(*(f'{name} {m.version(name)}' "
         "for name in ('openai-codex', 'openai-codex-cli-bin')), ' '.join(said), sep=', ')")
WANTED = f"openai-codex {SDK_PIN}, openai-codex-cli-bin {SDK_PIN}, codex-cli {SDK_PIN}"
# Both packages at the pin, and the program's output ending in it.
GOOD = re.compile(re.escape(f"openai-codex {SDK_PIN}, openai-codex-cli-bin {SDK_PIN}, ")
                  + rf"(.* )?{re.escape(SDK_PIN)}")

# The driver the SDK's Python runs for one turn, in a process group of its own, so the driver, the
# app-server it starts and whatever that starts can be stopped together.
TURN = Path(__file__).with_name("codex_turn.py")
# The Codex setting each key of a kind's [models] entry overrides. The app-server reads a dotted
# key as a path, as `codex -c` does, so it sets one setting inside [agents] and keeps the rest.
OVERRIDES = {"model": "model", "effort": "model_reasoning_effort",
             "subagents": "agents.default_subagent_model",
             "subagent_effort": "agents.default_subagent_reasoning_effort"}
QUIET = {"model_verbosity": "low", "model_reasoning_summary": "none",
         "memories.use_memories": False, "skills.bundled.enabled": False,
         "developer_instructions": "Write no progress commentary. Write only the final handoff and any question."}

REFUSALS = {
    "chat_owner": ("More than one worktree holds docs/specs/{item}.md, so sync can't tell which "
                   "branch owns its earlier reader chat.", ""),
    "chat_origin": ("Codex has no starting commit for the earlier reader chat of "
                    "docs/specs/{item}.md, so sync can't tell which branch owns it.", ""),
    "chat_dirty": ("The chat record at {path} has uncommitted changes, so sync left it alone.",
                   "commit or undo those changes, then forge sync"),
    "install": ("uv {step} failed while installing the Codex SDK: {said}", "forge doctor --fix"),
    "untrusted": ("Codex doesn't trust this project, so it would skip Forge's hooks; Forge starts "
                  "no Codex turn here.", "{fix}"),
    # One line: the review in Codex's /hooks is the next step, so the refusal has no Next line.
    "hook": ("Codex doesn't trust the project's {hook} in {path} and it isn't Forge's, so Forge "
             "started no Codex turn; review it in Codex's /hooks, then run forge {command} {item} "
             "again.", ""),
    "handler": ("Forge couldn't put in its handler that declines every Codex request, so it "
                "started no conversation.", "forge doctor --fix"),
    "start": ("Codex didn't start within two minutes, so Forge stopped it; its log is {log}.",
              "forge {command} {item}"),
    "driver": ("Forge can't read the start time and command of its Codex driver, process {pid}, "
               "so it stopped the driver before any conversation.", "forge {command} {item}"),
    "server": ("Forge can't read the start time and command of the Codex app-server, process "
               "{pid}, so it stopped Codex before any conversation.", "forge {command} {item}"),
    "old_run": ("forge {command} {item} is running on an earlier Forge release, which doesn't save "
                "its own chat, so sync can't move that chat yet.",
                "let forge {command} {item} finish, then forge sync"),
    "busy": ("forge {command} {item} is already running as process {pid}, and only one runs per "
             "item; wait for it to finish.", "forge {command} {item}"),
    "unknown": ("Forge can't read the start time and command of process {pid}, so it can't tell "
                "who holds {lock}; it counts it as held.",
                "delete {lock} once no forge {command} runs on {item}"),
    "leftover": ("Process {pid}, which an earlier forge {command} {item} left, may still be "
                 "running Codex, and Forge can't read its start time and command to be sure, so "
                 "it counts it as running.", "stop process {pid} if it runs, then forge {command} "
                 "{item}"),
    "running": ("Codex says the last turn of {item} is still running, so Forge starts no second "
                "one.", "wait for it to end in the Codex app, then forge {command} {item}"),
    "unread": ("Codex didn't say how the last turn of {item} ended, so Forge starts no second one; "
               "its log is {log}.", "forge {command} {item}"),
    "record": RECORD_REFUSAL,
}
# The token counts an end line carries, blank when Codex reports none.
TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
USAGE_FIELDS = {"inputTokens": "input_tokens", "cachedInputTokens": "cached_input_tokens",
                "outputTokens": "output_tokens", "reasoningOutputTokens": "reasoning_output_tokens"}


def sdk_env() -> Path:
    """The SDK's environment, with the user's other app data. XDG_DATA_HOME moves it."""
    return sdk.data_root() / "codex-sdk" / f"openai-codex-{SDK_PIN}"


def sdk_problem(cache: Path | None = None) -> str:
    """Why the pinned SDK can't be used, in one sentence, or "" when it can."""
    env = sdk_env()
    if not installed():
        return f"The Codex SDK {SDK_PIN} isn't installed in {env}."
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        with _one_at_a_time(cache):
            marker = env / READY
            try:
                stamp = marker.stat().st_mtime_ns
            except FileNotFoundError:
                return sdk_problem()
            key = [str(marker.resolve()), stamp]
            saved = _json(cache)
            if saved.get("marker") == key and isinstance(saved.get("problem"), str):
                return saved["problem"]
            problem = sdk_problem()
            _record(cache, marker=key, problem=problem)
            return problem
    done = run(str(sdk.python(env)), "-c", PROBE)
    said = (done.stdout.strip() or done.stderr.strip()
            or f"it exited with status {done.returncode} without output").splitlines()[-1]
    if done.returncode or not GOOD.fullmatch(said):
        return f"The Codex SDK in {env} should be {WANTED}, but its Python says: {said}"
    return ""


def install() -> None:
    """Install the pinned SDK with uv into a fresh environment; the ready marker goes in last."""
    env = sdk_env()
    print(f"Installing the Codex SDK {SDK_PIN} into {env} with uv (about 300 MB).", flush=True)
    sdk.install(env, "openai-codex", SDK_PIN, REFUSALS["install"])
    print(f"Installed the Codex SDK {SDK_PIN} in {env}.")


def installed() -> bool:
    """Whether the pinned SDK, which is how Forge runs Codex, is installed."""
    return sdk.installed(sdk_env(), SDK_PIN)


def fast_said(selection: dict[str, Any]) -> str:
    """Say which speed Forge requested, without claiming Codex confirmed it."""
    if not selection.get("fast_wanted"):
        return "Codex speed: normal requested for this turn."
    if selection.get("tier", "default") != "default":
        return "Codex Fast: requested for this turn."
    return (f"Codex Fast: wanted, but {selection['model']} doesn't offer it, so this turn requests "
            "normal speed.")


def request(checkout: Path, kind: str, name: str, prompt: str, sandbox: str, *,
            config: dict[str, Any], hooks: list, thread: str | None, read: bool,
            archive: bool, ephemeral: bool, fast: bool | None, attach: dict[str, Any] | None,
            same_thread: bool, fresh_prompt: str | None) -> dict[str, Any]:
    root = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir",
                    cwd=checkout)).resolve().parent
    data: dict[str, Any] = {
        "cwd": str(checkout), "root": str(root), "name": name, "prompt": prompt, "sandbox": sandbox,
        "config": config, "thread": thread, "read": read, "archive": archive, "kind": kind,
        "ephemeral": ephemeral, "hooks": hooks,
    }
    if fast is not None:
        data["fast"] = fast
    if attach is not None:
        data.update(attach=True, **attach)
    if same_thread:
        data["same_thread"] = True
    if fresh_prompt is not None:
        data["fresh_prompt"] = fresh_prompt
    data["config"].update(QUIET)
    return data


def _save_helper_usage(record: Path, conv: str | None, helper: dict[str, Any]) -> None:
    hid = helper.get("thread_id") if isinstance(helper, dict) else None
    if not (conv and isinstance(hid, str) and hid and isinstance(helper, dict)):
        return
    cumulative = helper.get("cumulative")
    model = helper.get("model")
    has_cumulative = isinstance(cumulative, dict) and bool(cumulative)
    has_model = isinstance(model, str) and bool(model)
    if not (has_cumulative or has_model):
        return
    saved = _json(record)
    updates: dict[str, Any] = {}
    if has_cumulative:
        all_saved = dict(saved.get("helper_usage") or {})
        conv_map = dict(all_saved.get(conv) or {})
        conv_map[hid] = cumulative
        all_saved[conv] = conv_map
        updates["helper_usage"] = all_saved
    if has_model:
        all_models = dict(saved.get("helper_models") or {})
        model_map = dict(all_models.get(conv) or {})
        model_map[hid] = model
        all_models[conv] = model_map
        updates["helper_models"] = all_models
    _record(record, **updates)


def _record_usage_delta(
    said: dict[str, Any],
    turn_usage: dict[str, int],
    ran: dict[str, Any],
    result: dict[str, Any],
    log: Path,
    item: str,
    usage_tracker: Any,
) -> None:
    if usage_tracker is not None:
        usage_tracker.update_usage(said["usage"])
    # The driver reports cumulative counts for this turn. Keep the difference
    # so repeated updates and retries contribute only the usage they incurred.
    changed = {}
    for source, key in USAGE_FIELDS.items():
        count = said["usage"].get(source)
        previous = turn_usage.get(key)
        if count is not None and count != previous:
            turn_usage[key] = count
            ran[key] = (ran.get(key) or 0) + count - (previous or 0)
            changed[key] = ran[key]
    if changed:
        ran["chat"] = result["conversation"]
        record_progress(log.parent, item, ran["run_id"], **changed)


def _record_tool_progress(
    said: dict[str, Any],
    ran: dict[str, Any],
    log: Path,
    item: str,
    worker_step: Callable[[str, dict[str, Any]], str],
) -> None:
    if said.get("event") in ("item/started", "item/completed") and ran.get("run_id"):
        tool = (said.get("params") or {}).get("item") or {}
        if tool.get("type") in ("commandExecution", "fileChange", "webSearch", "mcpToolCall",
                                "dynamicToolCall", "collabAgentToolCall", "imageView",
                                "imageGeneration", "sleep", "subAgentActivity",
                                "enteredReviewMode", "exitedReviewMode", "contextCompaction"):
            inputs = tool if tool["type"] != "fileChange" else {
                "path": ", ".join(c.get("path", "") for c in tool.get("changes", []))}
            tool_name = ".".join(str(v) for v in (tool.get("server") or tool.get("namespace"), tool.get("tool")) if v)
            record_progress(log.parent, item, ran["run_id"],
                            step=worker_step(tool_name or tool["type"], inputs))


class _TurnSession:
    """Mutable per-turn state and event dispatch for a Codex driver subprocess."""

    def __init__(
        self,
        *,
        checkout: Path,
        item: str,
        kind: str,
        log: Path,
        request: dict[str, Any],
        fresh: str,
        approval: str | None,
        note: str | None,
        ran: dict[str, Any],
        out: Any,
        driver: subprocess.Popen[str],
        channels: contextlib.ExitStack,
        listen: Callable[[Path, str, Callable[[str], dict[str, Any]]], contextlib.AbstractContextManager],
        prepare: Callable[[dict[str, Any]], None],
        on_thread: Callable[[str, Path], None],
        record_event: Callable[..., str],
        worker_step: Callable[[str, dict[str, Any]], str],
        usage_tracker: Any,
    ) -> None:
        self.checkout, self.item, self.kind, self.log = checkout, item, kind, log
        self.request, self.fresh, self.approval, self.note = request, fresh, approval, note
        self.name = request["name"]
        self.record, self.turns = (_item_file(checkout, item, suffix, kind) for suffix in (".json", ".log"))
        self.ran, self.out, self.driver, self.channels = ran, out, driver, channels
        self.listen, self.prepare, self.on_thread = listen, prepare, on_thread
        self.record_event, self.worker_step, self.usage_tracker = record_event, worker_step, usage_tracker
        self.started: dict[str, Any] = {}
        self.continued: dict[str, Any] = {}
        self.result: dict[str, Any] = {"conversation": None, "turn": None, "status": None, "text": None, "usage": None}
        self.turn_usage: dict[str, int] = {}
        self.refused, self.server, self.untrusted = "", None, {}
        self.before_selection: list[str] = []
        self.selected = request["read"] or request["archive"] or request.get("attach", False)
        self.started_by: dict[str, Any] | None = None
        self.begun = ""
        self.pending: dict[str, Any] = {}
        self.writing = threading.Lock()
        self.answered = threading.Event()
        self.reply: dict[str, Any] = {}
        self.pending_note = ""

    def write(self, line: str) -> None:
        with self.writing:
            self.driver.stdin.write(line + "\n")
            self.driver.stdin.flush()

    def steer(self, message: str) -> dict[str, Any]:
        # The listener handles one sender at a time. Only the output loop can
        # confirm delivery, and it must stay free to acknowledge other records.
        self.pending_note = message
        self.reply.clear()
        self.answered.clear()
        try:
            self.write(json.dumps({"note": message}))
        except (OSError, ValueError):  # stdin closed
            return {}
        self.answered.wait()
        return self.reply

    def recorded(self) -> None:
        """Tell the driver the id it sent is on record, so it goes on."""
        with contextlib.suppress(OSError):  # a driver that has gone waits for nothing
            self.write("recorded")

    def _handle_driver_ready(self) -> bool:
        self.started_by = identity(self.driver.pid)
        if "command" not in (self.started_by or {}):
            self.driver.kill()  # it hasn't read the request, so it has started nothing yet
            self.refused = "driver"
            return True
        _record(self.record, driver=self.started_by, app_server=None)
        # One line, and stdin stays open: the driver ends its group once Forge's closes.
        self.prepare(self.request)
        if self.usage_tracker is not None and self.request.get("thread"):
            saved = _json(self.record)
            saved_helpers = (saved.get("helper_usage") or {}).get(self.request["thread"])
            if isinstance(saved_helpers, dict) and saved_helpers:
                self.request["helper_usage"] = saved_helpers
            saved_models = (saved.get("helper_models") or {}).get(self.request["thread"])
            if isinstance(saved_models, dict) and saved_models:
                self.request["helper_models"] = saved_models
        self.write(json.dumps(self.request))
        if self.ran.get("run_id") and os.environ.get("FORGE_BOX_GUEST") != "1":
            with contextlib.suppress(OSError, subprocess.CalledProcessError):
                self.channels.enter_context(self.listen(self.checkout, self.ran["run_id"], self.steer))
        return False

    def _handle_thread(self, said: dict[str, Any]) -> tuple[bool, str]:
        if self.request.get("same_thread") and (not said["continued"] or said["thread"] != self.request["thread"]):
            return True, ""
        self.result["conversation"] = said["thread"]
        if self.usage_tracker is not None:
            self.usage_tracker.set_thread(said["thread"])
        self.continued = {"continued": said["continued"],
                          "fresh_start": None if said["continued"] else self.fresh}
        self.begun = git("rev-parse", "HEAD", cwd=self.checkout)
        ended = {} if said["continued"] else {"head": None}
        self.pending = {"kind": self.kind, "start": self.begun, **self.continued,
                        **({"note": self.note} if self.note is not None else {})}
        _record(self.record, conversation=said["thread"], checkout=str(self.checkout),
                approval=self.approval, pending=self.pending, **ended,
                **({"start": self.begun} if not said["continued"] else {}))
        self.on_thread(said["thread"], self.record)
        self.recorded()
        text = f'Codex conversation "{self.name}": {said["thread"]}'
        if not said["continued"] and self.fresh != "first turn":
            text = f"Starting a new Codex conversation, because {self.fresh}.\n{text}"
        return False, text

    def _handle_lifecycle(self, said: dict[str, Any]) -> tuple[bool, str | None]:
        if "driver" in said:
            return self._handle_driver_ready(), ""
        if "steered" in said or "unconfirmed" in said:
            if said.get("steered"):
                self.out.write(json.dumps({"note": self.pending_note, "at": now(),
                                           "turn": said["steered"]}) + "\n")
            self.reply.update(said)
            self.answered.set()
            return False, ""
        if "pid" in said:
            self.server = said["pid"]
            found = identity(self.server)
            if "command" not in (found or {}):  # nothing to stop it by after a crash
                _stop(self.started_by, group=True)  # the group has the app-server too
                self.refused = "server"
                return True, ""
            _record(self.record, app_server=found)
            self.recorded()
            return False, f"Codex app-server: process {self.server}"
        if "refused" in said:
            self.refused, self.untrusted = said["refused"], said
            return False, ""
        if control := next((key for key in ("read", "archived", "attached") if key in said), None):
            self.result[control] = said[control]
            if control == "read":
                self.result["start"] = said.get("start")
            return False, ""
        if "thread" in said:
            return self._handle_thread(said)
        if "turn" in said:
            self.turn_usage.clear()
            self.result["turn"] = said["turn"]
            if self.usage_tracker is not None:
                self.usage_tracker.set_model(said.get("model"))
            self.started = {"conversation": self.result["conversation"], "turn": said["turn"],
                            "kind": self.kind, "started": now(),
                            **{key: said[key] for key in ("model", "fast_wanted", "requested_tier", "tier")},
                            **({"note": self.note} if self.note is not None else {})}
            _append(self.turns, self.started)
            _record(self.record, start=self.begun, pending=None, **self.continued)
            return False, ""
        if "retry" in said:  # Codex was at capacity: the driver sends the turn again
            self.result.update(status=None, text=None, usage=None)
            _record(self.record, pending=self.pending)
            self.recorded()
            if self.ran.get("run_id"):
                record_progress(self.log.parent, self.item, self.ran["run_id"], retry_at=(
                    datetime.fromisoformat(now()) + timedelta(seconds=said["retry"])).isoformat())
            return False, (f"Codex is at capacity, so Forge tries the turn again in "
                           f"{said['retry']:g} seconds (attempt {said['attempt']} of {said['of']}).")
        if "status" in said:
            if self.usage_tracker is not None:
                self.usage_tracker.finish(said["status"])
            self.result.update(status=said["status"], text=said.get("text"), usage={
                key: self.turn_usage.get(key) for key in TOKENS})
            self.ran.update(chat=self.result["conversation"])
            _append(self.turns, {**self.started, **self.continued, "status": said["status"],
                                 "ended": now(), **self.result["usage"]})
            _record(self.record, head=git("rev-parse", "HEAD", cwd=self.checkout))
            text = f"Codex ended the turn: {said['status']}"
            text += f" ({said['error']})" if said.get("error") else ""
            return False, text
        return False, None

    def handle_line(self, line: str) -> tuple[bool, str]:
        try:
            said = json.loads(line)
        except ValueError:
            said = None
        if not isinstance(said, dict):  # the driver's own output, such as a traceback
            return False, line.rstrip("\n")
        stop, text = self._handle_lifecycle(said)
        if stop or text is not None:
            return stop, text or ""
        if "attachment_failed" in said:
            return False, f"Could not attach the pull request to the Codex chat: {said['attachment_failed']}"
        if "project" in said:
            return False, f"project={said['project']}"
        if "project_skipped" in said:
            return False, f"project_skipped={said['project_skipped']}"
        if "fresh" in said:  # Codex couldn't resume the conversation
            self.fresh = said["fresh"]
            return False, ""
        if "billing" in said:
            if self.usage_tracker is not None:
                self.usage_tracker.set_billing(said["billing"])
            return False, ""
        if "attempt_start" in said:
            if self.usage_tracker is not None:
                self.usage_tracker.start(is_retry=bool(said.get("is_retry")), model=said.get("model"))
            return False, ""
        if "attempt_failed" in said:
            if self.usage_tracker is not None:
                self.usage_tracker.fail()
            return False, ""
        for key, method in (("helper_start", "start_helper"), ("helper_update", "update_helper"),
                            ("helper_finish", "finish_helper")):
            if key in said:
                if self.usage_tracker is not None:
                    getattr(self.usage_tracker, method)(said[key])
                _save_helper_usage(self.record, self.result.get("conversation"), said[key])
                return False, ""
        if "selection" in said:
            if self.usage_tracker is not None:
                self.usage_tracker.set_model(said["selection"].get("model"))
            if self.ran.get("run_id"):
                record_progress(self.log.parent, self.item, self.ran["run_id"],
                                model=said["selection"]["model"], effort=said["selection"]["effort"])
                self.ran.update(model=said["selection"]["model"], effort=said["selection"]["effort"])
            out_text = "\n".join(filter(None, [fast_said(said["selection"]), *self.before_selection]))
            self.before_selection.clear()
            self.selected = True
            return False, out_text
        if "speed" in said:
            self.started.update(said["speed"])
            self.record_event(self.checkout, self.item, "codex speed", run_id=self.ran.get("run_id"), **said["speed"])
            return False, ""
        if "declined" in said:
            return False, f"Declined Codex's request {said['declined']}"
        if "accepted" in said:
            return False, f"Accepted Codex's request {said['accepted']}"
        if "usage" in said:
            _record_usage_delta(said, self.turn_usage, self.ran, self.result, self.log, self.item, self.usage_tracker)
            return False, ""
        _record_tool_progress(said, self.ran, self.log, self.item, self.worker_step)
        return False, _event(said)


def turn(checkout: Path, item: str, kind: str, command: str, log: Path, *,
         request: dict[str, Any], fresh: str, approval: str | None, note: str | None,
         echo: bool, activity: contextlib.AbstractContextManager[dict[str, Any]],
         env: dict[str, str], agent_started: Callable[[int, Path], None],
         listen: Callable[[Path, str, Callable[[str], dict[str, Any]]], contextlib.AbstractContextManager],
         prepare: Callable[[dict[str, Any]], None], on_thread: Callable[[str, Path], None],
         record_event: Callable[..., str], worker_step: Callable[[str, dict[str, Any]], str],
         usage_tracker: Any = None) -> dict[str, Any]:
    # Codex writes any Unicode, and whoever reads this (a console, an agent, a test) reads UTF-8.
    # A Windows pipe's legacy code page would print the names' "·" as a byte UTF-8 can't read.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]  # CLI stdout is a text stream.
    with activity as ran, \
            log.open("a", encoding="utf-8", buffering=1) as out, subprocess.Popen(
            [str(sdk.python(sdk_env())), str(TURN)], cwd=checkout, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", env=env, **GROUP) as driver, \
            contextlib.ExitStack() as channels:
        agent_started(driver.pid, log)
        if usage_tracker is not None:
            usage_tracker.set_run(ran.get("run_id"), ran.get("round"))
        out.write(f"--- forge {command} {item} at {now()}\n")
        session = _TurnSession(
            checkout=checkout, item=item, kind=kind, log=log, request=request, fresh=fresh,
            approval=approval, note=note, ran=ran, out=out, driver=driver, channels=channels,
            listen=listen, prepare=prepare, on_thread=on_thread, record_event=record_event,
            worker_step=worker_step, usage_tracker=usage_tracker,
        )
        try:
            for line in driver.stdout:
                stop, text = session.handle_line(line)
                if stop:
                    break
                if text:
                    if not session.selected:
                        session.before_selection.append(text)
                        continue
                    if echo:
                        print(text, flush=True)
                    out.write(text + "\n")
        finally:  # on an error or Ctrl-C too: the driver ends its group once stdin closes
            with session.writing, contextlib.suppress(OSError):
                driver.stdin.close()
            session.answered.set()  # Release a sender before the listener joins on exit.
            for text in session.before_selection:
                if echo:
                    print(text, flush=True)
                out.write(text + "\n")
            driver.stdout.close()
            try:
                driver.wait(timeout=5)
            except subprocess.TimeoutExpired:  # it can't act (stopped, say): end its group here
                _stop_leftover(session.record)
                driver.kill()  # not on record yet, it has started nothing
                driver.wait()
            if os.name != "nt" and not kill_driver_group(driver.pid):
                refuse(REFUSALS["leftover"], pid=driver.pid, item=item, command=command)
            if usage_tracker is not None:
                usage_tracker.interrupt()
            ran["outcome"] = session.result.get("status") or "failed"
    if session.refused:
        refuse(REFUSALS[session.refused], log=log, item=item, command=command,
               pid=driver.pid if session.refused == "driver" else session.server,
               hook=session.untrusted.get("hook"), path=session.untrusted.get("path"))
    return session.result


def _event(said: dict[str, Any]) -> str:
    """The readable line of a finished item: a message, a command or changed files; else ""."""
    if said.get("event") != "item/completed":
        return ""
    item = (said.get("params") or {}).get("item") or {}
    if item.get("type") == "agentMessage":
        return item.get("text", "")
    if item.get("type") == "commandExecution":
        # The output as a whole once the command ends (its deltas are dropped): the last 40 lines,
        # enough to show why a test failed.
        output = (item.get("aggregatedOutput") or "").rstrip("\n").splitlines()
        cut = [f"(… {len(output) - 40} earlier lines in Codex's own log)"] if len(output) > 40 else []
        return "\n".join([f"$ {item.get('command')} ({item.get('status')})", *cut, *output[-40:]])
    if item.get("type") == "fileChange":
        paths = ", ".join(change.get("path", "") for change in item.get("changes") or [])
        return f"Changed {paths} ({item.get('status')})"
    return ""


def _stop_leftover(record: Path) -> tuple[bool, int | None]:
    """Stop what the item's last call left running: its driver's whole process group when the
    driver still runs as recorded, and its app-server when that does. Returns whether it stopped
    any, and the id of one Forge can't confirm has gone, which counts as running and stays on
    record."""
    saved = _json(record)
    stopped, unknown = False, None
    # By id and start time only: under load ps can read a just-started app-server's program name
    # alone, so the command on record needn't name Codex.
    for key, group in (("driver", True), ("app_server", False)):
        recorded = saved.get(key) or {}
        if not recorded:
            continue
        alive = _alive(recorded)
        if alive:
            _stop(recorded, group)
            stopped, alive = True, _alive(recorded)
        if alive is not False:
            unknown = recorded["pid"]
    return stopped, unknown
