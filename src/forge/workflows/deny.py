"""The deny hook, run before every shell command on both hosts. It blocks destructive commands,
skipped git hooks and merges. Exit code 2 blocks the command and shows the refusal to the agent.

The command is split into words the way the shell would, so every spelling of an option counts
(`rm -fr`, `rm -r -f`, `rm --recursive --force`) and quoted text such as a commit message doesn't.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

REFUSALS = {
    "antigravity": ("Agents cannot start Antigravity because it can submit an approval.",
                    "ask the owner to open Antigravity in their own terminal"),
    "payload": ("The hook input is not a JSON object, so Forge cannot check the command.",
                "forge doctor"),
    "destructive": ('Forge blocks "{found}" because it can destroy work that cannot be recovered.',
                    "ask the human to run it in their own terminal if it is really needed"),
    "no_verify": ('Forge blocks "{found}" because the git hooks must run on every commit and push.',
                  "run it again without skipping the hooks, and fix what they report"),
    "merge": ('Forge blocks "{found}" because only a human merges a pull request.',
              "forge close <item>, then ask the human to merge"),
    "approval": ("Only a person can approve, in their own terminal. Nothing changed.",
                 "show the plan and ask the owner to approve it in their terminal"),
}

OPERATORS = set(";&|()<>")
REDIRECTIONS = {">", ">>", ">|", ">&", "<", "<<", "<<-", "<<<", "<&", "<>", "&>", "&>>"}
EXPANSIONS = set("$`*?[]{}")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "eval", "cmd", "powershell", "pwsh"}
COMMIT_VALUES = {"--message", "--file", "--author", "--date", "--template", "--reuse-message",
                 "--reedit-message", "--fixup", "--squash", "--trailer", "--cleanup",
                 "--pathspec-from-file"}
HEREDOC = re.compile(r"<<-?[ \t]*(?:'(\w+)'|\"(\w+)\"|\\(\w+)|(\w+))(?=[\s;&|<>)]|$)")
OP_PARTS = re.compile(r"\|\||&&|\|&|<<|>>|>&|<&|&>|[;&|()<>]")
CONFIG_GETS ={"--get", "--get-all", "--get-regexp"}
CONFIG_SCOPES = {"--global", "--local", "--system", "--worktree"}


def hook(args: argparse.Namespace | None, *, antigravity: bool = False) -> None:
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        payload = None
    if antigravity or __name__ == "__main__" or isinstance(payload, dict) and "toolCall" in payload:
        reason = _antigravity_reason(payload.get("toolCall") if isinstance(payload, dict) else None)
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"}))
        return
    from forge.workflows.repo_runtime import refuse
    if not isinstance(payload, dict):
        refuse(REFUSALS["payload"], code=2)
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(command, list):  # ponytail: an argv-shaped command, should a host send one
        command = shlex.join(map(str, command))
    if blocked := _violation(str(command or "")):
        rule, found = blocked
        refuse(REFUSALS[rule], code=2, found=found)
    from forge.workflows.contextsize import warning
    from forge.workflows.stops import hook_line

    cwd = payload.get("cwd", ".")
    owner_line = None
    if isinstance(cwd, str) and not payload.get("agent_id"):
        owner_line = hook_line(Path(cwd), payload.get("session_id"), outcomes=bool(os.environ.get("CODEX_THREAD_ID")))
    lines = [warning(payload), owner_line]
    if line := "\n".join(text for text in lines if text):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "additionalContext": line,
        }}))


def _antigravity_reason(tool: object) -> str:
    if isinstance(tool, dict) and isinstance(args := tool.get("args"), dict):
        if tool.get("name") == "manage_task":
            action = args.get("Action")
            if action in ("list", "kill", "status"):
                return ""
            if action == "send_input":
                # A shell can assemble one command across several inputs.
                return "Forge blocks input to background tasks.\nNext: run the command directly"
        if tool.get("name") == "run_command" and isinstance(command := args.get("CommandLine"), str):
            if blocked := _violation(command):
                rule, found = blocked
                problem, next_step = REFUSALS[rule]
                return f"{problem.format(found=found)}\nNext: {next_step}"
            return ""
    return "Forge cannot read this command, so it does not run."


class _Uninspected(Exception):
    """Raised when nested shell substitutions exceed the safe inspection depth."""


def _violation(command: str) -> tuple[str, str] | None:
    command = _without_data(command)
    # Before any earlier or concurrent command runs, nothing in this line can swap a parent
    # directory or variable. After one runs, only a direct child of an unreplaceable system temp
    # root (no trailing slash or indirect parent) is allowed so rm never follows a swapped link.
    prior = False
    try:
        for words, concurrent, unsafe_redir in _commands(command):
            for i, word in enumerate(words):  # a program may follow sudo, env, xargs or find -exec
                safe_pos = i == 0 and not unsafe_redir
                rule = _rule(word.rsplit("/", 1)[-1], words[i + 1:],
                             not prior and not concurrent and safe_pos, direct=safe_pos)
                if rule == "antigravity" and not _command_position(words[:i]):
                    continue
                if rule:
                    return rule, " ".join(words)
            if words:
                prior = True
    except _Uninspected as error:
        return "destructive", error.args[0]
    return None


def _first_concurrent(tokens: list[tuple[str, str, list[str]]]) -> bool:
    """Whether substitutions, pipes, or backgrounding can run before or alongside the first
    simple command. Later pipelines after &&, ||, or ; cannot affect the first command."""
    started = False
    depth = pipeline_depth = list_depth = 0
    for word, kind, subs in tokens:
        if kind == "redir":
            continue
        if kind == "op":
            for op in OP_PARTS.findall(word):
                if op == "(":
                    if not started:
                        depth += 1
                        pipeline_depth = list_depth = depth
                    elif depth <= pipeline_depth:
                        return True  # command or process substitution on the first command
                    else:
                        depth += 1
                elif op == ")":
                    if depth > 0:
                        depth -= 1
                        pipeline_depth = min(pipeline_depth, depth)
                        list_depth = min(list_depth, depth)
                elif op == ";":
                    pipeline_depth = min(pipeline_depth, depth - 1)
                    list_depth = min(list_depth, depth - 1)
                    if list_depth < 0:
                        return False
                elif op in {"&&", "||"}:
                    pipeline_depth = min(pipeline_depth, depth - 1)
                elif op in {"|", "|&"}:
                    if depth <= pipeline_depth:
                        return True
                elif op == "&":
                    if depth <= list_depth:
                        return True
        else:
            if depth <= pipeline_depth and subs:
                return True
            started = True
    return False


def _read_paren(text: str, start: int) -> tuple[str, int]:
    """Read through the matching ')' of a $(...), <(...), or >(...) starting after '('."""
    i, n, depth = start, len(text), 1
    while i < n:
        c = text[i]
        if c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise ValueError("No closing quotation")
            i = end + 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    if i + 1 >= n:
                        raise ValueError("No escaped character")
                    i += 2
                elif text.startswith("$(", i):
                    _, i = _read_paren(text, i + 2)
                elif text.startswith("${", i):
                    _, i = _read_brace(text, i + 2, in_double=True)
                elif text[i] == "`":
                    _, i = _read_backtick(text, i + 1, in_double=True)
                else:
                    i += 1
            if i >= n:
                raise ValueError("No closing quotation")
            i += 1
        elif c == "\\":
            if i + 1 >= n:
                raise ValueError("No escaped character")
            i += 2
        elif text.startswith("$(", i) or text[i:i + 2] in {">(", "<("}:
            _, i = _read_paren(text, i + 2)
        elif text.startswith("${", i):
            _, i = _read_brace(text, i + 2, in_double=False)
        elif c == "`":
            _, i = _read_backtick(text, i + 1, in_double=False)
        elif c == "(":
            depth += 1
            i += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
            i += 1
        else:
            i += 1
    raise ValueError("No closing substitution")


def _read_brace(text: str, start: int, *, in_double: bool = False) -> tuple[list[str], int]:
    """Read through the matching '}' of a ${...} parameter expansion starting after '{',
    preserving the enclosing double-quote state and collecting nested substitutions."""
    i, n = start, len(text)
    subs: list[str] = []
    while i < n:
        c = text[i]
        if c == "'" and not in_double:
            end = text.find("'", i + 1)
            if end < 0:
                raise ValueError("No closing quotation")
            i = end + 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    if i + 1 >= n:
                        raise ValueError("No escaped character")
                    i += 2
                elif text.startswith("$(", i):
                    sub, i = _read_paren(text, i + 2)
                    subs.append(sub)
                elif text.startswith("${", i):
                    inner, i = _read_brace(text, i + 2, in_double=True)
                    subs.extend(inner)
                elif text[i] == "`":
                    sub, i = _read_backtick(text, i + 1, in_double=True)
                    subs.append(sub)
                else:
                    i += 1
            if i >= n:
                raise ValueError("No closing quotation")
            i += 1
        elif c == "\\":
            if i + 1 >= n:
                raise ValueError("No escaped character")
            i += 2
        elif text.startswith("$(", i) or text[i:i + 2] in {">(", "<("}:
            sub, i = _read_paren(text, i + 2)
            subs.append(sub)
        elif text.startswith("${", i):
            inner, i = _read_brace(text, i + 2, in_double=in_double)
            subs.extend(inner)
        elif c == "`":
            sub, i = _read_backtick(text, i + 1, in_double=in_double)
            subs.append(sub)
        elif c == "}":
            return subs, i + 1
        else:
            i += 1
    raise ValueError("No closing substitution")


def _read_backtick(text: str, start: int, *, in_double: bool) -> tuple[str, int]:
    """Read through the closing '`' of a backtick substitution starting after '`'."""
    i, n = start, len(text)
    buf: list[str] = []
    escapes = '$`"\\' if in_double else '$`\\'
    while i < n and text[i] != "`":
        if text[i] == "\\":
            if i + 1 >= n:
                raise ValueError("No escaped character")
            nxt = text[i + 1]
            buf.extend((nxt,) if nxt in escapes else ("\\", nxt))
            i += 2
        else:
            buf.append(text[i])
            i += 1
    if i >= n:
        raise ValueError("No closing substitution")
    return "".join(buf), i + 1


def _lex(text: str) -> list[tuple[str, str, list[str]]]:
    """Split shell text into (value, kind, subs) tokens where kind is 'word', 'redir', or 'op',
    and subs holds the bodies of unsingle-quoted $(...), `...`, <(...), or >(...) inside the word."""
    tokens: list[tuple[str, str, list[str]]] = []
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        if text[i] in OPERATORS and text[i:i + 2] not in {">(", "<("}:
            start = i
            while i < n and text[i] in OPERATORS and text[i:i + 2] not in {">(", "<("}:
                i += 1
            op = text[start:i]
            tokens.append((op, "redir" if op in REDIRECTIONS else "op", []))
            continue
        buf: list[str] = []
        quoted = False
        subs: list[str] = []
        if text[i:i + 2] in {">(", "<("}:
            sub, end = _read_paren(text, i + 2)
            subs.append(sub)
            buf.append(text[i:end])
            i = end
        while i < n and not text[i].isspace() and text[i] not in OPERATORS:
            c = text[i]
            if c == "'":
                quoted = True
                end = text.find("'", i + 1)
                if end < 0:
                    raise ValueError("No closing quotation")
                buf.append(text[i + 1:end])
                i = end + 1
            elif c == '"':
                quoted = True
                i += 1
                while i < n and text[i] != '"':
                    dc = text[i]
                    if dc == "\\":
                        if i + 1 >= n:
                            raise ValueError("No escaped character")
                        nxt = text[i + 1]
                        buf.extend((nxt,) if nxt in '$`"\\\n' else (dc, nxt))
                        i += 2
                        continue
                    if text.startswith("$(", i):
                        sub, end = _read_paren(text, i + 2)
                        subs.append(sub)
                        buf.append(text[i:end])
                        i = end
                        continue
                    if text.startswith("${", i):
                        inner, end = _read_brace(text, i + 2, in_double=True)
                        subs.extend(inner)
                        buf.append(text[i:end])
                        i = end
                        continue
                    if dc == "`":
                        sub, end = _read_backtick(text, i + 1, in_double=True)
                        subs.append(sub)
                        buf.append(text[i:end])
                        i = end
                        continue
                    buf.append(dc)
                    i += 1
                if i >= n:
                    raise ValueError("No closing quotation")
                i += 1
            elif c == "\\":
                if i + 1 >= n:
                    raise ValueError("No escaped character")
                quoted = True
                buf.append(text[i + 1])
                i += 2
            elif text.startswith("$(", i):
                sub, end = _read_paren(text, i + 2)
                subs.append(sub)
                buf.append(text[i:end])
                i = end
            elif text.startswith("${", i):
                inner, end = _read_brace(text, i + 2)
                subs.extend(inner)
                buf.append(text[i:end])
                i = end
            elif c == "`":
                sub, end = _read_backtick(text, i + 1, in_double=False)
                subs.append(sub)
                buf.append(text[i:end])
                i = end
            else:
                buf.append(c)
                i += 1
        word = "".join(buf)
        if not quoted and word.isascii() and word.isdigit() and i < n and text[i] in "<>":
            op_start = i
            while i < n and text[i] in OPERATORS and text[i:i + 2] not in {">(", "<("}:
                i += 1
            op = text[op_start:i]
            if op in REDIRECTIONS:
                tokens.append((word + op, "redir", []))
                continue
            i = op_start
        tokens.append((word, "word", subs))
    return tokens


def _command_position(prefix: list[str]) -> bool:
    """Only assignments and launchers may precede the program. Stop at an ordinary command."""
    values = {
        "sudo": {"-u", "--user", "-g", "--group", "-D", "--chdir"},
        "env": {"-u", "--unset", "-C", "--chdir"},
        "xargs": {"-I", "-n", "-P", "-L", "-d", "--max-args", "--max-procs"},
        "nice": {"-n", "--adjustment"}, "time": {"-f", "-o"},
        "timeout": {"-k", "-s", "--kill-after", "--signal"},
        "uv": {"--project", "--python", "--with"}, "exec": {"-a"},
        "nohup": set(), "command": set(),
    }
    i = 0
    while i < len(prefix):
        word = prefix[i]
        i += 1
        if (word in {"!", "if", "then", "elif", "else", "while", "until", "do", "{"}
                or re.match(r"[A-Za-z_]\w*=", word)):
            continue
        program = word.rsplit("/", 1)[-1]
        if program == "find":
            actions = {"-exec", "-execdir", "-ok", "-okdir"}
            for j in reversed(range(i, len(prefix))):
                if prefix[j] in actions:
                    return _command_position(prefix[j + 1:])
            return False
        if program not in values:
            return False
        if program == "uv":
            if prefix[i:i + 1] != ["run"]:
                return False
            i += 1
        while i < len(prefix) and prefix[i].startswith("-"):
            option = prefix[i]
            if program == "command" and option in {"-v", "-V"}:
                return False
            i += 2 if option in values[program] else 1
            if option == "--":
                break
        if program == "timeout":
            i += 1  # duration
    return i == len(prefix)


def _commands(text: str, depth: int = 0, parent_concurrent: bool = False) -> Iterator[tuple[list[str], bool, bool]]:
    """Each simple command's words, whether it may run concurrently, and whether it has an
    ambiguous or dynamic redirection, including commands run by sh -c, eval, $(...), process
    substitutions, and backticks."""
    text = text.replace("\n", ";")
    # POSIX lexing otherwise consumes the last separator in an unquoted Windows path.
    text = re.sub(r"\\(?=(?:agy|antigravity)\b)", "/", text, flags=re.I)
    try:
        tokens = _lex(text)
        concurrent = parent_concurrent or _first_concurrent(tokens)
    except ValueError as error:  # an unfinished quote, say in a heredoc: plain words still show programs
        if "substitution" in str(error) or any(m in text for m in ("$(", "`", "<(", ">(")):
            raise _Uninspected(text) from error
        tokens = [(word.strip("'\""), "word", [])
                  for word in re.split(r"[\s;&|()<>`]+", text) if word.strip("'\"")]
        concurrent = True
    command: list[str] = []
    unsafe_redir = False
    i = 0
    while i < len(tokens):
        word, kind, subs = tokens[i]
        i += 1
        if kind == "op":
            yield from _run_by(command, depth, concurrent)
            yield command, concurrent, unsafe_redir
            command = []
            unsafe_redir = False
        elif kind == "redir":
            if i < len(tokens) and tokens[i][1] == "word":
                target_word, _, target_subs = tokens[i]
                i += 1
                if target_subs or set(target_word) & set("$`{}*?[]<>"):
                    unsafe_redir = True
                if target_subs:
                    if depth >= 4:
                        raise _Uninspected(target_word)
                    for sub in target_subs:
                        yield from _commands(sub, depth + 1, parent_concurrent=True)
            else:
                unsafe_redir = True
        else:
            command.append(word)
            if subs:  # an unsingle-quoted $(...), `...`, <(...), or >(...) still runs
                if depth >= 4:
                    raise _Uninspected(word)
                for sub in subs:
                    yield from _commands(sub, depth + 1, parent_concurrent=True)
    yield from _run_by(command, depth, concurrent)
    yield command, concurrent, unsafe_redir


def _run_by(command: list[str], depth: int, parent_concurrent: bool) -> Iterator[tuple[list[str], bool, bool]]:
    """The commands in the script that a shell or eval in this command runs."""
    for i, word in enumerate(command):
        shell = word.rsplit("/", 1)[-1].lower().removesuffix(".exe")
        if shell not in SHELLS:
            continue
        # Start the nested command after the shell options, including bash -e -c and cmd /c.
        start = i + 1
        while start < len(command) and command[start].startswith("/" if shell == "cmd" else "-"):
            option = command[start].lower()
            start += 1
            if option in {"/k", "-command"} or option.endswith("c"):
                break
        if start == i + 1 and shell != "eval" and not _command_position(command[:i]):
            continue  # A shell name used as data, such as the search term in git grep cmd agy.
        if depth >= 4:
            if start < len(command):
                raise _Uninspected(" ".join(command))
            continue
        yield from _commands(" ".join(command[start:]), depth + 1, parent_concurrent=parent_concurrent)
        return


def _rule(program: str, args: list[str], alone: bool = False, direct: bool = False) -> str | None:
    """The rule a program and its arguments break, if any. `alone`: this is the whole command;
    `direct`: rm is at command position (not under sudo, env, xargs or find -exec)."""
    if re.fullmatch(r"(agy|antigravity)(\.(exe|cmd|bat))?", program.rsplit("\\", 1)[-1], re.I):
        return "antigravity"
    short = _short(args)
    if program == "rm" and ({"r", "R"} & short or "--recursive" in args) and (
            "f" in short or "--force" in args) and not (
                (alone or direct) and _in_temp(args, direct_only=not alone)):
        return "destructive"
    if program == "git":
        sub, rest = _subcommand(args)
        # -c core.hooksPath=... (or --config-env) turns every git hook off, like --no-verify.
        # Reading the value changes nothing, so only the options before `config` count then.
        checked = args[:len(args) - len(rest)] if sub == "config" and _config_read(rest) else args
        if any("hookspath" in a.lower() for a in checked):
            return "no_verify"
        if _commit_skips_hooks(rest) if sub == "commit" else "--no-verify" in args:
            return "no_verify"
        short = _short(rest)
        if sub == "reset" and "--hard" in rest:
            return "destructive"
        # --force, --force-with-lease, --force-if-includes, -f, and a +refspec all force.
        if sub == "push" and ("f" in short or any(a.startswith(("--force", "+")) for a in rest)):
            return "destructive"
    if (program == "terraform" and {"destroy", "-destroy"} & set(args)
            or program == "kubectl" and "delete" in args):
        return "destructive"
    if program == "gh" and any(args[i:i + 2] == ["pr", "merge"] for i in range(len(args))):
        return "merge"
    if program in {"forge", "forge.exe"} and args[:2] == ["story", "approve"]:
        return "approval"
    return None


def _in_temp(args: list[str], *, direct_only: bool = False) -> bool:
    """Whether rm names targets and each one, a literal absolute path with no .. in it, sits and
    resolves inside the system temp folder. With direct_only, each target must be a direct child of
    an unreplaceable temp root with no trailing slash or indirect parent."""
    end = args.index("--") if "--" in args else len(args)
    if any(set(a) & EXPANSIONS for a in args[:end]):
        return False
    targets = [a for a in args[:end] if not a.startswith("-")] + args[end + 1:]
    raw_roots = [r.rstrip("/") or "/" for r in (os.environ.get("TMPDIR"), "/tmp", "/private/tmp") if r]
    literal_roots = [os.path.normpath(r) for r in raw_roots]
    roots = [os.path.realpath(r) for r in raw_roots]
    for target in targets:
        if (not os.path.isabs(target) or set(target) & EXPANSIONS
                or ".." in target.replace("\\", "/").split("/")):
            return False  # left for the shell to expand, or climbing out: Forge can't tell where
        literal = os.path.normpath(target)
        if not any(literal != root and _under(literal, root) for root in literal_roots):
            return False
        parent = os.path.realpath(os.path.dirname(literal))
        if not any(_under(parent, root) for root in roots):
            return False
        path = os.path.realpath(target)
        if not any(path != root and _under(path, root) for root in roots):
            return False
        if direct_only:
            normalized = target.replace("\\", "/")
            if not normalized.startswith("/") or normalized.startswith("//"):
                return False
            parts = normalized[1:].split("/")
            if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
                return False
            parent = "/" + "/".join(parts[:-1])
            if parent not in raw_roots or not _unreplaceable_dir(parent):
                return False
    return bool(targets)  # no targets: xargs or find supplies them


def _unreplaceable_dir(path: str) -> bool:
    """Whether a POSIX directory and every ancestor (or missing suffix) cannot be replaced by
    an earlier command running as the current user in the same shell chain."""
    if os.name != "posix" or not path.startswith("/") or path.startswith("//"):
        return False
    if not hasattr(os, "geteuid") or os.geteuid() == 0 or not hasattr(os, "getuid") or os.getuid() == 0:
        return False
    pending = [part for part in path.split("/") if part]
    if not pending or any(part in {".", ".."} for part in pending):
        return False
    try:
        root_st = os.lstat("/")
    except OSError:
        return False
    if root_st.st_uid != 0 or not stat.S_ISDIR(root_st.st_mode) or (root_st.st_mode & 0o022):
        return False
    cur, cur_st, hops = "/", root_st, 0
    while pending:
        name = pending.pop(0)
        nxt = f"/{name}" if cur == "/" else f"{cur}/{name}"
        try:
            st = os.lstat(nxt)
        except FileNotFoundError:
            # Missing suffix (e.g. /private/tmp on Linux) stays safe if cur cannot be written.
            return not (cur_st.st_mode & 0o022)
        except OSError:
            return False
        if cur_st.st_mode & 0o022 or st.st_uid != 0:
            return False
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > 8:
                return False
            link = os.readlink(nxt)
            parts = [part for part in link.split("/") if part]
            if link.startswith("/"):
                cur, cur_st = "/", root_st
            elif any(part in {".", ".."} for part in parts):
                return False
            pending = parts + pending
            continue
        if not stat.S_ISDIR(st.st_mode):
            return False
        cur, cur_st = nxt, st
    return True


def _under(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # on Windows, a path on another drive
        return False


def _config_read(args: list[str]) -> bool:
    """Whether git config only reads a value: --get, or a key with no value."""
    options = {a for a in args if a.startswith("-")}
    keys = [a for a in args if not a.startswith("-")]
    if options & CONFIG_GETS:
        return options <= CONFIG_GETS | CONFIG_SCOPES and 1 <= len(keys) <= 2
    return options <= CONFIG_SCOPES and len(keys) == 1


def _commit_skips_hooks(args: list[str]) -> bool:
    """Whether git commit's own options include --no-verify or -n, read as git reads them: -m, -F,
    -C, -c, -t and the long options in COMMIT_VALUES take the next word as their value (the short
    ones the rest of the word, if any), and -S and -u take the rest of the word. So a message such
    as -m --no-verify or -m "-n 2 ..." doesn't count, and neither does -uno."""
    value = False
    for arg in args:
        if value:
            value = False
        elif arg == "--":
            return False
        elif arg == "--no-verify":
            return True
        elif arg in COMMIT_VALUES:
            value = True
        elif arg[:1] == "-" and arg[:2] != "--":
            for i, letter in enumerate(arg[1:], 2):
                if letter == "n":
                    return True
                if letter in "mFCctSu":
                    value = letter in "mFCct" and i == len(arg)
                    break
    return False


