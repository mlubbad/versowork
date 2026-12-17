"""Persistent Per-Session Git Worktrees, 4-Gate Preflight, & Hook-Safe Git/PR Flow (SKY-1178).

Implements the Council-approved ``Worktree-as-a-Transaction`` architecture:
1. Per-repository ``threading.RLock`` keyed by ``--git-common-dir`` prevents ``.git/index.lock``
   and ``config.lock`` contention when parallel agents or 2-model Arena runs provision or
   clean up worktrees simultaneously.
2. Deterministic CRC32 port allocation with live local-socket availability probing prevents
   port collisions across concurrent worktrees.
3. 4-Gate ``preflight`` audit before merge or removal:
   - Gate 1: Dirty / untracked working tree files
   - Gate 2: Gitignored vault files (``.env*``, ``.dev.vars``, ``*.db``, ``*.sqlite``) backed up
     before ``git worktree remove`` can wipe them
   - Gate 3: Unmerged commits ahead of base branch
   - Gate 4: 3-way conflict detection via ``git merge-tree --write-tree`` prior to merge
4. Hook-respecting ``commit_worktree``: runs ``git commit`` WITHOUT ``--no-verify`` so repository
   ``pre-commit`` and ``commit-msg`` hooks are honored; hook failures return structured output.
"""
from __future__ import annotations

import difflib
import fnmatch
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any

from .. import jsonstore, workspace_registry
from .proposals import ProposalStore
from .workspace_ops import SKIP_DIRS, is_protected_path

DEFAULT_PROTECTED_GLOBS = tuple(workspace_registry._DEFAULT_PROTECTED)

_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.RLock] = {}

_VAULT_PATTERNS = (".env", ".env.*", ".dev.vars", "*.db", "*.sqlite", "*.sqlite3")


class WorktreeError(RuntimeError):
    """Base error for worktree lifecycle failures."""


class WorktreeCleanupBlockedError(WorktreeError):
    def __init__(self, message: str, preflight: dict[str, Any]):
        super().__init__(message)
        self.preflight = preflight


class WorktreeMergeConflictError(WorktreeError):
    def __init__(self, message: str, conflicts: list[str], raw_output: str = ""):
        super().__init__(message)
        self.conflicts = conflicts
        self.raw_output = raw_output


