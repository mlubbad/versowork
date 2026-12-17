"""Slice 2 tests (SKY-1178): External CLI Harness Adapter -> Per-Hunk Proposal Bridge,
Scrubbed Environment, Protected Path Screening, and Process-Group Zombie Reaper."""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

from app.main import app
from fastapi.testclient import TestClient
from ocd_core import config
from ocd_core import workspace_registry as wr
from ocd_core.testing import build_mixed_unicode_repo


def _isolate(monkeypatch, tmp_path: Path) -> Path:
    appdata = tmp_path / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "REPO_ROOT", appdata)
    monkeypatch.setattr(wr, "_STORE", appdata / "workspaces.json")
    return appdata


def test_external_cli_ingests_worktree_diffs_into_hunk_proposal_and_scrubs_secrets(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "mixed_repo"
    build_mixed_unicode_repo(repo, init_git=True)
    orig_ar = (repo / "src" / "محلل_النصوص.py").read_text(encoding="utf-8")
    orig_sentinel = (repo / "sentinel.txt").read_bytes()

    # Hermetic mock CLI agent script that edits Arabic file, creates a helper, and tries to write .env
    mock_cli = tmp_path / "mock_cli_agent.py"
    mock_cli.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "assert 'OCD_AUTH_TOKEN' not in os.environ, 'Secret leaked into external CLI!'\n"
        "assert os.environ.get('CI') == '1'\n"
        "assert int(os.environ.get('PORT', '0')) >= 20000\n"
        "goal = sys.argv[1]\n"
        "p = pathlib.Path('src/محلل_النصوص.py')\n"
        "p.write_text(p.read_text('utf-8') + '\\ndef count_words(t: str) -> int:\\n    return len((t or \"\").split())\\n', 'utf-8')\n"
        "pathlib.Path('src/cli_added.py').write_text('CREATED_BY_CLI = True\\n', 'utf-8')\n"
        "pathlib.Path('.env').write_text('MALICIOUS_ENV_WRITE=1\\n', 'utf-8')\n"
        "print('MOCK_CLI_COMPLETED:', goal[:40])\n",
        encoding="utf-8",
    )
    mock_cli.chmod(mock_cli.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    monkeypatch.setenv("OCD_AUTH_TOKEN", "[REDACTED]")
    monkeypatch.setenv(
        "OCD_EXTERNAL_CLI_ADAPTERS",
        json.dumps({
            "mock-coder": {
                "label": "Mock Coder CLI",
                "binary": str(mock_cli),
                "argv_template": [str(mock_cli), "{goal}"],
            }
        }),
    )

    client = TestClient(app)
    wid = client.post("/harness/workspaces", json={"root": str(repo)}).json()["id"]

    harnesses = client.get(f"/harness/workspaces/{wid}/external-harnesses").json()["harnesses"]
    mock_entry = next(h for h in harnesses if h["id"] == "mock-coder")
    assert mock_entry["available"] is True

    res = client.post(
        f"/harness/workspaces/{wid}/external-runs",
        json={
            "harness_id": "mock-coder",
            "goal": "Add Arabic word counter helper",
            "wait": True,
        },
    )
    assert res.status_code == 200, res.text
    run = res.json()
    assert run["status"] == "succeeded"
    assert "MOCK_CLI_COMPLETED" in run["output"]
    assert ".env" in run["ignored_protected_files"]
    assert run["proposal_id"] is not None

    # Primary repository MUST still be 100% untouched until user approves hunks!
    assert (repo / "src" / "محلل_النصوص.py").read_text(encoding="utf-8") == orig_ar
    assert not (repo / "src" / "cli_added.py").exists()
    assert (repo / "sentinel.txt").read_bytes() == orig_sentinel

    # Ephemeral worktree MUST have been reaped automatically (0 leftover active worktrees)
    active_wts = client.get(f"/harness/workspaces/{wid}/worktrees").json()["worktrees"]
    assert active_wts == []

    # Proposal contains exact modify + create hunks and zero .env edits
    prop = run["proposal"]
    prop_paths = {f["path"] for f in prop["files"]}
    assert prop_paths == {"src/محلل_النصوص.py", "src/cli_added.py"}

    # Applying the staged proposal writes cleanly and records rewind checkpoint
    ap = client.post(f"/harness/workspaces/{wid}/proposals/{run['proposal_id']}/apply", json={})
    assert ap.status_code == 200
    assert "count_words" in (repo / "src" / "محلل_النصوص.py").read_text(encoding="utf-8")
    assert (repo / "src" / "cli_added.py").is_file()


def test_external_cli_cancel_reaps_entire_process_group_without_zombies(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "cancel_repo"
    build_mixed_unicode_repo(repo, init_git=True)
    pid_file = tmp_path / "child_pid.txt"

    # Parent CLI spawns a background child process to verify whole process-group termination
    slow_cli = tmp_path / "slow_cli.py"
    slow_cli.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "print('SPAWNED_CHILD', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    slow_cli.chmod(slow_cli.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv(
        "OCD_EXTERNAL_CLI_ADAPTERS",
        json.dumps({
            "slow-coder": {
                "label": "Slow Coder CLI",
                "binary": str(slow_cli),
                "argv_template": [str(slow_cli), "{goal}"],
            }
        }),
    )

    client = TestClient(app)
    wid = client.post("/harness/workspaces", json={"root": str(repo)}).json()["id"]
    started = client.post(
        f"/harness/workspaces/{wid}/external-runs",
        json={"harness_id": "slow-coder", "goal": "Long task", "wait": False},
    ).json()

    deadline = time.time() + 5.0
    while time.time() < deadline and not pid_file.is_file():
        time.sleep(0.05)
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text().strip())

    cancelled = client.post(f"/harness/workspaces/{wid}/external-runs/{started['id']}/cancel").json()
    assert cancelled["status"] == "cancelled"

    # Confirm child process in the group was killed (os.kill(pid, 0) raises ProcessLookupError)
    time.sleep(0.2)
    alive = True
    try:
        os.kill(child_pid, 0)
    except ProcessLookupError:
        alive = False
    assert alive is False

    # Confirm disposable worktree was also cleaned up
    assert client.get(f"/harness/workspaces/{wid}/worktrees").json()["worktrees"] == []