def _without_data(text: str) -> str:
    """The text without comments, and without the bodies of quoted heredocs (<<'EOF', <<"EOF",
    <<\\EOF) that git commit reads as its message from stdin (-F -, -F-, --file -, --file=-). Every
    other body, an unquoted message's included, is checked in full as commands, so when unsure
    Forge refuses. Only an unescaped # outside quotes starts a comment, and only a << redirection
    outside quotes and $((...)) opens a heredoc."""
    kept: list[str] = []
    quote, start, outer = "", 0, []  # open quote, where this command starts, each open $( or $((
    lines = iter(text.split("\n"))
    for line in lines:
        while (len(line) - len(line.rstrip("\\"))) % 2:  # a \ before the newline joins the lines
            line = line[:-1] + next(lines, "")
        kept.append(line)
        bodies, i, start, escaped = [], 0, 0, -1
        while i < len(line):
            c = line[i]
            arith = bool(outer) and outer[-1][1]
            if quote == "'":
                quote = "" if c == "'" else quote
            elif c == "\\":
                i = escaped = i + 1
            elif quote == '"' and c == '"':
                quote = ""
            elif line.startswith("$(", i):
                outer.append((quote, line.startswith("$((", i)))
                quote, i = "", i + (2 if outer[-1][1] else 1)
                start = i + 1
            elif c == ")" and not quote and outer and (not arith or line.startswith("))", i)):
                quote, i, start = outer.pop()[0], i + arith, i + 1 + arith
            elif quote or arith:
                pass
            elif c in "'\"":
                quote = c
            elif c == "#" and (i == 0 or line[i - 1] in " \t;&|()" and escaped != i - 1):
                kept[-1] = line[:i]
                break
            elif c in ";&|()":
                start = i + 1
            elif line[i - 1:i] != "<" and (found := HEREDOC.match(line, i)):
                owner = line[start:i].split()
                git = next((k for k, w in enumerate(owner) if w.rsplit("/", 1)[-1] == "git"), -1)
                sub, rest = _subcommand(owner[git + 1:]) if git >= 0 else ("", [])
                message = sub == "commit" and ({"--file=-", "-F-"} & set(rest) or any(
                    rest[k:k + 2] in (["-F", "-"], ["--file", "-"]) for k in range(len(rest))))
                bodies.append((found[1] or found[2] or found[3] or found[4],
                               bool(message) and found[4] is None))
                i = found.end() - 1
            i += 1
        for end, data in bodies:
            for body in lines:
                if body.strip() == end:
                    break
                if not data:
                    kept.append(body)
    return "\n".join(kept)


def _short(args: list[str]) -> set[str]:
    """The letters of short options, so -fr, -r -f and -Rf read alike."""
    return {letter for arg in args if arg[:1] == "-" and arg[:2] != "--" for letter in arg[1:]}


def _subcommand(args: list[str]) -> tuple[str, list[str]]:
    """git's subcommand and its arguments, after options such as -C <dir> and -c <key=value>."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c") else 1
    return (args[i], args[i + 1:]) if i < len(args) else ("", [])


COMMANDS = [{
    "words": "hook deny", "run": "hook", "changes_state": False,
    "help": "Before a shell command: block destructive commands, --no-verify and gh pr merge",
    "args": [], "position": 260,
    "listing": "| `forge hook deny` | Before each shell command: blocks destructive commands, `--no-verify` and `gh pr merge` |",
}]


if __name__ == "__main__":
    hook(None)
