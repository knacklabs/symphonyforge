"""Verified local-work recovery and unified cleanup for merged worktrees."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forge.workflows import close_remote, plan_records, recovery
from forge.workflows import lane_state as machine
from forge.workflows import repo_runtime as repo
from forge.workflows.worktree_snapshot import (
    GIT_IDENTITY as GIT_IDENTITY,
    RESTORE_GIT_CFG as RESTORE_GIT_CFG,
    _chmod_private as _chmod_private,
    _hidden_index_paths as _hidden_index_paths,
    _is_junction as _is_junction,
    _last as _last,
    _matches_verified_or_head as _matches_verified_or_head,
    _mkdir_private as _mkdir_private,
    _save_copy as _save_copy,
    _unsafe_tree_reason as _unsafe_tree_reason,
    _write_private as _write_private,
    inspect_worktree as inspect_worktree,
    verify_saved_copy as verify_saved_copy,
)


@dataclass
class CleanupResult:
    removed: bool
    saved_copy: Path | None = None
    pending_path: Path | None = None
    leftover_path: Path | None = None
    branch_deleted: bool = False
    branch_error: str = ""
    message: str = ""
    fix: str = ""


def _invalidate_cache(top: Path) -> None:
    from forge.git import transport

    if transport._command_cache is not None:
        common = repo._common_path(top)
        transport._command_cache.pop(("pending recovery", common), None)
        transport._command_cache.pop(("worktree listing", common), None)


def restore_commands(copy_dir: Path, branch: str, target_dir: str = "<restore-dir>") -> list[str]:
    """Documented chained Git commands that restore into a newly created private repository."""
    bundle = repo.quote(str(copy_dir / "snapshot.bundle"))
    restore_branch = f"restore/{branch.replace('/', '-')}"
    is_placeholder = target_dir.startswith("<")
    quoted_dir = target_dir if is_placeholder else repo.quote(target_dir)
    quoted_git_dir = f"{target_dir}/.git" if is_placeholder else repo.quote(str(Path(target_dir) / ".git"))
    git_target = f"git --git-dir={quoted_git_dir} --work-tree={quoted_dir}"
    cfg = " ".join(RESTORE_GIT_CFG)
    if os.name == "nt":
        owner = os.environ.get("USERNAME") or "%USERNAME%"
        owner_grant = repo.quote(f"{owner}:(OI)(CI)F")
        setup = [
            f"mkdir {quoted_dir}",
            f"icacls {quoted_dir} /inheritance:r /grant:r {owner_grant}",
        ]
    else:
        setup = [f"mkdir -m 700 {quoted_dir}"]
    steps = [
        *setup,
        f"git clone -q --shared --no-checkout . {quoted_dir}",
        f"{git_target} fetch {bundle} refs/recovery/head:refs/heads/{restore_branch}",
        f"{git_target} {cfg} checkout -q {restore_branch}",
        f"{git_target} fetch {bundle} refs/recovery/worktree",
        f"{git_target} {cfg} read-tree --reset -u FETCH_HEAD",
        f"{git_target} fetch {bundle} refs/recovery/index",
        f"{git_target} read-tree --reset FETCH_HEAD",
    ]
    if os.name == "nt":
        return [" && ".join(steps)]
    return [f"{steps[0]} \\", *(f"&& {step} \\" for step in steps[1:-1]), f"&& {steps[-1]}"]


def item_for_branch(branch: str, worktree: Path | None = None) -> str | None:
    """Resolve the Forge item key for a branch, if it has one."""
    from forge.git import item_records as task

    if worktree is not None and worktree.is_dir():
        with suppress(OSError, ValueError, repo.Refused, subprocess.SubprocessError):
            found = task.branch_item(branch, worktree)
            if found:
                return found[0]
    items = recovery._items(branch)
    return items[0] if len(items) == 1 else None


def _write_pending(main: Path, item: str, branch: str, head: str,
                   original: Path, moved: Path, copy_dir: Path | None) -> Path:
    forge_dir = repo.forge_dir(main)
    pending = recovery.pending_path(main, item)
    _mkdir_private(pending.parent, stop_at=forge_dir)
    record = {
        "item": item,
        "branch": branch,
        "head": head,
        "original_path": original.resolve().as_posix(),
        "moved_path": moved.resolve().as_posix(),
        "saved_copy": copy_dir.relative_to(pending.parent).as_posix() if copy_dir is not None else None,
    }
    _write_private(pending, json.dumps(record, indent=2) + "\n")
    _invalidate_cache(main)
    return pending


def _has_symlink_ancestor(root: Path, path: Path) -> bool:
    if _is_junction(root):
        return True
    parent = path.parent
    while parent != root and parent.is_relative_to(root):
        if parent.is_symlink() or _is_junction(parent):
            return True
        parent = parent.parent
    return False


def _clear_verified(target: Path, head: str, hooks: set[str], verified_extra: set[str],
                    *, reset_tracked: bool) -> bool:
    for rel in sorted(hooks):
        path = target / rel
        if _has_symlink_ancestor(target, path) or _is_junction(path):
            return False
        if path.is_file() and not path.is_symlink():
            path.unlink(missing_ok=True)
    # Remove verified extra files BEFORE git reset --hard so restoring a tracked directory
    # symlink can never cause subsequent unlinks to follow it outside the worktree.
    for rel in sorted(verified_extra, key=lambda name: (-len(Path(name).parts), name)):
        path = target / rel
        if _has_symlink_ancestor(target, path) or _is_junction(path):
            return False
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        parent = path.parent
        while parent != target and parent.is_relative_to(target):
            if parent.is_symlink() or _is_junction(parent):
                break
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    if reset_tracked:
        hidden = _hidden_index_paths(target)
        if hidden:
            unflag = repo.run("git", "update-index", "--no-assume-unchanged", "--no-skip-worktree",
                              "--", *hidden, cwd=target)
            if unflag.returncode:
                return False
        reset = repo.run("git", "reset", "--hard", "-q", head, cwd=target)
        if reset.returncode:
            return False
    return True


def _delete_branch(main: Path, branch: str, head: str) -> tuple[bool, str]:
    ref = f"refs/heads/{branch}"
    shown = repo.run("git", "show-ref", "--hash", "--verify", ref, cwd=main)
    if shown.returncode != 0 or shown.stdout.strip() != head:
        return True, ""
    deleted = repo.run("git", "branch", "-D", branch, cwd=main)
    if deleted.returncode:
        return False, _last(deleted)
    return True, ""


def _move_worktree(main: Path, src: Path, dst: Path) -> subprocess.CompletedProcess[str]:
    done = repo.run("git", "worktree", "move", str(src), str(dst), cwd=main)
    _invalidate_cache(main)
    return done


def _clear_pending(main: Path, pending: Path) -> None:
    pending.unlink(missing_ok=True)
    _invalidate_cache(main)


def _restore_moved(main: Path, moved: Path, original: Path, scratch: Path,
                   pending: Path | None, *, needs_save: bool) -> tuple[subprocess.CompletedProcess[str], Path | None]:
    restored = _move_worktree(main, moved, original)
    if not restored.returncode:
        with suppress(OSError):
            scratch.rmdir()
        if pending is not None and not needs_save:
            _clear_pending(main, pending)
            pending = None
    return restored, pending


def _registered_entry(main: Path, target: Path) -> dict[str, str] | None:
    resolved = target.resolve()
    for entry in plan_records.live_worktree_entries(main):
        if Path(entry["worktree"]).resolve() == resolved:
            return entry
    return None


def cleanup_merged_worktree(
    top: Path, item: str | None, branch: str, worktree: Path, *,
    merged_head: str | None = None, own_merge: bool = False, locked: bool = False,
) -> CleanupResult:
    """Save and verify local work if present, then safely move and remove a confirmed-merged worktree."""
    from forge.workflows import run_records

    common = repo._common_path(top)
    main = common.parent
    resolved_worktree = worktree.resolve()
    protected = {main.resolve()} if own_merge else {main.resolve(), top.resolve()}
    if not resolved_worktree.exists():
        return CleanupResult(removed=True, message=f"Worktree at {resolved_worktree} was already removed.")
    if resolved_worktree in protected:
        return CleanupResult(removed=False, message=f"Forge kept the active checkout at {resolved_worktree}.")
    if own_merge:
        repo.leave_folder(resolved_worktree, main)
    if (resolved_worktree / ".gitmodules").exists():
        return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} because it has submodules.")
    if reason := _unsafe_tree_reason(resolved_worktree, check_git=False):
        return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} because {reason}.")
    ref = f"refs/heads/{branch}"
    if repo.run("git", "rev-parse", "--symbolic-full-name", "HEAD", cwd=resolved_worktree).stdout.strip() != ref:
        return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} because HEAD moved off {branch}.")
    head = repo.run("git", "show-ref", "--hash", "--verify", "HEAD", cwd=resolved_worktree).stdout.strip()
    if not recovery.OID.fullmatch(head):
        return CleanupResult(removed=False, message=f"Forge could not read HEAD for {resolved_worktree}.")
    if run_records._checkout_in_use(resolved_worktree, ignore_ancestors=own_merge):
        return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} while a program uses it.")

    hooks, caches, local = inspect_worktree(resolved_worktree)
    if reason := _unsafe_tree_reason(resolved_worktree, hooks, caches):
        return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} because {reason}.")
    advanced = merged_head is not None and head != merged_head
    needs_save = bool(local) or advanced
    if needs_save and not item:
        return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} because it has no item record.")

    lock_key = item or branch.partition("/")[2]
    guard = nullcontext(True) if locked else close_remote.worktree_cleanup(main, lock_key, own_merge=own_merge)
    with guard as allowed:
        if not allowed:
            return CleanupResult(removed=False, message=f"Forge kept {resolved_worktree} while another command uses it.")
        copy_dir: Path | None = None
        if needs_save:
            try:
                assert item is not None
                copy_dir = _save_copy(main, item, branch, head, resolved_worktree, merged_head)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return CleanupResult(
                    removed=False,
                    message=f"Forge could not save local work from {resolved_worktree}: {_last(exc)}",
                    fix="check the worktree and run forge doctor --fix",
                )
            if not verify_saved_copy(main, copy_dir, source=resolved_worktree, expected_head=head):
                shutil.rmtree(copy_dir, ignore_errors=True)
                return CleanupResult(
                    removed=False,
                    message=f"Forge could not verify the saved copy of {resolved_worktree}, so it left the folder in place.",
                    fix="check the worktree and run forge doctor --fix",
                )

        scratch = Path(tempfile.mkdtemp(prefix=".forge-tidy-", dir=resolved_worktree.parent))
        moved = scratch / "worktree"
        pending: Path | None = None
        if item:
            pending = _write_pending(main, item, branch, head, resolved_worktree, moved, copy_dir)

        done_move = _move_worktree(main, resolved_worktree, moved)
        if done_move.returncode:
            with suppress(OSError):
                scratch.rmdir()
            return CleanupResult(
                removed=False, saved_copy=copy_dir, pending_path=pending, leftover_path=resolved_worktree,
                message=f"Forge couldn't remove {resolved_worktree}: {_last(done_move)}",
                fix="unlock it or close programs using it, then forge doctor --fix",
            )

        in_use = run_records._checkout_in_use(moved, ignore_ancestors=own_merge)
        head_ok = (
            not (moved / ".gitmodules").exists()
            and not _unsafe_tree_reason(moved, check_git=False)
            and repo.run("git", "rev-parse", "--symbolic-full-name", "HEAD", cwd=moved).stdout.strip() == ref
            and repo.run("git", "show-ref", "--hash", "--verify", "HEAD", cwd=moved).stdout.strip() == head
        )
        matched = False
        moved_hooks: set[str] = set()
        verified_extra: set[str] = set()
        if not in_use and head_ok:
            if needs_save:
                assert copy_dir is not None
                matched = verify_saved_copy(main, copy_dir, source=moved, expected_head=head)
                if matched:
                    matched, moved_hooks, verified_extra = _matches_verified_or_head(main, moved, head, copy_dir)
            else:
                moved_hooks, moved_caches, moved_local = inspect_worktree(moved)
                matched = not moved_local and not _unsafe_tree_reason(moved, moved_hooks, moved_caches)

        if in_use or not head_ok or not matched:
            restored, pending = _restore_moved(main, moved, resolved_worktree, scratch, pending, needs_save=needs_save)
            if not restored.returncode:
                return CleanupResult(
                    removed=False, saved_copy=copy_dir, pending_path=pending, leftover_path=resolved_worktree,
                    message=f"Forge kept {resolved_worktree} because it changed or is still in use.",
                )
            return CleanupResult(
                removed=False, saved_copy=copy_dir, pending_path=pending, leftover_path=moved,
                message=f"Forge kept the worktree at {moved}: {_last(restored)}",
                fix=f"git worktree move {repo.quote(str(moved))} {repo.quote(str(resolved_worktree))}",
            )

        if not _clear_verified(moved, head, moved_hooks, verified_extra, reset_tracked=needs_save):
            return CleanupResult(
                removed=False, saved_copy=copy_dir, pending_path=pending, leftover_path=moved,
                message=f"Forge could not clear verified changes in {moved}.",
                fix="check the worktree and run forge doctor --fix",
            )

        removed = repo.run("git", "-c", "status.showUntrackedFiles=all", "worktree", "remove", str(moved), cwd=main)
        _invalidate_cache(main)
        if removed.returncode:
            registered = _registered_entry(main, moved)
            if registered is not None and moved.exists() and not resolved_worktree.exists():
                restored, pending = _restore_moved(main, moved, resolved_worktree, scratch, pending, needs_save=needs_save)
                if not restored.returncode:
                    return CleanupResult(
                        removed=False, saved_copy=copy_dir, pending_path=pending, leftover_path=resolved_worktree,
                        message=f"Forge couldn't remove {resolved_worktree}: {_last(removed)}",
                        fix="unlock it or close programs using it, then forge doctor --fix",
                    )
            leftover = moved if moved.exists() else resolved_worktree
            return CleanupResult(
                removed=False, saved_copy=copy_dir, pending_path=pending, leftover_path=leftover,
                message=f"Forge couldn't remove {leftover}: {_last(removed)}",
                fix=f"close any program using {leftover}, then forge doctor --fix",
            )

        with suppress(OSError):
            scratch.rmdir()
        branch_ok, branch_err = _delete_branch(main, branch, head)
        if pending is not None:
            both_gone = not resolved_worktree.exists() and not moved.exists()
            copy_ok = copy_dir is None or verify_saved_copy(main, copy_dir, expected_head=head)
            if both_gone and copy_ok:
                _clear_pending(main, pending)
                pending = None
        return CleanupResult(
            removed=True, saved_copy=copy_dir, pending_path=pending,
            branch_deleted=branch_ok, branch_error=branch_err,
        )


def finish_pending(top: Path, record: dict[str, Any], *, report=None) -> bool:
    """Retry a pending cleanup record under the existing checkout protection and cleanup lock."""
    from forge.workflows import run_records

    item = record.get("item")
    if not isinstance(item, str) or not repo.ITEM.fullmatch(item):
        return False
    valid = recovery.pending_cleanups(top).get(item)
    if valid != record:
        return False
    common = repo._common_path(top)
    main = common.parent
    pending = recovery.pending_path(main, item)
    if not pending.is_file():
        return False

    branch = record["branch"]
    head = record["head"]
    original = Path(record["original_path"])
    moved = Path(record["moved_path"])
    saved_rel = record["saved_copy"]
    copy_dir = (pending.parent / saved_rel) if saved_rel is not None else None
    saved_note = f" Saved local work is at {copy_dir}." if copy_dir is not None else ""
    protected = {main.resolve(), top.resolve()}

    with close_remote.worktree_cleanup(main, item) as allowed:
        if not allowed:
            return False
        if original.resolve() in protected or moved.resolve() in protected:
            return False
        live = {Path(folder).resolve() for run in machine.entries()
                if (folder := run.get("checkout_root") or run.get("repo"))}
        if original.resolve() in live or moved.resolve() in live:
            return False
        if copy_dir is not None and not verify_saved_copy(main, copy_dir, expected_head=head):
            if report is not None:
                report(f"Forge could not verify the saved copy for {item} at {copy_dir}.",
                       "check the saved copy and worktree before removing anything")
            return False

        if not original.exists() and not moved.exists():
            _delete_branch(main, branch, head)
            _clear_pending(main, pending)
            return True

        existing = [path for path in (moved, original) if path.exists()]
        entries = {Path(e["worktree"]).resolve(): e for e in plan_records.live_worktree_entries(main)}
        unregistered = [path for path in existing if path.resolve() not in entries]
        if unregistered:
            leftover = unregistered[0]
            if report is not None:
                report(f"Forge kept an unregistered leftover folder for {item} at {leftover}.{saved_note}",
                       f"check the saved copy and remove {leftover} when ready")
            return False

        ref = f"refs/heads/{branch}"
        for target in existing:
            entry = entries[target.resolve()]
            if entry.get("branch") != ref or entry.get("HEAD") != head:
                return False
            if (target / ".gitmodules").exists() or _unsafe_tree_reason(target, check_git=False) or run_records._checkout_in_use(target):
                return False
            ok, hooks, verified_extra = _matches_verified_or_head(main, target, head, copy_dir)
            if not ok:
                return False
            remove_at = target
            if target.resolve() == original.resolve():
                moved.parent.mkdir(parents=True, exist_ok=True)
                mv = _move_worktree(main, original, moved)
                if mv.returncode:
                    if report is not None:
                        report(f"Forge couldn't remove {original}: {_last(mv)}.{saved_note}",
                               "unlock it or close programs using it, then forge doctor --fix")
                    return False
                ok = False
                if not _unsafe_tree_reason(moved, check_git=False) and not run_records._checkout_in_use(moved):
                    ok, hooks, verified_extra = _matches_verified_or_head(main, moved, head, copy_dir)
                if not ok:
                    _move_worktree(main, moved, original)
                    return False
                remove_at = moved

            if not _clear_verified(remove_at, head, hooks, verified_extra, reset_tracked=copy_dir is not None):
                return False
            removed = repo.run("git", "-c", "status.showUntrackedFiles=all", "worktree", "remove",
                               str(remove_at), cwd=main)
            _invalidate_cache(main)
            if removed.returncode:
                if report is not None:
                    report(f"Forge couldn't remove {remove_at}: {_last(removed)}.{saved_note}",
                           f"close any program using {remove_at}, then forge doctor --fix")
                return False
            if remove_at.parent.name.startswith(".forge-tidy-"):
                with suppress(OSError):
                    remove_at.parent.rmdir()

        if not original.exists() and not moved.exists():
            _delete_branch(main, branch, head)
            if copy_dir is None or verify_saved_copy(main, copy_dir, expected_head=head):
                _clear_pending(main, pending)
                return True
        return False