def _git(cwd: Path, args: list[str], *, check: bool = False, timeout: int = 30, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    run_env["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        run_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=run_env,
    )


def get_repo_lock(repo_path: str | Path) -> threading.RLock:
    """Return a process-wide RLock shared by all worktrees belonging to the same Git repository."""
    p = Path(repo_path).resolve()
    res = _git(p, ["rev-parse", "--git-common-dir"])
    if res.returncode == 0 and res.stdout.strip():
        common = (p / res.stdout.strip()).resolve()
        key = str(common)
    else:
        key = str(p)
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _REPO_LOCKS[key] = lock
        return lock


def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def allocate_worktree_port(seed: str, reserved_ports: set[int] | None = None) -> int:
    """Allocate a deterministic CRC32 port in [20000, 55999] with busy-socket increment fallback."""
    reserved = reserved_ports or set()
    base = 20000 + (zlib.crc32(seed.encode("utf-8")) % 36000)
    for offset in range(256):
        candidate = 20000 + ((base - 20000 + offset) % 36000)
        if candidate in reserved:
            continue
        if _is_port_free(candidate):
            return candidate
    return base


def _slugify_branch_token(label: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", (label or "").strip().lower()).strip("-._")
    return (cleaned[:32] or "session").strip("-._") or "session"


def _matches_vault_file(rel_posix: str) -> bool:
    name = Path(rel_posix).name
    for pat in _VAULT_PATTERNS:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def snapshot_workspace_files(
    root: str | Path,
    *,
    protected_globs: list[str] | None = None,
) -> dict[str, bytes]:
    """Capture an in-memory map of ``{rel_posix_path: raw_bytes}`` for all non-protected
    workspace files (excluding ``SKIP_DIRS`` and ``.git``) up to 2 MiB per file."""
    r = Path(root).resolve()
    globs = protected_globs if protected_globs is not None else list(DEFAULT_PROTECTED_GLOBS)
    snap: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(r):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and d != ".git"]
        dp = Path(dirpath)
        for fn in filenames:
            if fn == ".git":
                continue
            full = dp / fn
            if full.is_symlink():
                continue
            rel = full.relative_to(r).as_posix()
            if is_protected_path(rel, globs):
                continue
            try:
                if full.stat().st_size <= 2 * 1024 * 1024:
                    snap[rel] = full.read_bytes()
            except OSError:
                continue
    return snap


def overlay_workspace_dirty_files(
    parent_root: str | Path,
    worktree_root: str | Path,
    *,
    protected_globs: list[str] | None = None,
) -> None:
    """Sync uncommitted non-protected working-tree edits from ``parent_root`` into a fresh
    ``worktree_root`` so sandboxed CLI harnesses and Arena contenders operate on the user's
    live workspace state rather than reverting dirty uncommitted files back to ``HEAD``."""
    p_root = Path(parent_root).resolve()
    w_root = Path(worktree_root).resolve()
    globs = protected_globs if protected_globs is not None else list(DEFAULT_PROTECTED_GLOBS)
    st = _git(p_root, ["status", "--porcelain", "-uall"])
    if st.returncode != 0:
        return
    for raw_ln in (st.stdout or "").splitlines():
        if len(raw_ln) < 4:
            continue
        code = raw_ln[:2]
        rel = raw_ln[3:].strip().strip('"')
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip().strip('"')
        if not rel or is_protected_path(rel, globs):
            continue
        src = (p_root / rel).resolve()
        dst = (w_root / rel).resolve()
        try:
            src.relative_to(p_root)
            dst.relative_to(w_root)
        except ValueError:
            continue
        if "D" in code and not src.exists():
            if dst.is_file():
                dst.unlink(missing_ok=True)
        elif src.is_file() and not src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def extract_edits_from_snapshot(
    before_snap: dict[str, bytes],
    after_root: str | Path,
    *,
    protected_globs: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Compute ``ProposalStore`` edits strictly for files mutated between ``before_snap``
    and ``after_root`` so pre-existing dirty user files that the agent never touched are
    never reverted or included in the proposal."""
    after_snap = snapshot_workspace_files(after_root, protected_globs=protected_globs)
    all_paths = sorted(set(before_snap) | set(after_snap))
    edits: list[dict[str, Any]] = []
    added_lines = 0
    deleted_lines = 0

    for rel in all_paths:
        b_bytes = before_snap.get(rel)
        a_bytes = after_snap.get(rel)
        if b_bytes == a_bytes:
            continue
        if b_bytes is not None and a_bytes is None:
            try:
                old_txt = b_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            deleted_lines += len(old_txt.splitlines())
            edits.append({"op": "delete", "path": rel})
        elif b_bytes is None and a_bytes is not None:
            try:
                new_txt = a_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            added_lines += len(new_txt.splitlines())
            edits.append({"op": "create", "path": rel, "content": new_txt})
        elif b_bytes is not None and a_bytes is not None:
            try:
                old_txt = b_bytes.decode("utf-8")
                new_txt = a_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                a=old_txt.splitlines(), b=new_txt.splitlines(), autojunk=False
            ).get_opcodes():
                if tag in ("replace", "delete"):
                    deleted_lines += i2 - i1
                if tag in ("replace", "insert"):
                    added_lines += j2 - j1
            edits.append({"op": "modify", "path": rel, "content": new_txt})

    stats = {
        "changed_files": len(edits),
        "added_lines": added_lines,
        "deleted_lines": deleted_lines,
        "total_delta_lines": added_lines + deleted_lines,
    }
    return edits, stats


def extract_edits_between_trees(
    base_root: str | Path,
    target_root: str | Path,
    *,
    protected_globs: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Compare ``target_root`` against ``base_root`` and build structured ``ProposalStore`` edits
    (``create``, ``modify``, ``delete``) plus diff metrics (``changed_files``, ``added_lines``,
    ``deleted_lines``). Protected files and ``.git`` internals are strictly excluded."""
    b_root = Path(base_root).resolve()
    t_root = Path(target_root).resolve()
    globs = protected_globs if protected_globs is not None else list(DEFAULT_PROTECTED_GLOBS)

    def _collect(root: Path) -> dict[str, Path]:
        found: dict[str, Path] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and d != ".git"]
            dp = Path(dirpath)
            for fn in filenames:
                if fn == ".git":
                    continue
                full = dp / fn
                if full.is_symlink():
                    continue
                rel = full.relative_to(root).as_posix()
                if is_protected_path(rel, globs):
                    continue
                found[rel] = full
        return found

    base_files = _collect(b_root)
    target_files = _collect(t_root)
    all_paths = sorted(set(base_files) | set(target_files))

    edits: list[dict[str, Any]] = []
    added_lines = 0
    deleted_lines = 0

    for rel in all_paths:
        in_base = rel in base_files
        in_target = rel in target_files
        if in_base and not in_target:
            try:
                old_txt = base_files[rel].read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            deleted_lines += len(old_txt.splitlines())
            edits.append({"op": "delete", "path": rel})
        elif not in_base and in_target:
            try:
                new_txt = target_files[rel].read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            added_lines += len(new_txt.splitlines())
            edits.append({"op": "create", "path": rel, "content": new_txt})
        else:
            b_bytes = base_files[rel].read_bytes()
            t_bytes = target_files[rel].read_bytes()
            if b_bytes == t_bytes:
                continue
            try:
                old_txt = b_bytes.decode("utf-8")
                new_txt = t_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                a=old_txt.splitlines(), b=new_txt.splitlines(), autojunk=False
            ).get_opcodes():
                if tag in ("replace", "delete"):
                    deleted_lines += i2 - i1
                if tag in ("replace", "insert"):
                    added_lines += j2 - j1
            edits.append({"op": "modify", "path": rel, "content": new_txt})

    stats = {
        "changed_files": len(edits),
        "added_lines": added_lines,
        "deleted_lines": deleted_lines,
        "total_delta_lines": added_lines + deleted_lines,
    }
    return edits, stats


