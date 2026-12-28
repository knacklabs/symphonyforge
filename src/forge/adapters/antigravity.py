"""Run Antigravity sessions over its newline-delimited Agent Client Protocol."""
from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Timer
from typing import Any
from collections.abc import Callable

from forge.adapters.process_control import GROUP, _stop, identity
from forge.git.transport import quote
from forge.state import Refused, refuse
from forge.state.event_log import record_progress

MINIMUM = (1, 5, 12)
PROGRAM = os.environ.get("AGY_BIN") or "agy"
INSTALL = "install Antigravity CLI 1.5.12 or newer (https://antigravity.google/docs/getting-started), then run agy and sign in"
OLD = "Antigravity {version} is installed, and Forge needs 1.5.12 or newer."
SIGNED_OUT = "Antigravity is not signed in."
FULL_FLAGS = ("--dangerously-skip-permissions",)
_GIT_PREPARATION_ENV = "FORGE_AGY_GIT_PREPARATION_ENV"


class NoSession(Exception):
    """The server no longer has the requested conversation."""


def _version(text: str) -> tuple[int, ...]:
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", text)
    return tuple(map(int, match.groups())) if match else ()


def version() -> str:
    try:
        result = subprocess.run([PROGRAM, "--version"], capture_output=True,
                                text=True, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def problem(installed: str | None = None) -> str:
    installed = version() if installed is None else installed
    if not installed:
        return "Forge cannot run the Antigravity CLI (agy)."
    return OLD.format(version=installed) if _version(installed) < MINIMUM else ""


def _inside_checkout(locations: Any, cwd: Path | None) -> bool:
    if cwd is None or not isinstance(locations, list) or not locations:
        return False
    root = cwd.resolve()
    for entry in locations:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not path.strip():
            return False
        candidate = Path(path)
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        if not resolved.is_relative_to(root):
            return False
    return True


def _requests_sandbox_bypass(raw_input: dict[str, Any]) -> bool:
    for key, value in raw_input.items():
        if key.lower().replace("_", "") in ("bypasssandbox", "sandboxbypass"):
            if isinstance(value, str):
                if value.strip().lower() not in ("", "0", "false", "no", "off"):
                    return True
            elif value:
                return True
    return False


def _permission(params: dict, mode: str, questions: list[str], tool_kinds: dict[str, str], *,
                cwd: Path | None = None, tool_locations: dict[str, list[dict]] | None = None,
                tool_raw_inputs: dict[str, dict[str, Any]] | None = None) -> dict:
    tool = params["toolCall"]
    options = params["options"]
    tool_id = tool.get("toolCallId", "")
    if tool_id.startswith("interaction_"):
        names = ", ".join(option["name"] for option in options)
        questions.append(f"\n\nQuestion: {tool['title']} (options: {names})")
        return {"outcome": "cancelled"}
    kind = tool.get("kind") or tool_kinds.get(tool_id)
    if mode == "full":
        allow = True
    elif mode == "auto":
        merged_raw: dict[str, Any] = {}
        if tool_raw_inputs and isinstance(cached := tool_raw_inputs.get(tool_id), dict):
            merged_raw.update(cached)
        if isinstance(current_raw := tool.get("rawInput"), dict):
            merged_raw.update(current_raw)
        locations = tool.get("locations") or (tool_locations or {}).get(tool_id)
        if not locations:
            path_keys = ("Cwd", "cwd", "WorkingDirectory", "workingDirectory") if kind == "execute" else (
                "Path", "path", "TargetFile", "targetFile",
            )
            for key in path_keys:
                value = merged_raw.get(key)
                if isinstance(value, str) and value.strip():
                    locations = [{"path": value}]
                    break
        allow = (
            kind in ("read", "search", "think")
            or (kind == "execute" and not _requests_sandbox_bypass(merged_raw)
                and (not locations or _inside_checkout(locations, cwd)))
            or (kind in ("edit", "write") and _inside_checkout(locations, cwd))
        )
    else:
        allow = kind in ("read", "search", "execute", "think")
    kinds = (("allow_always", "allow_once") if mode == "full" else ("allow_once",)) if allow else ("reject_once",)
    for option_kind in kinds:
        for option in options:
            if option["kind"] == option_kind:
                return {"outcome": "selected", "optionId": option["optionId"]}
    return {"outcome": "cancelled"}


class _AcpSession:
    """State and JSON-RPC request loop for a single Antigravity ACP subprocess."""

    def __init__(
        self,
        *,
        process: subprocess.Popen[str],
        item: str,
        cwd: Path,
        folder: Path,
        mode: str,
        again: str,
        ran: dict,
        probe: bool,
        extract_json: Callable[[str], dict] | None,
        log: Path,
        kind: str,
        worker_step: Callable[[str, dict[str, Any]], str],
        on_usage: Callable[[dict[str, int | None]], None] | None,
        unfinished: tuple[str, str],
    ) -> None:
        self.process = process
        self.item, self.cwd, self.folder = item, cwd, folder
        self.mode, self.again, self.ran, self.probe = mode, again, ran, probe
        self.extract_json, self.log, self.kind = extract_json, log, kind
        self.worker_step, self.on_usage, self.unfinished = worker_step, on_usage, unfinished
        self.serial = 0
        self.questions: list[str] = []
        self.chunks: list[str] = []
        self.refused_tools: list[str] = []
        self.message_id: str | None = None
        self.message_starts: list[int] = [0]
        self.tool_names: dict[str, str] = {}
        self.tool_kinds: dict[str, str] = {}
        self.tool_locations: dict[str, list[dict]] = {}
        self.tool_raw_inputs: dict[str, dict[str, Any]] = {}
        self.usage: dict[str, int | None] = {
            "inputTokens": None, "cachedReadTokens": None, "cachedWriteTokens": None,
            "outputTokens": None, "thoughtTokens": None,
        }
        self.tokens: dict[str, int | None] = {}

    def send(self, message: dict) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def _handle_request(self, message: dict) -> None:
        name = message.get("method")
        data = message.get("params", {})
        if name == "session/request_permission":
            outcome = _permission(data, self.mode, self.questions, self.tool_kinds,
                                  cwd=self.cwd, tool_locations=self.tool_locations,
                                  tool_raw_inputs=self.tool_raw_inputs)
            tool = data["toolCall"]
            tool_id = tool.get("toolCallId")
            id_only = (self.mode == "read" and tool_id and not tool.get("kind")
                       and not tool_id.startswith("interaction_"))
            if (self.kind == "review" or self.kind == "ask" and not (tool_id or "").startswith("interaction_")
                    or self.tool_kinds.get(tool_id) == "execute"
                    or id_only or self.mode == "read" and tool.get("kind") == "execute") and (
                outcome["outcome"] == "cancelled" or any(
                    option["kind"] == "reject_once" and option["optionId"] == outcome.get("optionId")
                    for option in data["options"]
                )):
                self.refused_tools.append(tool.get("title") or self.tool_names.get(tool_id) or tool_id
                                          or tool.get("name") or tool.get("kind") or "unknown tool")
                self.message_starts.append(len(self.chunks))
            answer: dict[str, Any] = {"result": {"outcome": outcome}}
        else:
            answer = {"error": {"code": -32601, "message": "Method not found"}}
        self.send({"id": message["id"], **answer})

    def _handle_update(self, data: dict) -> None:
        update = data.get("update", {})
        event = update.get("sessionUpdate")
        if event == "agent_message_chunk":
            if self.kind == "review" and (current_id := update.get("messageId")) != self.message_id:
                self.message_starts.append(len(self.chunks))
                self.message_id = current_id
            self.chunks.append(update.get("content", {}).get("text", ""))
        if self.mode in ("read", "auto") and event in ("tool_call", "tool_call_update"):
            tool_id = update.get("toolCallId")
            tool_kind = update.get("kind") or ("execute" if update.get("name") == "run_command" else None)
            if tool_id and tool_kind:
                self.tool_kinds[tool_id] = tool_kind
            if tool_id and isinstance(update.get("locations"), list):
                self.tool_locations[tool_id] = update["locations"]
            if tool_id and isinstance(raw_in := update.get("rawInput"), dict):
                self.tool_raw_inputs.setdefault(tool_id, {}).update(raw_in)
        if self.mode == "read" and event in ("tool_call", "tool_call_update"):
            tool_id = update.get("toolCallId")
            if event == "tool_call":
                self.message_starts.append(len(self.chunks))
                if tool_id and (title := update.get("title") or update.get("name")):
                    self.tool_names[tool_id] = title
            raw_output = update.get("rawOutput")
            if ((self.kind in ("ask", "review") or self.tool_kinds.get(tool_id) == "execute")
                    and update.get("status") == "failed" and isinstance(raw_output, str)
                    and "permission check failed" in raw_output.lower()):
                self.refused_tools.append(update.get("title") or self.tool_names.get(tool_id)
                                          or update.get("name") or update.get("kind") or tool_id or "unknown tool")
                self.message_starts.append(len(self.chunks))
        if event == "tool_call":
            raw = update.get("rawInput") or {}
            action = update.get("kind")
            if not self.probe and (run_id := self.ran.get("run_id")) and action in ("execute", "edit", "read"):
                step = self.worker_step("Edit" if action == "edit" else action,
                                        {"command": raw.get("CommandLine"), "path": raw.get("Path") or
                                         next(iter(update.get("locations", [])), {}).get("path")})
                record_progress(self.log.parent, self.item, run_id, step=step)

    def call(self, method: str, params: dict) -> dict:
        assert self.process.stdout is not None
        self.serial += 1
        self.send({"id": self.serial, "method": method, "params": params})
        for line in self.process.stdout:
            message = json.loads(line)
            name = message.get("method")
            if name and "id" in message:
                self._handle_request(message)
            elif name == "session/update":
                self._handle_update(message.get("params", {}))
            elif message.get("id") == self.serial:
                if "error" not in message:
                    return message.get("result") or {}
                error = message["error"]
                detail = str(error.get("message", error))
                lowered = detail.lower()
                if "trajectory not found" in lowered or (
                    method == "session/resume" and (error.get("code") == -32002
                    or "session not found" in lowered or "unknown session" in lowered)
                ):
                    raise NoSession()
                if any(word in lowered for word in (
                    "sign in", "signed in", "authenticate", "authentication required", "log in",
                )):
                    step = "run agy and sign in with Google, or with a Gemini API key or Vertex AI"
                    if os.environ.get("SSH_CONNECTION"):
                        step += f" (over ssh, sign in for Forge's profile: agy acp --gemini-dir {quote(self.folder)} --login)"
                    refuse((SIGNED_OUT, f"{step}, then {{again}}"), again=self.again)
                refuse(self.unfinished, detail=detail, log=self.log, again=self.again)
        refuse(self.unfinished, detail="no answer", log=self.log, again=self.again)

    def configure_model(self, chat: str, session: dict, *, model: str, effort: str, exact_effort: bool) -> str:
        options = {option["id"]: option for option in session.get("configOptions", [])}

        def select(option_id: str, value: str) -> None:
            changed = self.call("session/set_config_option", {
                "sessionId": chat, "configId": option_id, "value": value,
            })
            options.update({option["id"]: option for option in changed.get("configOptions", [])})

        def offered(option_id: str) -> list[str]:
            return [value["value"] for value in options.get(option_id, {}).get("options", [])]

        if model != "default":
            if model not in offered("model"):
                refuse(("Antigravity offers no model {model} on this account; it offers {values}.",
                        "ask the owner, then set models.{kind}.antigravity in forge.toml, then {again}"),
                       model=model, values=", ".join(offered("model")), kind=self.kind, again=self.again)
            select("model", model)
        current = options["model"]["currentValue"]
        levels = offered("thought_level")
        if effort and effort in levels:
            select("thought_level", effort)
        elif exact_effort:
            refuse(("Antigravity's {model} cannot use thinking level {effort}. Available levels: {values}.",
                    "{retry}. Use an available --effort level or omit --effort."),
                   model=current, effort=effort, values=", ".join(levels) or "none",
                   retry=self.again.replace(f" and --effort {effort}", ""))
        elif effort:
            print(f"Antigravity's {current} has no thinking level {effort}; it runs at its own level.")
        level = options.get("thought_level", {}).get("currentValue")
        print(f"Antigravity runs {current} at {level or 'its own level'}.", flush=True)
        self.ran.update(model=current, effort=level)
        return current

    def ask(self, chat: str, text: str) -> dict:
        result = self.call("session/prompt", {
            "sessionId": chat, "prompt": [{"type": "text", "text": text}],
        })
        reported = result.get("usage")
        for key in self.usage:
            value = reported.get(key) if isinstance(reported, dict) else None
            previous = self.usage[key]
            if type(value) is int:
                self.usage[key] = (previous if previous is not None else 0) + value
        if self.on_usage is not None:
            self.on_usage(dict(self.usage))
        cached = self.usage["cachedReadTokens"]
        input_tokens = self.usage["inputTokens"]
        total_input = (input_tokens + cached
                       if input_tokens is not None and cached is not None else input_tokens)
        self.tokens.update(input_tokens=total_input,
                           cached_input_tokens=cached, output_tokens=self.usage["outputTokens"],
                           reasoning_output_tokens=self.usage["thoughtTokens"])
        self.ran.update(self.tokens)
        return result

    def review_report(self, result: dict) -> str:
        if not (self.extract_json and self.refused_tools and result.get("stopReason") in ("end_turn", "cancelled")):
            return ""
        # Tool calls can interrupt the text stream. Autoreview validates the report.
        messages = ["".join(self.chunks[start:end]) for start, end in
                    zip(self.message_starts, self.message_starts[1:] + [len(self.chunks)]) if start < end]
        for text in (*reversed(messages), "".join(self.chunks + self.questions)):
            try:
                completion = self.extract_json(text).get("review_completion")
            except (SystemExit, ValueError, RecursionError):
                continue
            if completion in ("complete", "incomplete"):
                return text
        return ""


def turn(item: str, prompt: str, *, cwd: Path, mode: str, model: str, effort: str,
         again: str, ran: dict, resume: str | None, group: bool, probe: bool,
         extract_json: Callable[[str], dict] | None, exact_effort: bool,
         log: Path, kind: str, profile: Callable[[], Path], worker_env: Callable[[], dict[str, str]],
         agent_process: Callable[[subprocess.Popen[str], Path], AbstractContextManager],
         worker_step: Callable[[str, dict[str, Any]], str],
         on_usage: Callable[[dict[str, int | None]], None] | None = None) -> dict:
    read_refusal = ("A tool was refused in read-only mode. File-writing tools, web tools, tool servers "
                    "and destructive commands are blocked. Continue the original request using the "
                    "supplied evidence and read-only commands and file tools in the repo copy.")
    unfinished = (("{detail}", "") if probe else
                  ("Antigravity ended its turn without finishing ({detail}); see {log}.", "{again}"))
    acp: _AcpSession | None = None
    try:
        folder = profile()
        program = shutil.which(PROGRAM)
        if not program:
            raise FileNotFoundError(PROGRAM)
        command = [str(Path(program).absolute()), "acp", "--gemini-dir", str(folder)]
        if mode == "full":
            command.extend(FULL_FLAGS)
        env = worker_env()
        if mode == "read":
            # Git settings used to prepare evidence must not change the agent's shell.
            for key, value in json.loads(env.pop(_GIT_PREPARATION_ENV, "{}")).items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        with log.open("a", encoding="utf-8") as out, subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=out, text=True, encoding="utf-8",
            **(GROUP if group else {}),
        ) as process, agent_process(process, log), _probe_deadline(process, probe):
            assert process.stdin is not None and process.stdout is not None
            acp = _AcpSession(
                process=process, item=item, cwd=cwd, folder=folder, mode=mode, again=again,
                ran=ran, probe=probe, extract_json=extract_json, log=log, kind=kind,
                worker_step=worker_step, on_usage=on_usage, unfinished=unfinished,
            )
            init = acp.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            version = init.get("agentInfo", {}).get("version", "")
            if _version(version) < MINIMUM:
                refuse((OLD, "run agy update, then {again}"), version=version, again=again)
            capabilities = init.get("agentCapabilities", {}).get("sessionCapabilities", {})
            if capabilities.get("resume") is None:
                refuse(unfinished, detail="session resume is unavailable", log=log, again=again)
            context = {"cwd": str(cwd), "mcpServers": []}
            session = (acp.call("session/resume", {**context, "sessionId": resume}) if resume
                       else acp.call("session/new", context))
            if probe:
                if not session.get("sessionId"):
                    refuse(unfinished, detail="Antigravity did not start a session")
                process.stdin.close()
                process.wait()
                if process.returncode:
                    refuse(unfinished, detail="Antigravity did not finish the sign-in check")
                return session
            chat = resume or session["sessionId"]
            ran["chat"] = chat
            current = acp.configure_model(chat, session, model=model, effort=effort, exact_effort=exact_effort)
            result = acp.ask(chat, prompt)
            report = acp.review_report(result)
            # ACP permission requests can omit the tool kind.
            stop = result.get("stopReason")
            retry = (not report if extract_json else kind == "ask" or stop == "cancelled"
                     or not "".join(acp.chunks[acp.message_starts[-1]:]).strip())
            before_retry = len(acp.refused_tools)
            if acp.refused_tools and stop in ("end_turn", "cancelled") and retry:
                acp.chunks.clear()
                acp.questions.clear()
                acp.message_starts[:] = [0]
                acp.message_id = None
                result = acp.ask(chat, read_refusal
                                 + (" Return the JSON review report specified in the original request." if extract_json else ""))
                report = acp.review_report(result)
                if not extract_json and kind != "ask" and (
                    len(acp.refused_tools) > before_retry or not "".join(acp.chunks).strip()
                ):
                    refuse(unfinished, detail="a tool was refused", log=log, again=again)
            stop = result.get("stopReason")
            if kind == "ask" and stop == "end_turn":
                if not "".join(acp.chunks).strip():
                    raise Refused("Antigravity finished without answer text.", again)
                if len(acp.refused_tools) == before_retry:
                    acp.refused_tools.clear()
                if acp.refused_tools:
                    raise Refused("Antigravity could not finish the answer.", again)
            if stop != "end_turn" and not (extract_json and acp.refused_tools):
                refuse(unfinished, detail=stop or "no answer", log=log, again=again)
            process.stdin.close()
            response = {"session": chat, "text": "".join(acp.chunks + acp.questions), "stop": stop,
                        "model": current, "tokens": acp.tokens}
            if acp.refused_tools:
                response["refused_tool"] = " ".join(acp.refused_tools[-1].split()) or "unknown tool"
                response["report"] = report
            return response
    except Refused as error:
        if kind == "ask" and acp is not None and acp.refused_tools:
            names = dict.fromkeys(" ".join(name.split()) or "unknown tool" for name in acp.refused_tools)
            raise Refused(f"Refused calls: {', '.join(names)}.\n{error}", "", error.code) from None
        raise
    except (OSError, ValueError, KeyError, TypeError) as error:
        refuse(unfinished, detail=str(error), log=log, again=again)


@contextmanager
def _probe_deadline(process: subprocess.Popen[str], probe: bool):
    if not probe:
        yield
        return
    def stop() -> None:
        if process.poll() is None:
            _stop(identity(process.pid) or {"pid": process.pid}, True)
    timer = Timer(30, stop)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
