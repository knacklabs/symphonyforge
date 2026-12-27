"""Worktree inspection, snapshot creation, and bundle verification helpers."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from forge.workflows import githooks, plan_records, recovery
from forge.workflows import repo_runtime as repo


GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Forge",
    "GIT_AUTHOR_EMAIL": "forge@local",
    "GIT_COMMITTER_NAME": "Forge",
    "GIT_COMMITTER_EMAIL": "forge@local",
}


def _last(done: subprocess.CompletedProcess[str] | Exception) -> str:
    if not isinstance(done, (subprocess.CompletedProcess, subprocess.CalledProcessError)):
        return str(done).partition("\nNext: ")[0]
    return ((done.stderr or "").strip() or (done.stdout or "").strip()
            or f"exit code {done.returncode}").splitlines()[-1]


def _chmod_private(path: Path, mode: int) -> None:
    if os.name != "nt":
        os.chmod(path, mode)


def _mkdir_private(path: Path, *, stop_at: Path) -> None:
    chain: list[Path] = []
    cur = path
    while cur != stop_at and cur.is_relative_to(stop_at):
        chain.append(cur)
        cur = cur.parent
    for folder in reversed(chain):
        folder.mkdir(mode=0o700, exist_ok=True)
        _chmod_private(folder, 0o700)


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
    except Exception:
        with suppress(OSError):
            tmp.unlink()
        raise
    _chmod_private(tmp, 0o600)
    os.replace(tmp, path)
    _chmod_private(path, 0o600)


def _git_bytes(args: list[str], *, cwd: Path, data: bytes | None = None,
               env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([shutil.which("git") or "git", *args], cwd=cwd, input=data, capture_output=True, env=env)


RESTORE_GIT_CFG = (
    ("-c", "core.autocrlf=false", "-c", "core.eol=lf")
    if os.name == "nt"
    else ("-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "core.symlinks=true")
)


def _generated_hooks(worktree: Path) -> set[str]:
    hooks: set[str] = set()
    with suppress(repo.Refused, OSError, ValueError):
        for shim, expected in githooks.shims(worktree, repo.config(worktree)).items():
            if not shim.is_symlink() and shim.is_file() and shim.read_bytes() == expected.encode("utf-8"):
                with suppress(ValueError):
                    hooks.add(shim.relative_to(worktree).as_posix())
    return hooks


def _is_known_cache(rel: str, is_dir_entry: bool) -> bool:
    parts = Path(rel).parts
    if not parts:
        return False
    return (is_dir_entry and parts[-1] in repo.CACHES) or any(part in repo.CACHES for part in parts[:-1])


def _is_known_path(rel: str, hooks: set[str] | frozenset[str], caches: set[str] | frozenset[str]) -> bool:
    if rel in hooks:
        return True
    return any(rel == prefix or rel.startswith(prefix + "/") for prefix in caches)


def _is_junction(path: Path) -> bool:
    """Return True for a Windows directory junction (reparse mount point), False on POSIX."""
    if os.name != "nt":
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        with suppress(OSError):
            return bool(isjunction(path))
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)):
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    if tag:
        return tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return not path.is_symlink() and stat.S_ISDIR(st.st_mode)


def _unsafe_tree_reason(worktree: Path, hooks: set[str] | frozenset[str] = frozenset(),
                        caches: set[str] | frozenset[str] = frozenset(), *, check_git: bool = True) -> str | None:
    """Return a plain reason if worktree contains a Windows junction or nested .git outside disposable paths."""
    if os.name != "nt" and not check_git:
        return None
    if _is_junction(worktree):
        return "it contains a directory junction"
    stack = [worktree]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if current == worktree and entry.name == ".git":
                        continue
                    full = Path(entry.path)
                    if _is_junction(full):
                        return "it contains a directory junction"
                    rel = full.relative_to(worktree).as_posix()
                    known = _is_known_path(rel, hooks, caches)
                    if check_git and not known and entry.name == ".git":
                        return "it contains a nested Git repository"
                    if entry.is_dir(follow_symlinks=False) and (os.name == "nt" or not known):
                        stack.append(full)
        except OSError:
            return "Forge could not inspect all folders in it"
    return None


def _list_index_flags(worktree: Path) -> tuple[list[str], list[str]]:
    """Return (all_tracked_paths, assume_unchanged_or_skip_worktree_paths)."""
    listed = repo.run("git", "ls-files", "-v", "-z", cwd=worktree)
    listed.check_returncode()
    all_paths: list[str] = []
    hidden: list[str] = []
    for entry in listed.stdout.split("\0"):
        if len(entry) > 2:
            rel = entry[2:]
            all_paths.append(rel)
            if entry[0] != "H":
                hidden.append(rel)
    return all_paths, hidden


def _hidden_index_paths(worktree: Path) -> list[str]:
    """Return tracked paths flagged assume-unchanged or skip-worktree that git status skips."""
    try:
        return _list_index_flags(worktree)[1]
    except subprocess.SubprocessError:
        return []


def _converted_index_paths(worktree: Path, tracked: list[str]) -> tuple[list[str], list[tuple[str, bool]]]:
    """Return (always_filter_paths, [(text_path, expect_crlf)]) for tracked files with Git conversions."""
    if not tracked:
        return [], []
    done = repo.run(
        "git", "check-attr", "filter", "ident", "text", "eol", "working-tree-encoding", "-z", "--stdin",
        cwd=worktree, input="\0".join(tracked) + "\0",
    )
    if done.returncode:
        return list(tracked), []
    attrs: dict[str, dict[str, str]] = {}
    parts = done.stdout.split("\0")
    for i in range(0, len(parts) - 2, 3):
        attrs.setdefault(parts[i], {})[parts[i + 1]] = parts[i + 2]
    autocrlf = repo.run("git", "config", "--get", "core.autocrlf", cwd=worktree).stdout.strip().lower()
    core_eol = repo.run("git", "config", "--get", "core.eol", cwd=worktree).stdout.strip().lower()
    configured: dict[str, bool] = {}
    always_filter: list[str] = []
    text_targets: list[tuple[str, bool]] = []
    for rel in tracked:
        a = attrs.get(rel, {})
        filt = a.get("filter", "")
        has_filter = False
        if filt not in ("", "unspecified", "unset", "set"):
            active = configured.get(filt)
            if active is None:
                active = any(
                    (cfg := repo.run("git", "config", "--get", f"filter.{filt}.{k}", cwd=worktree)).returncode == 0
                    and bool(cfg.stdout.strip())
                    for k in ("clean", "process")
                )
                configured[filt] = active
            has_filter = active
        if (has_filter or a.get("ident") == "set"
                or a.get("working-tree-encoding", "") not in ("", "unspecified", "unset", "set")):
            always_filter.append(rel)
            continue
        text_attr, eol_attr = a.get("text", "unspecified"), a.get("eol", "unspecified")
        if text_attr != "unset" and (
            text_attr in ("set", "auto") or eol_attr in ("lf", "crlf") or autocrlf in ("true", "input")
        ):
            expect_crlf = eol_attr == "crlf" or (eol_attr != "lf" and (
                autocrlf == "true" or (text_attr in ("set", "auto") and (
                    core_eol == "crlf" or (core_eol in ("", "native") and os.name == "nt")
                ))
            ))
            text_targets.append((rel, expect_crlf))
    return always_filter, text_targets


def _path_matches_index(worktree: Path, rel: str, mode: str, oid: str, *, apply_filters: bool = False) -> bool:
    path = worktree / rel
    if not path.exists() and not path.is_symlink():
        return False
    cmd = ["cat-file", "--filters", f"--path={rel}", oid] if apply_filters and mode != "120000" else ["cat-file", "blob", oid]
    blob = _git_bytes(cmd, cwd=worktree)
    if blob.returncode:
        return False
    if mode == "120000":
        return path.is_symlink() and os.fsencode(os.readlink(path)) == blob.stdout
    if path.is_symlink() or not path.is_file():
        return False
    if os.name != "nt" and bool(path.lstat().st_mode & 0o111) != (mode == "100755"):
        return False
    return path.read_bytes() == blob.stdout


def _text_path_matches(worktree: Path, rel: str, mode: str, oid: str, blob: bytes | None, expect_crlf: bool) -> bool:
    path = worktree / rel
    if path.is_symlink() or not path.is_file():
        return False
    if os.name != "nt" and bool(path.lstat().st_mode & 0o111) != (mode == "100755"):
        return False
    disk = path.read_bytes()
    if blob is not None:
        if not expect_crlf and disk == blob:
            return True
        if expect_crlf and b"\0" not in blob and b"\r" not in blob and disk == blob.replace(b"\n", b"\r\n"):
            return True
    return _path_matches_index(worktree, rel, mode, oid, apply_filters=True)


def inspect_worktree(worktree: Path) -> tuple[set[str], set[str], list[str]]:
    """Return (generated_hooks, cache_prefixes, local_change_paths) without exempting tracked lockfiles."""
    status = repo.run(
        "git", "status", "--porcelain", "-z", "--no-renames",
        "--ignored=matching", "--untracked-files=all", cwd=worktree,
    )
    status.check_returncode()
    generated = _generated_hooks(worktree)
    hooks: set[str] = set()
    caches: set[str] = set()
    local: list[str] = []
    seen: set[str] = set()
    for entry in status.stdout.split("\0"):
        if not entry:
            continue
        code, raw = entry[:2], entry[3:]
        is_dir = raw.endswith("/")
        rel = raw.rstrip("/")
        if code == "??" and not is_dir and rel in generated:
            hooks.add(rel)
        elif code == "!!" and _is_known_cache(rel, is_dir):
            caches.add(rel)
        else:
            local.append(rel)
            seen.add(rel)
    all_tracked, hidden_all = _list_index_flags(worktree)
    hidden = [rel for rel in hidden_all if rel not in seen]
    hidden_set = set(hidden)
    ordinary = [rel for rel in dict.fromkeys(all_tracked) if rel not in seen and rel not in hidden_set]
    ignore_mode = (
        os.name != "nt"
        and repo.run("git", "config", "--type=bool", "--get", "core.fileMode", cwd=worktree).stdout.strip() == "false"
    )
    always_filter, text_targets = _converted_index_paths(worktree, ordinary)
    if hidden or ignore_mode or always_filter or text_targets:
        index = _read_index(worktree)
        if index is None:
            local.extend(dict.fromkeys([
                *hidden, *always_filter, *(r for r, _ in text_targets), *(ordinary if ignore_mode else []),
            ]))
        else:
            checked_mode: set[str] = set()
            for rel in hidden:
                checked_mode.add(rel)
                info = index.get(rel)
                if info is None or not _path_matches_index(worktree, rel, info[0], info[1]):
                    local.append(rel)
            for rel in always_filter:
                checked_mode.add(rel)
                info = index.get(rel)
                if info is None or not _path_matches_index(worktree, rel, info[0], info[1], apply_filters=True):
                    local.append(rel)
            if text_targets:
                main_dir = repo._common_path(worktree).parent
                oids = [index[r][1] for r, _ in text_targets if r in index and index[r][0] != "120000"]
                blobs = repo.blob_bytes(main_dir, oids)
                for rel, expect_crlf in text_targets:
                    checked_mode.add(rel)
                    info = index.get(rel)
                    if info is None:
                        local.append(rel)
                    elif info[0] != "120000" and not _text_path_matches(
                        worktree, rel, info[0], info[1], blobs.get(info[1]), expect_crlf,
                    ):
                        local.append(rel)
            if ignore_mode:
                for rel in ordinary:
                    if rel in checked_mode:
                        continue
                    info = index.get(rel)
                    if info is None:
                        local.append(rel)
                    elif info[0] in ("100644", "100755"):
                        path = worktree / rel
                        if path.is_symlink() or not path.is_file() or bool(path.lstat().st_mode & 0o111) != (info[0] == "100755"):
                            local.append(rel)
    return hooks, caches, local


def _read_index(worktree: Path, *, env: dict[str, str] | None = None) -> dict[str, tuple[str, str]] | None:
    """Return {rel: (mode, oid)} for the worktree index, or None if unmerged entries exist."""
    done = repo.run("git", "ls-files", "--stage", "-z", cwd=worktree, env=env)
    if done.returncode:
        return None
    entries: dict[str, tuple[str, str]] = {}
    for line in done.stdout.split("\0"):
        if not line:
            continue
        meta, _, rel = line.partition("\t")
        parts = meta.split()
        if len(parts) != 3 or parts[2] != "0":
            return None
        entries[rel] = (parts[0], parts[1])
    return entries


def _scan_worktree(worktree: Path, hooks: set[str], caches: set[str]) -> dict[str, tuple[str, bytes]]:
    """Collect every non-generated file and symlink in worktree as {rel: (mode, bytes_or_target)}."""
    if _is_junction(worktree):
        raise ValueError("Directory junction at worktree root")
    found: dict[str, tuple[str, bytes]] = {}
    for dirpath, dirnames, filenames in os.walk(worktree, followlinks=False):
        current = Path(dirpath)
        keep_dirs: list[str] = []
        for name in sorted(dirnames):
            full = current / name
            if current == worktree and name == ".git":
                continue
            rel = full.relative_to(worktree).as_posix()
            if _is_junction(full):
                raise ValueError(f"Directory junction at {rel}")
            if _is_known_path(rel, hooks, caches):
                continue
            if name == ".git":
                raise ValueError(f"Nested Git directory at {rel}")
            if full.is_symlink():
                found[rel] = ("120000", os.fsencode(os.readlink(full)))
            else:
                keep_dirs.append(name)
        dirnames[:] = keep_dirs
        for name in sorted(filenames):
            full = current / name
            if current == worktree and name == ".git":
                continue
            rel = full.relative_to(worktree).as_posix()
            if _is_junction(full):
                raise ValueError(f"Directory junction at {rel}")
            if _is_known_path(rel, hooks, caches):
                continue
            if name == ".git":
                raise ValueError(f"Nested Git file at {rel}")
            if full.is_symlink():
                found[rel] = ("120000", os.fsencode(os.readlink(full)))
            elif full.is_file():
                st = full.lstat()
                mode = "100755" if (os.name != "nt" and bool(st.st_mode & 0o111)) else "100644"
                found[rel] = (mode, full.read_bytes())
            else:
                raise ValueError(f"Unsupported special file at {rel}")
    return found


def _blob_oid(stage: Path, data: bytes) -> str:
    done = _git_bytes(["hash-object", "-w", "--no-filters", "--stdin"], cwd=stage, data=data)
    if done.returncode:
        raise ValueError(done.stderr.decode("utf-8", errors="replace").strip() or "git hash-object failed")
    return done.stdout.decode("ascii").strip()


def _fast_sha1(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def _init_with_alternates(target: Path, common_objects: Path, *, bare: bool = False) -> bool:
    cmd = ["git", "init", "--bare", "-q"] if bare else ["git", "init", "-q"]
    if repo.run(*cmd, cwd=target).returncode:
        return False
    alt = (target if bare else target / ".git") / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True, exist_ok=True)
    # Git splits alternates only on LF; CRLF on Windows makes Git append CR to the object path.
    alt.write_bytes((common_objects.as_posix() + "\n").encode("utf-8"))
    return True


def _write_worktree_tree(stage: Path, worktree: Path, head: str, entries: dict[str, tuple[str, bytes]],
                         index_modes: dict[str, str]) -> str:
    with tempfile.TemporaryDirectory(prefix="forge-idx-") as td:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(td) / "index")}
        read = repo.run("git", "read-tree", head, cwd=stage, env=env)
        if read.returncode:
            raise ValueError(_last(read))
        head_entries = _read_index(stage, env=env)
        if head_entries is None:
            raise ValueError("git ls-files failed")
        use_sha1 = len(head) == 40
        updates: list[bytes] = []
        for rel in sorted(head_entries.keys() - entries.keys()):
            updates.append(f"0 {'0' * len(head)}\t{rel}\0".encode("utf-8"))
        for rel, (mode, data) in sorted(entries.items()):
            effective_mode = index_modes.get(rel, mode) if os.name == "nt" and mode != "120000" else mode
            existing = head_entries.get(rel)
            if use_sha1 and existing and existing == (effective_mode, _fast_sha1(data)):
                continue
            if existing and existing[0] == effective_mode and b"$Id:" in data:
                filtered = _git_bytes(["cat-file", "--filters", f"--path={rel}", existing[1]], cwd=worktree)
                if filtered.returncode == 0 and filtered.stdout == data:
                    continue
            oid = _blob_oid(stage, data)
            if existing == (effective_mode, oid):
                continue
            updates.append(f"{effective_mode} {oid}\t{rel}\0".encode("utf-8"))
        if updates:
            upd = _git_bytes(["update-index", "-z", "--index-info"], cwd=stage, data=b"".join(updates), env=env)
            if upd.returncode:
                raise ValueError(upd.stderr.decode("utf-8", errors="replace").strip() or "git update-index failed")
        tree = repo.run("git", "write-tree", cwd=stage, env=env)
        if tree.returncode:
            raise ValueError(_last(tree))
        return tree.stdout.strip()


def _next_copy_dir(main: Path, item: str) -> Path:
    forge_dir = repo.forge_dir(main)
    base = recovery.pending_path(main, item).parent
    _mkdir_private(base, stop_at=forge_dir)
    stamp = repo.now()[:19].replace("-", "").replace(":", "").replace("T", "-")
    for suffix in ("", *(f"-{n}" for n in range(2, 1000))):
        candidate = base / f"saved-{stamp}{suffix}"
        if not candidate.exists():
            candidate.mkdir(mode=0o700, parents=False, exist_ok=False)
            _chmod_private(candidate, 0o700)
            return candidate
    raise OSError(f"Could not allocate recovery directory under {base}")


def _save_copy(main: Path, item: str, branch: str, head: str, worktree: Path,
               merged_head: str | None) -> Path:
    hooks, caches, _ = inspect_worktree(worktree)
    real_index = _read_index(worktree)
    if real_index is None:
        raise ValueError("Worktree has unmerged or unreadable index entries.")
    wt_entries = _scan_worktree(worktree, hooks, caches)

    common = repo._common_path(main)
    common_objects = (common / "objects").resolve()
    wt_git_dir = repo.git("rev-parse", "--path-format=absolute", "--git-dir", cwd=worktree)

    copy_dir = _next_copy_dir(main, item)
    bundle = copy_dir / "snapshot.bundle"
    try:
        # Build all new recovery blobs, trees and commits in an isolated 0700 bare repo so
        # private files never enter the shared Git object database.
        with tempfile.TemporaryDirectory(prefix="forge-bundle-") as td:
            stage = Path(td) / "stage"
            stage.mkdir(mode=0o700)
            if not _init_with_alternates(stage, common_objects, bare=True):
                raise ValueError("git init failed")

            idx_env = {
                **os.environ,
                "GIT_DIR": wt_git_dir,
                "GIT_WORK_TREE": str(worktree),
                "GIT_OBJECT_DIRECTORY": str(stage / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(common_objects),
            }
            idx_tree_run = repo.run("git", "write-tree", cwd=worktree, env=idx_env)
            if idx_tree_run.returncode:
                raise ValueError(_last(idx_tree_run))
            index_tree = idx_tree_run.stdout.strip()
            wt_tree = _write_worktree_tree(stage, worktree, head, wt_entries, {k: v[0] for k, v in real_index.items()})

            commit_env = {**os.environ, **GIT_IDENTITY}
            idx_commit_run = repo.run("git", "commit-tree", index_tree, "-p", head,
                                      "-m", f"Saved staged index for {item}", cwd=stage, env=commit_env)
            if idx_commit_run.returncode:
                raise ValueError(_last(idx_commit_run))
            index_commit = idx_commit_run.stdout.strip()
            wt_commit_run = repo.run("git", "commit-tree", wt_tree, "-p", index_commit,
                                     "-m", f"Saved working tree for {item}", cwd=stage, env=commit_env)
            if wt_commit_run.returncode:
                raise ValueError(_last(wt_commit_run))
            worktree_commit = wt_commit_run.stdout.strip()

            repo.git("update-ref", "refs/recovery/head", head, cwd=stage)
            repo.git("update-ref", "refs/recovery/index", index_commit, cwd=stage)
            repo.git("update-ref", "refs/recovery/worktree", worktree_commit, cwd=stage)

            prereqs: list[str] = []
            landed = plan_records.landed_ref(main)
            mb = repo.run("git", "merge-base", head, landed, cwd=main)
            if mb.returncode == 0 and mb.stdout.strip() and mb.stdout.strip() != head:
                prereqs = [f"^{mb.stdout.strip()}"]
            else:
                parent = repo.run("git", "rev-parse", "--verify", "-q", f"{head}^", cwd=main)
                if parent.returncode == 0 and parent.stdout.strip():
                    prereqs = [f"^{parent.stdout.strip()}"]

            staged_bundle = Path(td) / "snapshot.bundle"
            bundled = repo.run(
                "git", "bundle", "create", str(staged_bundle),
                "refs/recovery/head", "refs/recovery/index", "refs/recovery/worktree",
                *prereqs, cwd=stage,
            )
            if bundled.returncode:
                raise ValueError(_last(bundled))
            _chmod_private(staged_bundle, 0o600)
            shutil.move(str(staged_bundle), str(bundle))
            _chmod_private(bundle, 0o600)

        manifest = {
            "item": item,
            "branch": branch,
            "head": head,
            "merged_head": merged_head,
            "index_commit": index_commit,
            "worktree_commit": worktree_commit,
            "saved_at": repo.now(),
            "original_path": worktree.resolve().as_posix(),
            "bundle": "snapshot.bundle",
        }
        _write_private(copy_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    except Exception:
        shutil.rmtree(copy_dir, ignore_errors=True)
        raise
    return copy_dir


def _bundle_prereqs(bundle: Path) -> list[str] | None:
    """Parse prerequisite commit OIDs from a v2/v3 Git bundle header."""
    prereqs: list[str] = []
    try:
        with bundle.open("rb") as handle:
            first = handle.readline()
            if first not in (b"# v2 git bundle\n", b"# v3 git bundle\n"):
                return None
            while True:
                line = handle.readline()
                if not line:
                    return None
                if line == b"\n":
                    break
                if line.startswith(b"-"):
                    oid = line[1:].split(None, 1)[0].decode("ascii")
                    if not recovery.OID.fullmatch(oid):
                        return None
                    prereqs.append(oid)
    except (OSError, UnicodeDecodeError):
        return None
    return prereqs


def _pack_oids(target: Path) -> set[str] | None:
    """Return every object OID physically stored in the packfiles unpacked into target."""
    idxs = list((target / ".git" / "objects" / "pack").glob("*.idx"))
    if not idxs:
        return None
    oids: set[str] = set()
    for idx in idxs:
        with idx.open("rb") as handle:
            shown = subprocess.run(
                [shutil.which("git") or "git", "show-index"],
                cwd=target, stdin=handle, capture_output=True, text=True,
            )
        if shown.returncode:
            return None
        for line in shown.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                oids.add(parts[1])
    return oids


def _reconstruct_to(main: Path, copy_dir: Path, target: Path) -> tuple[dict[str, Any], dict[str, tuple[str, str]], dict[str, tuple[str, bytes]]] | None:
    """Verify the bundle's pack and prerequisites, then reconstruct into target with documented settings."""
    manifest_path = copy_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        bundle = copy_dir / manifest["bundle"]
        head = manifest["head"]
        index_commit = manifest["index_commit"]
        worktree_commit = manifest["worktree_commit"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not bundle.is_file() or not all(isinstance(v, str) and recovery.OID.fullmatch(v)
                                       for v in (head, index_commit, worktree_commit)):
        return None
    prereqs = _bundle_prereqs(bundle)
    if prereqs is None:
        return None
    landed = plan_records.landed_ref(main)
    for prereq in prereqs:
        if repo.run("git", "merge-base", "--is-ancestor", prereq, landed, cwd=main).returncode:
            return None
    if repo.run("git", "bundle", "verify", str(bundle), cwd=main).returncode:
        return None

    common = repo._common_path(main)
    if not _init_with_alternates(target, (common / "objects").resolve()):
        return None

    # Unbundle runs index-pack --fix-thin so a damaged or truncated pack always fails even when
    # the bundle header is intact or main still holds some objects.
    unbundled = repo.run("git", "bundle", "unbundle", str(bundle), cwd=target)
    if unbundled.returncode:
        return None
    heads = {ref: oid for line in unbundled.stdout.splitlines() if len(pair := line.split()) == 2
             for oid, ref in [pair]}
    if (heads.get("refs/recovery/head") != head
            or heads.get("refs/recovery/index") != index_commit
            or heads.get("refs/recovery/worktree") != worktree_commit):
        return None

    pack_oids = _pack_oids(target)
    if pack_oids is None:
        return None
    needed_run = repo.run(
        "git", "rev-list", "--objects", head, index_commit, worktree_commit,
        *(f"^{oid}" for oid in prereqs), cwd=target,
    )
    if needed_run.returncode:
        return None
    needed_oids = {line.split()[0] for line in needed_run.stdout.splitlines() if line}
    if not needed_oids <= pack_oids:
        return None

    git_cfg = list(RESTORE_GIT_CFG)
    steps = [
        ["git", "update-ref", "refs/heads/recovered", head],
        ["git", *git_cfg, "checkout", "-q", "refs/heads/recovered"],
        ["git", *git_cfg, "read-tree", "--reset", "-u", worktree_commit],
        ["git", "read-tree", "--reset", index_commit],
    ]
    for cmd in steps:
        if repo.run(*cmd, cwd=target).returncode:
            return None
    if repo.run("git", "rev-parse", "HEAD", cwd=target).stdout.strip() != head:
        return None
    idx = _read_index(target)
    if idx is None:
        return None
    wt = _scan_worktree(target, set(), set())
    return manifest, idx, wt


def verify_saved_copy(main: Path, copy_dir: Path, *, source: Path | None = None,
                      expected_head: str | None = None) -> bool:
    """Verify Git history and full index/working-tree reconstruction of a saved copy."""
    if not copy_dir.is_dir():
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="forge-verify-") as td:
            reconstructed = _reconstruct_to(main, copy_dir, Path(td))
            if reconstructed is None:
                return False
            manifest, saved_idx, saved_wt = reconstructed
            if expected_head is not None and manifest["head"] != expected_head:
                return False
            if source is not None:
                hooks, caches, _ = inspect_worktree(source)
                src_idx = _read_index(source)
                if src_idx is None or src_idx != saved_idx:
                    return False
                src_wt = _scan_worktree(source, hooks, caches)
                if src_wt != saved_wt:
                    return False
            return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _checkout_config_args(main: Path) -> list[str]:
    """Match main's effective checkout settings so clean-head comparison agrees with git reset."""
    args: list[str] = []
    for key in ("core.autocrlf", "core.eol", "core.symlinks", "core.filemode"):
        val = repo.run("git", "config", "--get", key, cwd=main)
        if val.returncode == 0 and val.stdout.strip():
            args.extend(["-c", f"{key}={val.stdout.strip()}"])
    return args


