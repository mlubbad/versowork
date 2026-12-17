"""Slice 1 tests (SKY-1178): Persistent Session Worktrees, Per-Repo Git Mutex,
4-Gate Preflight, Vault Backup, 3-Way Conflict Prediction, and Hook-Respecting Commits."""
from __future__ import annotations

import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.main import app
from fastapi.testclient import TestClient
from ocd_core import config
from ocd_core import workspace_registry as wr
from ocd_core.testing import build_py_repo


def _isolate(monkeypatch, tmp_path: Path) -> Path:
    appdata = tmp_path / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "REPO_ROOT", appdata)
    monkeypatch.setattr(wr, "_STORE", appdata / "workspaces.json")
    return appdata


def test_parallel_worktree_creation_ports_and_secret_isolation(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    build_py_repo(repo, init_git=True)
    (repo / ".env").write_text("PROD_SECRET=[REDACTED]\n", encoding="utf-8")
    (repo / ".env.example").write_text("PORT=3000\n", encoding="utf-8")
    subprocess.run(["git", "add", ".env.example"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "add env example"],
        cwd=str(repo),
        check=True,
    )

    client = TestClient(app)
    ws = client.post("/harness/workspaces", json={"root": str(repo)}).json()
    wid = ws["id"]

    # Provision 4 worktrees concurrently to stress-test per-repo RLock & port allocator
    def _create(idx: int) -> dict:
        r = client.post(f"/harness/workspaces/{wid}/worktrees", json={"label": f"agent-{idx}"})
        assert r.status_code == 200, r.text
        return r.json()

    with ThreadPoolExecutor(max_workers=4) as ex:
        created = list(ex.map(_create, range(4)))

    ports = {c["port"] for c in created}
    assert len(ports) == 4
    for c in created:
        wt_path = Path(c["worktree_root"])
        assert wt_path.is_dir()
        assert (wt_path / ".env.example").is_file()
        # Secret .env must NEVER be copied or symlinked into agent worktrees
        assert not (wt_path / ".env").exists()
        assert c["worktree_workspace_id"]


def test_hook_respecting_commit_never_bypasses_pre_commit_hooks(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "repo_hooks"
    build_py_repo(repo, init_git=True)

    # Install a real executable pre-commit hook rejecting 'FORBIDDEN_MARKER'
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        "if git diff --cached | grep -q 'FORBIDDEN_MARKER'; then\n"
        "  echo 'PRE_COMMIT_HOOK_BLOCKED: FORBIDDEN_MARKER found' >&2\n"
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    client = TestClient(app)
    wid = client.post("/harness/workspaces", json={"root": str(repo)}).json()["id"]
    wt = client.post(f"/harness/workspaces/{wid}/worktrees", json={"label": "hook-check"}).json()
    wt_id = wt["id"]
    wt_root = Path(wt["worktree_root"])

    # Write forbidden marker + a secret .env inside worktree
    (wt_root / "src" / "calc.py").write_text("# FORBIDDEN_MARKER\nx = 1\n", encoding="utf-8")
    (wt_root / ".env").write_text("SHOULD_NEVER_STAGE=1\n", encoding="utf-8")

    bad = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_id}/commit", json={"message": "bad commit"})
    assert bad.status_code == 200
    bad_data = bad.json()
    assert bad_data["ok"] is False
    assert bad_data["status"] == "hook_or_commit_failed"
    assert "PRE_COMMIT_HOOK_BLOCKED" in bad_data["output"]

    # Fix the code so pre-commit passes; verify commit succeeds and .env was excluded
    (wt_root / "src" / "calc.py").write_text("def clean_helper() -> int:\n    return 42\n", encoding="utf-8")
    good = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_id}/commit", json={"message": "feat: clean helper"})
    assert good.status_code == 200
    good_data = good.json()
    assert good_data["ok"] is True
    assert good_data["status"] == "committed"
    assert ".env" not in good_data["committed_files"]
    assert "src/calc.py" in good_data["committed_files"]


