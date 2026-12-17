"""Unified backend authority for code workspaces (Phase 1).

All file tree listing, filename/content search, file reads, optimistic-concurrency manual
editor writes, and context-selection extraction resolve through ``workspace_registry``
and ``resolve_in_workspace`` so the renderer never acts as path or permission authority.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import tempfile
from pathlib import Path

from . import rules as harness_rules
from .workspace_fs import JailError, resolve_in_workspace

SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".next",
    ".turbo",
    ".pytest_cache",
    ".mypy_cache",
    "coverage",
})

MAX_TREE_ENTRIES = 5000
MAX_READ_BYTES = 2 * 1024 * 1024  # 2 MiB editor read cap
MAX_SEARCH_FILE_BYTES = 512 * 1024


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_protected_path(rel_path: str, protected_globs: list[str] | tuple[str, ...] | None) -> bool:
    """Match a POSIX workspace-relative path against protected globs (e.g. ``.env``, ``*.pem``)."""
    norm = (rel_path or "").strip().lstrip("/").replace("\\", "/")
    if not norm:
        return False
    base = norm.rsplit("/", 1)[-1]
    for pat in protected_globs or ():
        p = (pat or "").strip()
        if not p:
            continue
        if fnmatch.fnmatch(norm, p) or fnmatch.fnmatch(norm, f"*/{p}") or fnmatch.fnmatch(base, p):
            return True
    return False


def build_workspace_ruleset(ws: dict) -> harness_rules.RuleSet:
    claude_rs = harness_rules.load_claude_ruleset(ws["root"])
    reg = ws.get("rules") or {}
    protected_ask: list[str] = []
    for glob_pat in ws.get("protected") or []:
        protected_ask.extend([
            f"edit_file({glob_pat})",
            f"write_file({glob_pat})",
            f"edit_file(*/{glob_pat})",
            f"write_file(*/{glob_pat})",
        ])
    return harness_rules.RuleSet(
        allow=list(reg.get("allow", [])) + claude_rs.allow,
        deny=list(reg.get("deny", [])) + claude_rs.deny,
        ask=list(reg.get("ask", [])) + claude_rs.ask + protected_ask,
    )


def list_workspace_tree(
    workspace_root: str | Path,
    protected_globs: list[str] | None = None,
    *,
    max_entries: int = MAX_TREE_ENTRIES,
) -> list[dict]:
    root = Path(workspace_root).resolve()
    entries: list[dict] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # Prune skipped and symlinked directories in-place, deterministic order
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            full_d = Path(dirpath) / d
            if full_d.is_symlink():
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        cur = Path(dirpath)
        if cur != root:
            rel_dir = cur.relative_to(root).as_posix()
            entries.append({
                "path": rel_dir,
                "type": "dir",
                "protected": is_protected_path(rel_dir, protected_globs),
            })
            if len(entries) >= max_entries:
                break

        for fname in sorted(filenames):
            full_f = cur / fname
            if full_f.is_symlink():
                continue
            rel_f = full_f.relative_to(root).as_posix()
            try:
                size = full_f.stat().st_size
            except OSError:
                size = 0
            entries.append({
                "path": rel_f,
                "type": "file",
                "size": size,
                "protected": is_protected_path(rel_f, protected_globs),
            })
            if len(entries) >= max_entries:
                break
        if len(entries) >= max_entries:
            break

    entries.sort(key=lambda e: e["path"].lower())
    return entries


def read_workspace_file(
    workspace_root: str | Path,
    rel_path: str,
    protected_globs: list[str] | None = None,
) -> dict:
    target = resolve_in_workspace(workspace_root, rel_path)
    root = Path(workspace_root).resolve()
    canon_rel = target.relative_to(root).as_posix()
    protected = is_protected_path(canon_rel, protected_globs)

    if not target.exists():
        raise FileNotFoundError(f"file not found: {canon_rel}")
    if target.is_dir():
        raise IsADirectoryError(f"path is a directory: {canon_rel}")

    st = target.stat()
    raw = target.read_bytes()
    digest = sha256_bytes(raw)
    truncated = len(raw) > MAX_READ_BYTES
    sample = raw[:MAX_READ_BYTES] if truncated else raw

    if b"\x00" in sample[:8192]:
        return {
            "path": canon_rel,
            "content": "",
            "binary": True,
            "size": st.st_size,
            "truncated": truncated,
            "sha256": digest,
            "mtime_ns": st.st_mtime_ns,
            "protected": protected,
        }

    try:
        text = sample.decode("utf-8")
        binary = False
    except UnicodeDecodeError:
        text = ""
        binary = True

    return {
        "path": canon_rel,
        "content": text,
        "binary": binary,
        "size": st.st_size,
        "truncated": truncated,
        "sha256": digest,
        "mtime_ns": st.st_mtime_ns,
        "protected": protected,
    }


class StaleBufferError(RuntimeError):
    """Raised when on-disk SHA-256 differs from expected_sha256 during an editor write."""

    def __init__(self, path: str, expected: str, actual: str):
        super().__init__(f"stale buffer for {path}: expected {expected[:12]}, found {actual[:12]}")
        self.path = path
        self.expected = expected
        self.actual = actual


class ProtectedPathError(PermissionError):
    """Raised when an operation touches a protected path without explicit user override."""


def write_workspace_file(
    workspace_root: str | Path,
    rel_path: str,
    content: str,
    *,
    expected_sha256: str | None = None,
    protected_globs: list[str] | None = None,
    allow_protected: bool = False,
) -> dict:
    target = resolve_in_workspace(workspace_root, rel_path)
    root = Path(workspace_root).resolve()
    canon_rel = target.relative_to(root).as_posix()

    if is_protected_path(canon_rel, protected_globs) and not allow_protected:
        raise ProtectedPathError(f"protected file requires explicit confirmation: {canon_rel}")

    if target.exists() and target.is_dir():
        raise IsADirectoryError(f"cannot overwrite directory: {canon_rel}")

    if expected_sha256 is not None:
        actual = sha256_bytes(target.read_bytes()) if target.is_file() else ""
        if actual != expected_sha256:
            raise StaleBufferError(canon_rel, expected_sha256, actual)

    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".vw_tmp_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise

    st = target.stat()
    return {
        "ok": True,
        "path": canon_rel,
        "sha256": sha256_bytes(encoded),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def search_workspace(
    workspace_root: str | Path,
    query: str,
    protected_globs: list[str] | None = None,
    *,
    limit: int = 80,
) -> list[dict]:
    """Search filenames and UTF-8 file lines inside ``workspace_root``.
    Never searches inside protected files (e.g. ``.env``) so secrets cannot leak into previews."""
    q = (query or "").strip()
    if not q:
        return []
    q_low = q.lower()
    root = Path(workspace_root).resolve()
    results: list[dict] = []

    for entry in list_workspace_tree(root, protected_globs):
        if len(results) >= limit:
            break
        rel = entry["path"]
        if entry["type"] == "dir":
            continue
        if q_low in rel.lower():
            results.append({
                "path": rel,
                "line": 1,
                "preview": rel,
                "match_type": "path",
                "protected": entry.get("protected", False),
            })
            if len(results) >= limit:
                break
        if entry.get("protected"):
            continue
        if (entry.get("size") or 0) > MAX_SEARCH_FILE_BYTES:
            continue
        full = root / rel
        try:
            raw = full.read_bytes()
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            if q_low in line.lower():
                results.append({
                    "path": rel,
                    "line": idx,
                    "preview": line.strip()[:200],
                    "match_type": "content",
                    "protected": False,
                })
                if len(results) >= limit:
                    break
    return results


def extract_context_selection(
    ws: dict,
    rel_path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    *,
    permission_mode: str = "default",
    allow_protected: bool = False,
) -> dict:
    """Validate and extract a visible file/line-range selection for provider context.
    Enforces both path jail, workspace permission rules, and protected-file policy."""
    info = read_workspace_file(ws["root"], rel_path, ws.get("protected"))
    canon_rel = info["path"]

    ruleset = build_workspace_ruleset(ws)
    decision = harness_rules.gate("read_file", {"path": canon_rel}, permission_mode, ruleset)
    if decision == "deny":
        raise PermissionError(f"permission rules deny reading {canon_rel}")
    if info["protected"] and not allow_protected:
        raise ProtectedPathError(
            f"protected file {canon_rel} cannot be sent to a model provider without explicit confirmation"
        )
    if info["binary"]:
        raise ValueError(f"cannot attach binary file as text context: {canon_rel}")

    lines = info["content"].splitlines()
    total = len(lines)
    if total == 0:
        s_line, e_line = 1, 1
        snippet = ""
    else:
        s_line = max(1, min(int(start_line or 1), total))
        e_line = max(s_line, min(int(end_line or total), total))
        snippet = "\n".join(lines[s_line - 1 : e_line])

    return {
        "path": canon_rel,
        "start_line": s_line,
        "end_line": e_line,
        "total_lines": total,
        "sha256": info["sha256"],
        "snippet": snippet,
    }
