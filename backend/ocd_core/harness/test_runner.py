"""Scoped workspace test runner with live status, exit code, explicit Cancel,
and disposable git-worktree test-before-approval isolation (VersoWork Code Phase 1)."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .checkpoints import CheckpointStore
from .proposals import ProposalStore
from .rules import is_catastrophic_bash

MAX_OUTPUT_CHARS = 256_000
MAX_RUN_RECORDS = 60


def detect_default_test_command(workspace_root: str | Path) -> str:
    root = Path(workspace_root).resolve()
    pkg = root / "package.json"
    if pkg.is_file():
        return "npm test"
    if (root / "pytest.ini").is_file() or (root / "conftest.py").is_file():
        return f"{sys.executable} -m pytest -q"
    if (root / "tests").is_dir() or (root / "pyproject.toml").is_file():
        return f"{sys.executable} -m unittest discover -s tests"
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    raise ValueError("No default test command detected; supply an explicit test command.")


@dataclass
class TestRunRecord:
    run_id: str
    workspace_id: str
    workspace_root: str
    command: str
    mode: str  # "direct" | "worktree"
    status: str = "running"  # "running" | "passed" | "failed" | "cancelled" | "timed_out" | "error"
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    proposal_id: str | None = None
    _proc: subprocess.Popen[str] | None = field(default=None, repr=False)
    _worktree_dir: Path | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            end = self.ended_at if self.ended_at is not None else time.time()
            return {
                "run_id": self.run_id,
                "workspace_id": self.workspace_id,
                "command": self.command,
                "mode": self.mode,
                "status": self.status,
                "stdout": self.stdout,
                "stderr": self.stderr,
                "exit_code": self.exit_code,
                "duration_ms": int(max(0.0, (end - self.started_at) * 1000)),
                "proposal_id": self.proposal_id,
            }


class WorkspaceTestRunner:
    def __init__(self, worktree_base: Path):
        self.worktree_base = Path(worktree_base)
        self.worktree_base.mkdir(parents=True, exist_ok=True)
        self._runs: dict[str, TestRunRecord] = {}
        self._lock = threading.Lock()

    def _prune_records(self) -> None:
        with self._lock:
            if len(self._runs) <= MAX_RUN_RECORDS:
                return
            finished = sorted(
                (r for r in self._runs.values() if r.status != "running"),
                key=lambda r: r.started_at,
            )
            for old in finished[: max(0, len(self._runs) - MAX_RUN_RECORDS)]:
                self._runs.pop(old.run_id, None)

    def _prepare_disposable_worktree(self, repo_root: Path, run_id: str) -> Path:
        wt_dir = (self.worktree_base / f"wt_{run_id}").resolve()
        if wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)

        # If git repository is available, create a detached git worktree + overlay uncommitted tracked/untracked files
        git_dir = repo_root / ".git"
        used_git = False
        if git_dir.exists():
            res = subprocess.run(
                ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode == 0:
                used_git = True
                # Overlay any dirty working-tree modifications so tests reflect current workspace state
                status_out = subprocess.run(
                    ["git", "status", "--porcelain", "-z"],
                    cwd=repo_root,
                    capture_output=True,
                    timeout=15,
                )
                if status_out.returncode == 0 and status_out.stdout:
                    entries = status_out.stdout.decode("utf-8", errors="replace").split("\x00")
                    idx = 0
                    while idx < len(entries):
                        entry = entries[idx]
                        idx += 1
                        if len(entry) < 4:
                            continue
                        xy = entry[:2]
                        rel = entry[3:]
                        if "R" in xy and idx < len(entries):
                            old_rel = entries[idx]
                            idx += 1
                            old_p = wt_dir / old_rel
                            if old_p.is_file():
                                old_p.unlink()
                        src = repo_root / rel
                        dst = wt_dir / rel
                        if src.is_file() and not src.is_symlink():
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src, dst)
                        elif not src.exists() and dst.is_file():
                            dst.unlink()

        if not used_git:
            # Non-git directory fallback: copy lightweight workspace tree skipping heavy vendor dirs
            shutil.copytree(
                repo_root,
                wt_dir,
                symlinks=False,
                ignore=shutil.ignore_patterns(".git", "node_modules", ".venv", "venv", "target", "dist", "__pycache__"),
            )
        return wt_dir

    def _cleanup_worktree(self, repo_root: Path, wt_dir: Path | None) -> None:
        if wt_dir is None or not wt_dir.exists():
            return
        try:
            if (repo_root / ".git").exists():
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=repo_root,
                    capture_output=True,
                    timeout=15,
                )
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(wt_dir, ignore_errors=True)

    def start_run(
        self,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        command: str | None = None,
        use_worktree: bool = False,
        proposal_id: str | None = None,
        accepted_hunk_ids: list[str] | None = None,
        declined_file_paths: list[str] | None = None,
        proposal_store: ProposalStore | None = None,
        checkpoint_store: CheckpointStore | None = None,
        timeout_s: float = 120.0,
        wait: bool = False,
    ) -> dict[str, Any]:
        root = Path(workspace_root).resolve()
        cmd = (command or "").strip() or detect_default_test_command(root)
        if is_catastrophic_bash(cmd):
            raise PermissionError("Blocked destructive shell command in test runner.")

        run_id = f"trun_{uuid.uuid4().hex[:12]}"
        mode = "worktree" if (use_worktree or proposal_id) else "direct"
        wt_dir: Path | None = None
        exec_cwd = root

        if mode == "worktree":
            wt_dir = self._prepare_disposable_worktree(root, run_id)
            exec_cwd = wt_dir
            if proposal_id:
                if proposal_store is None or checkpoint_store is None:
                    self._cleanup_worktree(root, wt_dir)
                    raise ValueError("proposal_store and checkpoint_store required when testing a proposal")
                try:
                    proposal_store.apply_proposal(
                        proposal_id,
                        workspace_id=workspace_id,
                        workspace_root=root,
                        checkpoint_store=checkpoint_store,
                        accepted_hunk_ids=accepted_hunk_ids,
                        declined_file_paths=declined_file_paths,
                        target_root_override=wt_dir,
                        persist_status=False,
                    )
                except Exception:
                    self._cleanup_worktree(root, wt_dir)
                    raise

        rec = TestRunRecord(
            run_id=run_id,
            workspace_id=workspace_id,
            workspace_root=str(root),
            command=cmd,
            mode=mode,
            proposal_id=proposal_id,
            _worktree_dir=wt_dir,
        )
        with self._lock:
            self._runs[run_id] = rec
        self._prune_records()

        env = os.environ.copy()
        env["CI"] = "1"
        # Strip any provider secret env vars from child test processes
        for k in list(env.keys()):
            if k.endswith("_API_KEY") or k.endswith("_ACCESS_TOKEN"):
                env.pop(k, None)

        proc = subprocess.Popen(
            cmd,
            cwd=str(exec_cwd),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=True,
        )
        rec._proc = proc

        def _reader_worker() -> None:
            try:
                out, err = proc.communicate(timeout=max(1.0, float(timeout_s)))
                with rec._lock:
                    rec.stdout = (out or "")[:MAX_OUTPUT_CHARS]
                    rec.stderr = (err or "")[:MAX_OUTPUT_CHARS]
                    rec.exit_code = proc.returncode
                    rec.ended_at = time.time()
                    if rec.status == "running":
                        rec.status = "passed" if proc.returncode == 0 else "failed"
            except subprocess.TimeoutExpired:
                self._kill_proc_group(proc)
                out, err = proc.communicate()
                with rec._lock:
                    rec.stdout = (out or "")[:MAX_OUTPUT_CHARS]
                    rec.stderr = (err or "")[:MAX_OUTPUT_CHARS]
                    rec.exit_code = proc.returncode
                    rec.ended_at = time.time()
                    if rec.status == "running":
                        rec.status = "timed_out"
            except Exception as exc:
                with rec._lock:
                    rec.stderr = f"{rec.stderr}\n{exc}".strip()[:MAX_OUTPUT_CHARS]
                    rec.ended_at = time.time()
                    if rec.status == "running":
                        rec.status = "error"
            finally:
                self._cleanup_worktree(root, wt_dir)

        worker = threading.Thread(target=_reader_worker, daemon=True)
        worker.start()
        if wait:
            worker.join(timeout=max(2.0, float(timeout_s) + 5.0))
        return rec.to_dict()

    @staticmethod
    def _kill_proc_group(proc: subprocess.Popen[str] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            for _ in range(15):
                if proc.poll() is not None:
                    return
                time.sleep(0.05)
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    def get_run(self, run_id: str, *, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(run_id)
        if rec is None or rec.workspace_id != workspace_id:
            raise FileNotFoundError(f"unknown test run: {run_id}")
        return rec.to_dict()

    def cancel_run(self, run_id: str, *, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(run_id)
        if rec is None or rec.workspace_id != workspace_id:
            raise FileNotFoundError(f"unknown test run: {run_id}")
        with rec._lock:
            if rec.status == "running":
                rec.status = "cancelled"
                rec.ended_at = time.time()
        self._kill_proc_group(rec._proc)
        self._cleanup_worktree(Path(rec.workspace_root), rec._worktree_dir)
        return rec.to_dict()
