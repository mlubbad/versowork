# backend/ocd_core/workspace_registry.py
"""On-disk registry of code workspaces (id -> root path + rules + recents), stored as a
single atomic JSON file. IDs are short hex; roots are absolute. Used by the harness
routes and the agent turn to resolve a workspace_id to a root + its permission rules."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from . import config, jsonstore

_STORE = config.REPO_ROOT / "workspaces.json"
_DEFAULT_PROTECTED = [".env", ".env.*", "*.pem", "id_*"]
_GIT_URL_RE = re.compile(
    r"^(?:https?://(?:www\.)?(?P<host1>github\.com|gitlab\.com|bitbucket\.org)/(?P<owner1>[\w.-]+)/(?P<repo1>[\w.-]+?)(?:\.git)?(?:/.*)?|"
    r"git@(?P<host2>github\.com|gitlab\.com|bitbucket\.org):(?P<owner2>[\w.-]+)/(?P<repo2>[\w.-]+?)(?:\.git)?)$",
    re.IGNORECASE,
)


def _load() -> dict:
    return jsonstore.load_json(_STORE, {"workspaces": []})


def _save(data: dict) -> None:
    jsonstore.save_json(_STORE, data)


def _resolve_workspace_input(root: str) -> Path:
    """Resolve a local path (`~` expanded) OR a pasted GitHub/GitLab/Bitbucket URL.
    When a remote repo URL is pasted, first locate an existing local checkout under
    known recents or `~/Projects/<repo>[-code]` before falling back to `git clone`."""
    cleaned = (root or "").strip()
    m = _GIT_URL_RE.match(cleaned)
    if not m:
        return Path(os.path.expanduser(cleaned)).resolve()

    host = (m.group("host1") or m.group("host2") or "github.com").lower()
    owner = m.group("owner1") or m.group("owner2") or ""
    repo = m.group("repo1") or m.group("repo2") or ""
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        raise ValueError(f"invalid git repository URL: {root!r}")

    # 1. Prefer an already-registered recent workspace matching `<repo>-code` or `<repo>`.
    candidates: list[Path] = []
    for existing in _load().get("workspaces", []):
        p = Path(existing.get("root", ""))
        if p.name.lower() in {f"{repo.lower()}-code", repo.lower()} and p.is_dir():
            return p.resolve()

    # 2. Check common developer folders on macOS / Linux / Windows.
    home = Path.home()
    for base in (home / "Projects", home / "Code", home / "src", home / "Documents", home / "Desktop"):
        candidates.append(base / f"{repo}-code")
        candidates.append(base / repo)
    for cand in candidates:
        if cand.is_dir() and (cand / ".git").exists():
            return cand.resolve()
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()

    # 3. Clone into ~/Projects/<repo> if git is available.
    dest_parent = home / "Projects"
    dest_parent.mkdir(parents=True, exist_ok=True)
    dest = dest_parent / repo
    clone_url = cleaned if cleaned.startswith("git@") else f"https://{host}/{owner}/{repo}.git"
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "50", clone_url, str(dest)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        raise ValueError(f"could not clone {clone_url}: {exc}") from exc
    if proc.returncode != 0 or not dest.is_dir():
        err = (proc.stderr or proc.stdout or "git clone failed").strip().splitlines()[-1]
        raise ValueError(f"could not clone {clone_url}: {err}")
    return dest.resolve()


def _id_for(resolved: Path) -> str:
    return hashlib.sha1(str(resolved).encode()).hexdigest()[:12]


def register(root: str) -> dict:
    resolved = _resolve_workspace_input(root)
    if not resolved.is_dir():
        # is_dir() is False for both "doesn't exist" and "exists but is a file" --
        # covers both in one check. Fail loud: a silently-accepted bogus root (a
        # nonexistent path, or C:\Windows) would surface later as confusing jail/tool
        # errors deep inside a turn instead of at registration time.
        raise ValueError(f"workspace root does not exist or is not a directory: {root!r}")
    data = _load()
    wid = _id_for(resolved)
    for w in data["workspaces"]:
        if w["id"] == wid:
            return w
    ws = {"id": wid, "root": str(resolved),
          "rules": {"allow": [], "deny": [], "ask": []},
          "protected": list(_DEFAULT_PROTECTED),
          "last_used": max((w.get("last_used", 0) for w in data["workspaces"]), default=0) + 1}
    data["workspaces"].append(ws)
    _save(data)
    return ws


def get(wid: str) -> dict | None:
    for w in _load()["workspaces"]:
        if w["id"] == wid:
            return w
    return None


def touch(wid: str) -> None:
    data = _load()
    hi = max((w.get("last_used", 0) for w in data["workspaces"]), default=0)
    for w in data["workspaces"]:
        if w["id"] == wid:
            w["last_used"] = hi + 1
    _save(data)


def set_rules(wid: str, rules: dict) -> None:
    data = _load()
    for w in data["workspaces"]:
        if w["id"] == wid:
            w["rules"] = {"allow": rules.get("allow", []), "deny": rules.get("deny", []),
                          "ask": rules.get("ask", [])}
    _save(data)


def list_recents() -> list[dict]:
    return sorted(_load()["workspaces"], key=lambda w: w.get("last_used", 0), reverse=True)
