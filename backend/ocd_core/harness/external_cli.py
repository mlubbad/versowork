"""External CLI Harness Adapter -> Per-Hunk Proposal Bridge (SKY-1178).

Treats external coding CLIs (``claude``, ``codex``, ``opencode``, plus custom/test adapters via
``OCD_EXTERNAL_CLI_ADAPTERS``) as untrusted black-box executors inside an isolated ``git worktree``:
1. Never runs in the user's primary working tree.
2. Runs with ``stdin=DEVNULL``, ``start_new_session=True`` (own OS process group), scrubbed
   internal secrets, and deterministic ``PORT`` allocation.
3. ``cancel_run`` sends ``SIGTERM`` then ``SIGKILL`` to the entire process group so zero
   zombie child processes survive cancellation or timeout.
4. Any file mutations inside the worktree (excluding protected ``.env`` / ``*.pem`` / ``id_*``
   paths) are converted into a structured ``ProposalStore`` Per-Hunk Proposal, and the
   ephemeral worktree is reaped automatically in ``finally``.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .proposals import ProposalStore
from .workspace_ops import is_protected_path
from .worktree_manager import (
    DEFAULT_PROTECTED_GLOBS,
    WorktreeManager,
    extract_edits_from_snapshot,
    overlay_workspace_dirty_files,
    snapshot_workspace_files,
)

_MAX_OUTPUT_CHARS = 120_000

_SCRUB_ENV_PREFIXES = (
    "OCD_AUTH",
    "OCD_SECRET",
    "OCD_TOKEN",
    "OCD_MASTER_KEY",
    "DATABASE_URL",
)

_BUILTIN_ADAPTERS: dict[str, dict[str, Any]] = {
    "claude": {
        "id": "claude",
        "label": "Claude Code CLI",
        "binary": "claude",
        "argv_template": ["claude", "-p", "{goal}", "--output-format", "text", "--permission-mode", "acceptEdits"],
        "description": "Runs Anthropic Claude Code CLI inside an isolated worktree and stages hunks for review.",
    },
    "codex": {
        "id": "codex",
        "label": "OpenAI Codex CLI",
        "binary": "codex",
        "argv_template": ["codex", "exec", "--full-auto", "{goal}"],
        "description": "Runs OpenAI Codex CLI inside an isolated worktree and stages hunks for review.",
    },
    "opencode": {
        "id": "opencode",
        "label": "OpenCode CLI",
        "binary": "opencode",
        "argv_template": ["opencode", "run", "{goal}"],
        "description": "Runs OpenCode CLI inside an isolated worktree and stages hunks for review.",
    },
}


def _load_configured_adapters() -> dict[str, dict[str, Any]]:
    adapters = {k: dict(v) for k, v in _BUILTIN_ADAPTERS.items()}
    raw = os.environ.get("OCD_EXTERNAL_CLI_ADAPTERS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                for aid, cfg in extra.items():
                    if not isinstance(cfg, dict) or not cfg.get("argv_template"):
                        continue
                    argv_tpl = [str(x) for x in cfg["argv_template"]]
                    binary = str(cfg.get("binary") or argv_tpl[0])
                    adapters[str(aid)] = {
                        "id": str(aid),
                        "label": str(cfg.get("label") or aid),
                        "binary": binary,
                        "argv_template": argv_tpl,
                        "description": str(cfg.get("description") or "Custom external CLI harness adapter."),
                    }
        except json.JSONDecodeError:
            pass
    return adapters


def list_external_harnesses() -> list[dict[str, Any]]:
    """Probe installed CLI agent binaries on PATH (plus configured hermetic adapters)."""
    out: list[dict[str, Any]] = []
    for aid, spec in _load_configured_adapters().items():
        binary = spec["binary"]
        resolved = binary if Path(binary).is_file() and os.access(binary, os.X_OK) else shutil.which(binary)
        out.append({
            "id": aid,
            "label": spec["label"],
            "binary": binary,
            "available": bool(resolved),
            "resolved_path": resolved,
            "description": spec["description"],
        })
    return out


def _scrubbed_cli_env(port: int) -> dict[str, str]:
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        upper = k.upper()
        if any(upper.startswith(pref) for pref in _SCRUB_ENV_PREFIXES):
            continue
        env[k] = v
    env["CI"] = "1"
    env["NO_COLOR"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PORT"] = str(port)
    return env


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    deadline = time.time() + 1.5
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


class ExternalHarnessRunner:
    """Supervises external CLI harness runs inside ephemeral Git worktrees."""

    def __init__(self, data_root: Path):
        self.data_root = Path(data_root).resolve()
        self._wt_mgr = WorktreeManager(self.data_root)
        self._lock = threading.RLock()
        self._runs: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, subprocess.Popen[str]] = {}

    def start_run(
        self,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        harness_id: str,
        goal: str,
        proposal_store: ProposalStore,
        selection_context: str = "",
        protected_globs: list[str] | None = None,
        timeout_s: float = 180.0,
        wait: bool = False,
    ) -> dict[str, Any]:
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("Goal prompt is required for external CLI harness run.")
        adapters = _load_configured_adapters()
        spec = adapters.get(harness_id)
        if not spec:
            raise ValueError(f"Unknown external CLI harness: {harness_id!r}")

        binary = spec["binary"]
        resolved = binary if Path(binary).is_file() and os.access(binary, os.X_OK) else shutil.which(binary)
        if not resolved:
            raise FileNotFoundError(
                f"External CLI '{spec['label']}' ({binary}) is not installed on PATH."
            )

        full_prompt = (
            f"{selection_context.strip()}\n\nTask:\n{clean_goal}"
            if selection_context.strip()
            else clean_goal
        )
        argv = [
            (resolved if idx == 0 and tok == binary else tok.replace("{goal}", full_prompt))
            for idx, tok in enumerate(spec["argv_template"])
        ]

        wt = self._wt_mgr.create_worktree(
            workspace_id=workspace_id,
            workspace_root=workspace_root,
            label=f"cli-{harness_id}",
            register_workspace=False,
        )

        run_id = f"ext_{uuid.uuid4().hex[:12]}"
        record: dict[str, Any] = {
            "id": run_id,
            "workspace_id": workspace_id,
            "harness_id": harness_id,
            "harness_label": spec["label"],
            "goal": clean_goal,
            "worktree_id": wt["id"],
            "port": wt["port"],
            "status": "running",
            "exit_code": None,
            "output": "",
            "proposal_id": None,
            "proposal": None,
            "stats": {"changed_files": 0, "added_lines": 0, "deleted_lines": 0, "total_delta_lines": 0},
            "ignored_protected_files": [],
            "started_at": time.time(),
            "finished_at": None,
            "duration_ms": None,
            "cancelled": False,
        }
        with self._lock:
            self._runs[run_id] = record

        done_evt = threading.Event()

        def _worker() -> None:
            t0 = time.time()
            wt_root = Path(wt["worktree_root"]).resolve()
            parent_root = Path(workspace_root).resolve()
            globs = protected_globs if protected_globs is not None else list(DEFAULT_PROTECTED_GLOBS)
            try:
                overlay_workspace_dirty_files(parent_root, wt_root, protected_globs=globs)
                before_snap = snapshot_workspace_files(wt_root, protected_globs=globs)
                proc = subprocess.Popen(
                    argv,
                    cwd=str(wt_root),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    env=_scrubbed_cli_env(int(wt["port"])),
                    start_new_session=True,
                )
                with self._lock:
                    self._procs[run_id] = proc

                chunks: list[str] = []
                total_chars = 0

                def _reader() -> None:
                    nonlocal total_chars
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        if total_chars < _MAX_OUTPUT_CHARS:
                            keep = line[: _MAX_OUTPUT_CHARS - total_chars]
                            chunks.append(keep)
                            total_chars += len(keep)
                            with self._lock:
                                self._runs[run_id]["output"] = "".join(chunks)

                reader_t = threading.Thread(target=_reader, daemon=True)
                reader_t.start()
                timed_out = False
                try:
                    proc.wait(timeout=max(1.0, float(timeout_s)))
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_process_group(proc)
                reader_t.join(timeout=2.0)

                with self._lock:
                    was_cancelled = bool(self._runs[run_id].get("cancelled"))

                # Detect any protected files touched inside the sandbox so we surface a warning & drop them
                ignored_protected: list[str] = []
                for dirpath, dirnames, filenames in os.walk(wt_root):
                    dirnames[:] = [d for d in dirnames if d != ".git"]
                    for fn in filenames:
                        rel_p = (Path(dirpath) / fn).relative_to(wt_root).as_posix()
                        if is_protected_path(rel_p, globs):
                            ignored_protected.append(rel_p)

                proposal: dict[str, Any] | None = None
                stats = {"changed_files": 0, "added_lines": 0, "deleted_lines": 0, "total_delta_lines": 0}
                if not was_cancelled and not timed_out:
                    edits, stats = extract_edits_from_snapshot(before_snap, wt_root, protected_globs=globs)
                    if edits:
                        proposal = proposal_store.create_proposal(
                            workspace_id=workspace_id,
                            workspace_root=parent_root,
                            edits=edits,
                            summary=f"[{spec['label']}] {clean_goal[:80]}",
                            protected_globs=globs,
                        )

                rc = proc.returncode
                if was_cancelled:
                    final_status = "cancelled"
                elif timed_out:
                    final_status = "timeout"
                elif rc == 0:
                    final_status = "succeeded"
                else:
                    final_status = "failed"

                with self._lock:
                    rec = self._runs[run_id]
                    rec["status"] = final_status
                    rec["exit_code"] = rc
                    rec["output"] = "".join(chunks)
                    rec["stats"] = stats
                    rec["ignored_protected_files"] = sorted(set(ignored_protected))
                    if proposal is not None:
                        rec["proposal_id"] = proposal["id"]
                        rec["proposal"] = proposal
                    rec["finished_at"] = time.time()
                    rec["duration_ms"] = int((time.time() - t0) * 1000)
            except Exception as exc:
                with self._lock:
                    rec = self._runs[run_id]
                    rec["status"] = "failed"
                    rec["output"] = (rec.get("output") or "") + f"\nExternal harness error: {exc}"
                    rec["finished_at"] = time.time()
                    rec["duration_ms"] = int((time.time() - t0) * 1000)
            finally:
                with self._lock:
                    self._procs.pop(run_id, None)
                try:
                    self._wt_mgr.remove_worktree(wt["id"], workspace_id=workspace_id, force=True)
                except Exception:
                    pass
                done_evt.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        if wait:
            done_evt.wait(timeout=max(2.0, float(timeout_s) + 5.0))
        return self.get_run(run_id, workspace_id=workspace_id)

    def get_run(self, run_id: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(run_id)
            if not rec or (workspace_id and rec.get("workspace_id") != workspace_id):
                raise FileNotFoundError(f"External harness run not found: {run_id}")
            return dict(rec)

    def list_runs(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(r) for r in self._runs.values() if r.get("workspace_id") == workspace_id]
        items.sort(key=lambda x: float(x.get("started_at") or 0), reverse=True)
        return items

    def cancel_run(self, run_id: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(run_id)
            if not rec or (workspace_id and rec.get("workspace_id") != workspace_id):
                raise FileNotFoundError(f"External harness run not found: {run_id}")
            rec["cancelled"] = True
            proc = self._procs.get(run_id)
        if proc is not None:
            _kill_process_group(proc)
        deadline = time.time() + 2.5
        while time.time() < deadline:
            cur = self.get_run(run_id, workspace_id=workspace_id)
            if cur["status"] != "running":
                return cur
            time.sleep(0.05)
        return self.get_run(run_id, workspace_id=workspace_id)