class WorktreeManager:
    """Manages persistent and ephemeral session Git worktrees for VersoWork Code."""

    def __init__(self, data_root: Path):
        self.data_root = Path(data_root).resolve()
        self.worktrees_dir = self.data_root / "session_worktrees"
        self.vault_dir = self.data_root / "worktree_vault"
        self.store_path = self.data_root / "session_worktrees.json"
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self._meta_lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        return jsonstore.load_json(self.store_path, {"worktrees": []})

    def _save(self, data: dict[str, Any]) -> None:
        jsonstore.save_json(self.store_path, data)

    def _reserved_ports(self) -> set[int]:
        return {
            int(w["port"])
            for w in self._load().get("worktrees", [])
            if w.get("status") == "active" and w.get("port")
        }

    def create_worktree(
        self,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        label: str = "",
        session_id: str | None = None,
        base_ref: str | None = None,
        register_workspace: bool = True,
    ) -> dict[str, Any]:
        root = Path(workspace_root).resolve()
        chk = _git(root, ["rev-parse", "--show-toplevel"])
        if chk.returncode != 0:
            raise WorktreeError(f"Workspace is not a Git repository: {root}")
        git_top = Path(chk.stdout.strip()).resolve()
        # Capture relative subdir inside git toplevel if workspace was a subfolder
        rel_sub = root.relative_to(git_top).as_posix() if root != git_top else ""

        repo_lock = get_repo_lock(git_top)
        with repo_lock:
            br_res = _git(git_top, ["rev-parse", "--abbrev-ref", "HEAD"])
            cur_branch = br_res.stdout.strip() if br_res.returncode == 0 else "HEAD"
            target_base = (base_ref or cur_branch or "HEAD").strip()
            head_res = _git(git_top, ["rev-parse", target_base])
            if head_res.returncode != 0:
                raise WorktreeError(f"Cannot resolve base ref {target_base!r}: {head_res.stderr.strip()}")
            base_commit = head_res.stdout.strip()

            wt_id = f"wt_{uuid.uuid4().hex[:10]}"
            slug = _slugify_branch_token(label or session_id or "task")
            branch_name = f"vw/{slug}-{wt_id[-6:]}"
            wt_top = self.worktrees_dir / workspace_id / wt_id
            wt_top.parent.mkdir(parents=True, exist_ok=True)

            add_res = _git(git_top, ["worktree", "add", "-b", branch_name, str(wt_top), base_commit], timeout=60)
            if add_res.returncode != 0:
                raise WorktreeError(f"git worktree add failed: {add_res.stderr.strip() or add_res.stdout.strip()}")

            # Copy non-secret env templates (.env.example / .env.template) if present; NEVER symlink .env secrets
            for tpl_name in (".env.example", ".env.template"):
                src_tpl = git_top / tpl_name
                dst_tpl = wt_top / tpl_name
                if src_tpl.is_file() and not dst_tpl.exists():
                    shutil.copy2(src_tpl, dst_tpl)

            wt_effective_root = (wt_top / rel_sub).resolve() if rel_sub and rel_sub != "." else wt_top.resolve()
            wt_ws_id: str | None = None
            if register_workspace:
                reg = workspace_registry.register(str(wt_effective_root))
                wt_ws_id = reg["id"]

            with self._meta_lock:
                port = allocate_worktree_port(f"{workspace_id}:{wt_id}:{branch_name}", self._reserved_ports())
                entry = {
                    "id": wt_id,
                    "parent_workspace_id": workspace_id,
                    "parent_root": str(root),
                    "git_toplevel": str(git_top),
                    "worktree_toplevel": str(wt_top),
                    "worktree_root": str(wt_effective_root),
                    "worktree_workspace_id": wt_ws_id,
                    "branch": branch_name,
                    "base_branch": cur_branch if cur_branch != "HEAD" else target_base,
                    "base_commit": base_commit,
                    "port": port,
                    "label": label or slug,
                    "session_id": session_id,
                    "status": "active",
                    "created_at": time.time(),
                }
                data = self._load()
                data["worktrees"].append(entry)
                self._save(data)
            return self._enrich(entry)

    def _find_raw(self, wt_id: str, workspace_id: str | None = None) -> dict[str, Any]:
        for w in self._load().get("worktrees", []):
            if w["id"] == wt_id:
                if workspace_id and w.get("parent_workspace_id") != workspace_id:
                    raise FileNotFoundError(f"worktree {wt_id} does not belong to workspace {workspace_id}")
                return w
        raise FileNotFoundError(f"worktree not found: {wt_id}")

    def _enrich(self, entry: dict[str, Any]) -> dict[str, Any]:
        out = dict(entry)
        wt_top = Path(entry["worktree_toplevel"])
        if entry.get("status") != "active" or not wt_top.is_dir():
            out["dirty_count"] = 0
            out["ahead_commits"] = 0
            return out
        st = _git(wt_top, ["status", "--porcelain", "-uall"])
        dirty_lines = [ln for ln in (st.stdout or "").splitlines() if ln.strip()]
        out["dirty_count"] = len(dirty_lines)
        base_ref = entry.get("base_branch") or entry.get("base_commit") or "HEAD"
        rev = _git(wt_top, ["rev-list", "--count", f"{base_ref}..HEAD"])
        try:
            out["ahead_commits"] = int((rev.stdout or "0").strip()) if rev.returncode == 0 else 0
        except ValueError:
            out["ahead_commits"] = 0
        return out

    def list_worktrees(self, workspace_id: str, *, include_removed: bool = False) -> list[dict[str, Any]]:
        items = [
            w
            for w in self._load().get("worktrees", [])
            if w.get("parent_workspace_id") == workspace_id
            and (include_removed or w.get("status") == "active")
        ]
        items.sort(key=lambda x: float(x.get("created_at") or 0), reverse=True)
        return [self._enrich(w) for w in items]

    def get_worktree(self, wt_id: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._enrich(self._find_raw(wt_id, workspace_id))

    def preflight(self, wt_id: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Run the 4-Gate Orca Worktree Preflight Audit before merge or cleanup."""
        entry = self._find_raw(wt_id, workspace_id)
        wt_top = Path(entry["worktree_toplevel"])
        git_top = Path(entry["git_toplevel"])
        if not wt_top.is_dir():
            return {
                "worktree_id": wt_id,
                "exists": False,
                "gate1_clean": True,
                "dirty_files": [],
                "gate2_vault_files": [],
                "gate3_merged": True,
                "unmerged_commits": 0,
                "gate4_conflict_free": True,
                "conflict_files": [],
                "safe_to_remove": True,
            }

        with get_repo_lock(git_top):
            # Gate 1 + Gate 2: status including untracked & ignored files
            st = _git(wt_top, ["status", "--porcelain", "--ignored", "-uall"])
            dirty_files: list[str] = []
            vault_files: list[str] = []
            for raw_ln in (st.stdout or "").splitlines():
                if not raw_ln.strip():
                    continue
                code = raw_ln[:2]
                rel_p = raw_ln[3:].strip().strip('"')
                if code == "!!":
                    if _matches_vault_file(rel_p):
                        vault_files.append(rel_p)
                else:
                    dirty_files.append(rel_p)
                    if _matches_vault_file(rel_p):
                        vault_files.append(rel_p)

            # Gate 3: unmerged commits relative to base_branch (or base_commit)
            base_ref = entry.get("base_branch") or entry.get("base_commit")
            chk_base = _git(git_top, ["rev-parse", "--verify", str(base_ref)])
            if chk_base.returncode != 0:
                base_ref = entry["base_commit"]
            rev = _git(wt_top, ["rev-list", "--count", f"{base_ref}..{entry['branch']}"])
            try:
                unmerged = int((rev.stdout or "0").strip()) if rev.returncode == 0 else 0
            except ValueError:
                unmerged = 0

            # Gate 4: 3-way conflict prediction via git merge-tree --write-tree
            conflict_files: list[str] = []
            mt = _git(git_top, ["merge-tree", "--write-tree", str(base_ref), entry["branch"]])
            conflict_free = mt.returncode == 0
            if not conflict_free:
                for ln in (mt.stdout + "\n" + mt.stderr).splitlines():
                    if ln.startswith("CONFLICT "):
                        m = re.search(r"Merge conflict in (.+)$", ln)
                        conflict_files.append(m.group(1).strip() if m else ln.strip())
                if not conflict_files:
                    conflict_files.append("3-way merge conflict detected")

            gate1_clean = len(dirty_files) == 0
            gate3_merged = unmerged == 0
            return {
                "worktree_id": wt_id,
                "branch": entry["branch"],
                "base_branch": base_ref,
                "exists": True,
                "gate1_clean": gate1_clean,
                "dirty_files": dirty_files,
                "gate2_vault_files": sorted(set(vault_files)),
                "gate3_merged": gate3_merged,
                "unmerged_commits": unmerged,
                "gate4_conflict_free": conflict_free,
                "conflict_files": conflict_files,
                "safe_to_remove": gate1_clean and gate3_merged,
            }

    def commit_worktree(
        self,
        wt_id: str,
        *,
        message: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage non-protected changes and run ``git commit`` WITHOUT ``--no-verify`` so
        ``pre-commit`` and ``commit-msg`` hooks execute faithfully."""
        msg = (message or "").strip()
        if not msg:
            raise ValueError("Commit message is required")
        entry = self._find_raw(wt_id, workspace_id)
        wt_top = Path(entry["worktree_toplevel"])
        if not wt_top.is_dir():
            raise FileNotFoundError(f"Worktree directory missing: {wt_top}")

        parent_ws = workspace_registry.get(entry["parent_workspace_id"]) or {}
        protected_globs = parent_ws.get("protected") or list(DEFAULT_PROTECTED_GLOBS)

        with get_repo_lock(entry["git_toplevel"]):
            _git(wt_top, ["add", "-A"])
            # Unstage any protected files so .env / keys are NEVER committed accidentally
            staged = _git(wt_top, ["diff", "--cached", "--name-only"])
            for rel in (staged.stdout or "").splitlines():
                rel_clean = rel.strip()
                if rel_clean and is_protected_path(rel_clean, protected_globs):
                    _git(wt_top, ["reset", "HEAD", "--", rel_clean])

            rem_staged = _git(wt_top, ["diff", "--cached", "--name-only"])
            staged_files = [ln.strip() for ln in (rem_staged.stdout or "").splitlines() if ln.strip()]
            if not staged_files:
                return {
                    "ok": False,
                    "status": "nothing_to_commit",
                    "worktree_id": wt_id,
                    "output": "No non-protected changes staged to commit.",
                }

            # Explicitly run git commit WITHOUT --no-verify (respects pre-commit & commit-msg hooks!)
            commit_env = {
                "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "VersoWork Developer"),
                "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "dev@versowork.local"),
                "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "VersoWork Developer"),
                "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "dev@versowork.local"),
            }
            c_res = _git(wt_top, ["commit", "-m", msg], timeout=90, env=commit_env)
            combined = ((c_res.stdout or "") + "\n" + (c_res.stderr or "")).strip()
            if c_res.returncode != 0:
                return {
                    "ok": False,
                    "status": "hook_or_commit_failed",
                    "exit_code": c_res.returncode,
                    "worktree_id": wt_id,
                    "output": combined,
                }
            sha_res = _git(wt_top, ["rev-parse", "HEAD"])
            return {
                "ok": True,
                "status": "committed",
                "commit_sha": sha_res.stdout.strip(),
                "committed_files": staged_files,
                "worktree_id": wt_id,
                "branch": entry["branch"],
                "output": combined,
            }

    def integrate_worktree(
        self,
        wt_id: str,
        *,
        mode: str = "proposal",
        workspace_id: str | None = None,
        proposal_store: ProposalStore | None = None,
        title: str = "",
        body: str = "",
        draft: bool = False,
    ) -> dict[str, Any]:
        """Integrate a session worktree via:
        - ``proposal``: convert net changes vs parent workspace into a staged Per-Hunk Proposal
        - ``merge``: verify Gate 4 (``git merge-tree``) + clean parent branch, then merge into base
        - ``pr``: push branch to ``origin`` and create a GitHub PR via ``gh pr create`` (hook-safe)
        """
        entry = self._find_raw(wt_id, workspace_id)
        parent_root = Path(entry["parent_root"]).resolve()
        wt_root = Path(entry["worktree_root"]).resolve()
        git_top = Path(entry["git_toplevel"]).resolve()
        wt_top = Path(entry["worktree_toplevel"]).resolve()
        parent_ws = workspace_registry.get(entry["parent_workspace_id"]) or {}
        protected_globs = parent_ws.get("protected") or list(DEFAULT_PROTECTED_GLOBS)

        clean_mode = (mode or "proposal").strip().lower()
        if clean_mode == "proposal":
            if proposal_store is None:
                raise ValueError("proposal_store is required for mode='proposal'")
            edits, stats = extract_edits_between_trees(parent_root, wt_root, protected_globs=protected_globs)
            if not edits:
                raise ValueError("Worktree has no file differences against the base workspace.")
            prop = proposal_store.create_proposal(
                workspace_id=entry["parent_workspace_id"],
                workspace_root=parent_root,
                edits=edits,
                summary=title.strip() or f"Worktree {entry['branch']} ({stats['changed_files']} file(s))",
                session_id=entry.get("session_id"),
                protected_globs=protected_globs,
            )
            return {"ok": True, "mode": "proposal", "proposal": prop, "stats": stats}

        if clean_mode == "merge":
            with get_repo_lock(git_top):
                pf = self.preflight(wt_id, workspace_id=workspace_id)
                if not pf["gate1_clean"]:
                    raise WorktreeError(
                        f"Commit or discard uncommitted files in worktree {entry['branch']} before merging: {pf['dirty_files']}"
                    )
                if pf["unmerged_commits"] == 0:
                    raise ValueError(f"Branch {entry['branch']} has 0 new commits to merge into {pf['base_branch']}.")
                if not pf["gate4_conflict_free"]:
                    raise WorktreeMergeConflictError(
                        f"3-way merge conflict predicted against {pf['base_branch']}",
                        conflicts=pf["conflict_files"],
                    )
                parent_st = _git(git_top, ["status", "--porcelain", "-uno"])
                if (parent_st.stdout or "").strip():
                    raise WorktreeError(
                        "Primary repository checkout has uncommitted tracked modifications; commit or stash them or use mode='proposal'."
                    )
                cur_br = _git(git_top, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
                if entry.get("base_branch") and cur_br != entry["base_branch"]:
                    raise WorktreeError(
                        f"Primary checkout is on branch {cur_br!r}, expected {entry['base_branch']!r}."
                    )
                merge_env = {
                    "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "VersoWork Developer"),
                    "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "dev@versowork.local"),
                    "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "VersoWork Developer"),
                    "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "dev@versowork.local"),
                }
                m_res = _git(
                    git_top,
                    ["merge", "--no-ff", entry["branch"], "-m", title.strip() or f"Merge {entry['branch']}"],
                    timeout=60,
                    env=merge_env,
                )
                if m_res.returncode != 0:
                    _git(git_top, ["merge", "--abort"])
                    raise WorktreeMergeConflictError(
                        f"Merge failed: {m_res.stderr.strip() or m_res.stdout.strip()}",
                        conflicts=pf["conflict_files"],
                        raw_output=m_res.stdout + "\n" + m_res.stderr,
                    )
                merged_sha = _git(git_top, ["rev-parse", "HEAD"]).stdout.strip()
                return {
                    "ok": True,
                    "mode": "merge",
                    "merged_commit": merged_sha,
                    "branch": entry["branch"],
                    "base_branch": cur_br,
                }

        if clean_mode == "pr":
            with get_repo_lock(git_top):
                pf = self.preflight(wt_id, workspace_id=workspace_id)
                if not pf["gate1_clean"]:
                    raise WorktreeError("Commit pending files in the worktree before creating a Pull Request.")
                if pf["unmerged_commits"] == 0:
                    raise ValueError("Commit at least one change before creating a Pull Request.")
                rem = _git(wt_top, ["remote", "get-url", "origin"])
                if rem.returncode != 0 or not rem.stdout.strip():
                    raise WorktreeError("No 'origin' Git remote configured on this repository.")
                gh_bin = shutil.which("gh")
                if not gh_bin:
                    raise WorktreeError("GitHub CLI ('gh') is not installed on PATH.")
                push_res = _git(wt_top, ["push", "-u", "origin", entry["branch"]], timeout=60)
                if push_res.returncode != 0:
                    raise WorktreeError(f"git push failed: {push_res.stderr.strip() or push_res.stdout.strip()}")
                pr_cmd = [
                    gh_bin,
                    "pr",
                    "create",
                    "--head",
                    entry["branch"],
                    "--base",
                    str(entry["base_branch"]),
                    "--title",
                    title.strip() or f"{entry['label']} ({entry['branch']})",
                    "--body",
                    body or f"Created from VersoWork isolated worktree `{entry['branch']}`.",
                ]
                if draft:
                    pr_cmd.append("--draft")
                pr_res = subprocess.run(pr_cmd, cwd=str(wt_top), capture_output=True, text=True, timeout=60)
                if pr_res.returncode != 0:
                    raise WorktreeError(f"gh pr create failed: {pr_res.stderr.strip() or pr_res.stdout.strip()}")
                return {
                    "ok": True,
                    "mode": "pr",
                    "pr_url": pr_res.stdout.strip().splitlines()[-1] if pr_res.stdout.strip() else "",
                    "branch": entry["branch"],
                    "draft": draft,
                }

        raise ValueError(f"Unsupported integration mode: {mode!r}")

    def remove_worktree(
        self,
        wt_id: str,
        *,
        workspace_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run the 4-Gate preflight check, back up any gitignored vault files, and remove the worktree."""
        entry = self._find_raw(wt_id, workspace_id)
        git_top = Path(entry["git_toplevel"])
        wt_top = Path(entry["worktree_toplevel"])

        with get_repo_lock(git_top):
            pf = self.preflight(wt_id, workspace_id=workspace_id)
            if pf["exists"] and not pf["safe_to_remove"] and not force:
                reasons: list[str] = []
                if not pf["gate1_clean"]:
                    reasons.append(f"{len(pf['dirty_files'])} uncommitted file(s)")
                if not pf["gate3_merged"]:
                    reasons.append(f"{pf['unmerged_commits']} unmerged commit(s)")
                raise WorktreeCleanupBlockedError(
                    f"Refusing to remove worktree {entry['branch']} ({', '.join(reasons)}). Pass force=true to discard.",
                    preflight=pf,
                )

            backed_up: list[str] = []
            if pf["exists"] and pf["gate2_vault_files"]:
                dest_vault = self.vault_dir / wt_id
                dest_vault.mkdir(parents=True, exist_ok=True)
                for rel_v in pf["gate2_vault_files"]:
                    src_v = (wt_top / rel_v).resolve()
                    try:
                        src_v.relative_to(wt_top.resolve())
                    except ValueError:
                        continue
                    if src_v.is_file():
                        dst_v = dest_vault / rel_v
                        dst_v.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_v, dst_v)
                        backed_up.append(rel_v)

            if wt_top.exists():
                rm_args = ["worktree", "remove", "--force", str(wt_top)] if force else ["worktree", "remove", str(wt_top)]
                rm_res = _git(git_top, rm_args, timeout=30)
                if rm_res.returncode != 0 and wt_top.exists():
                    if force:
                        shutil.rmtree(wt_top, ignore_errors=True)
                    else:
                        raise WorktreeError(f"git worktree remove failed: {rm_res.stderr.strip()}")
            _git(git_top, ["worktree", "prune"])
            if pf["gate3_merged"] or force:
                _git(git_top, ["branch", "-D" if force else "-d", entry["branch"]])

            with self._meta_lock:
                data = self._load()
                for w in data.get("worktrees", []):
                    if w["id"] == wt_id:
                        w["status"] = "removed"
                        w["removed_at"] = time.time()
                        w["backed_up_vault_files"] = backed_up
                self._save(data)

            return {
                "ok": True,
                "worktree_id": wt_id,
                "status": "removed",
                "backed_up_vault_files": backed_up,
                "preflight": pf,
            }