def _head_snapshot(main: Path, head: str) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, bytes]]] | None:
    """Reconstruct the clean checkout at head into a temp dir for exact per-path comparison."""
    common = repo._common_path(main)
    with tempfile.TemporaryDirectory(prefix="forge-head-") as td:
        target = Path(td)
        if not _init_with_alternates(target, (common / "objects").resolve()):
            return None
        git_cfg = _checkout_config_args(main)
        if repo.run("git", *git_cfg, "read-tree", "--reset", "-u", head, cwd=target).returncode:
            return None
        idx = _read_index(target)
        if idx is None:
            return None
        return idx, _scan_worktree(target, set(), set())


def _matches_verified_or_head(main: Path, target: Path, head: str,
                              copy_dir: Path | None) -> tuple[bool, set[str], set[str]]:
    """Verify every index and working-tree path matches the verified copy or clean head."""
    try:
        hooks, caches, _ = inspect_worktree(target)
        actual_idx = _read_index(target)
        if actual_idx is None:
            return False, set(), set()
        actual_wt = _scan_worktree(target, hooks, caches)
        head_snap = _head_snapshot(main, head)
        if head_snap is None:
            return False, set(), set()
        head_idx, head_wt = head_snap
        saved_idx: dict[str, tuple[str, str]] | None = None
        saved_wt: dict[str, tuple[str, bytes]] | None = None
        if copy_dir is not None:
            with tempfile.TemporaryDirectory(prefix="forge-cmp-") as td:
                reconstructed = _reconstruct_to(main, copy_dir, Path(td))
                if reconstructed is None or reconstructed[0]["head"] != head:
                    return False, set(), set()
                _, saved_idx, saved_wt = reconstructed
        for actual, head_map, saved_map in ((actual_idx, head_idx, saved_idx), (actual_wt, head_wt, saved_wt)):
            for path in actual.keys() | head_map.keys() | (saved_map.keys() if saved_map is not None else set()):
                allowed = {head_map.get(path)} if saved_map is None else {head_map.get(path), saved_map.get(path)}
                if actual.get(path) not in allowed:
                    return False, set(), set()
        verified_extra = {path for path in actual_wt if path not in head_wt}
        return True, hooks, verified_extra
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, set(), set()