def test_four_gate_preflight_vault_backup_conflict_detection_and_merge(monkeypatch, tmp_path: Path):
    appdata = _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "repo_gates"
    build_py_repo(repo, init_git=True)
    (repo / ".gitignore").write_text(".env.local\n*.sqlite\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "gitignore"],
        cwd=str(repo),
        check=True,
    )

    client = TestClient(app)
    wid = client.post("/harness/workspaces", json={"root": str(repo)}).json()["id"]

    # 1. Worktree A: clean edit -> stage as Proposal -> commit -> clean merge to base
    wt_a = client.post(f"/harness/workspaces/{wid}/worktrees", json={"label": "clean-feature"}).json()
    wt_a_root = Path(wt_a["worktree_root"])
    (wt_a_root / "src" / "feature_a.py").write_text("VALUE = 99\n", encoding="utf-8")
    (wt_a_root / ".env.local").write_text("LOCAL_DEV_PORT=29100\n", encoding="utf-8")

    # Integrating as proposal stages a reviewable hunk without mutating parent repo
    prop_res = client.post(
        f"/harness/workspaces/{wid}/worktrees/{wt_a['id']}/integrate",
        json={"mode": "proposal", "title": "Add feature_a"},
    )
    assert prop_res.status_code == 200
    assert prop_res.json()["proposal"]["files"][0]["path"] == "src/feature_a.py"
    assert not (repo / "src" / "feature_a.py").exists()

    # Gate 1 blocks non-forced removal while dirty
    rm_blocked = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_a['id']}/remove", json={"force": False})
    assert rm_blocked.status_code == 409
    assert rm_blocked.json()["detail"]["code"] == "cleanup_blocked"

    # Commit in wt_a, then merge cleanly into base branch
    c_res = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_a['id']}/commit", json={"message": "add feature_a"})
    assert c_res.json()["ok"] is True

    m_res = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_a['id']}/integrate", json={"mode": "merge"})
    assert m_res.status_code == 200
    assert (repo / "src" / "feature_a.py").read_text(encoding="utf-8") == "VALUE = 99\n"

    # Now merged & clean -> non-forced remove succeeds AND backs up gitignored .env.local to vault!
    rm_ok = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_a['id']}/remove", json={"force": False})
    assert rm_ok.status_code == 200, rm_ok.text
    assert ".env.local" in rm_ok.json()["backed_up_vault_files"]
    assert (appdata / "worktree_vault" / wt_a["id"] / ".env.local").is_file()

    # 2. Worktree B: simulate a 3-way conflict detected by Gate 4 (git merge-tree --write-tree)
    wt_b = client.post(f"/harness/workspaces/{wid}/worktrees", json={"label": "conflict-branch"}).json()
    wt_b_root = Path(wt_b["worktree_root"])
    (wt_b_root / "src" / "feature_a.py").write_text("VALUE = 777\n", encoding="utf-8")
    client.post(f"/harness/workspaces/{wid}/worktrees/{wt_b['id']}/commit", json={"message": "change value to 777"})

    # Advance base branch with a conflicting edit on the exact same line
    (repo / "src" / "feature_a.py").write_text("VALUE = 555\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/feature_a.py"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "base conflicting edit"],
        cwd=str(repo),
        check=True,
    )

    pf_b = client.get(f"/harness/workspaces/{wid}/worktrees/{wt_b['id']}/preflight").json()
    assert pf_b["gate4_conflict_free"] is False
    assert any("feature_a.py" in f for f in pf_b["conflict_files"])

    m_conflict = client.post(f"/harness/workspaces/{wid}/worktrees/{wt_b['id']}/integrate", json={"mode": "merge"})
    assert m_conflict.status_code == 409
    assert m_conflict.json()["detail"]["code"] == "merge_conflict"
    # Primary checkout remained untouched at 555
    assert (repo / "src" / "feature_a.py").read_text(encoding="utf-8") == "VALUE = 555\n"
