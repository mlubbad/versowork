"""2-Contender Compare Solutions Arena in Isolated Git Worktrees (SKY-1178).

Executes the same coding task concurrently across 2 contenders (two BYOK/local models, or a
built-in model vs an external CLI harness) in separate physical ``git worktree`` sandboxes,
runs the verification test suite in each worktree, and ranks strictly by verified merit:

1. Merit Qualification Gate (Mandatory):
   A contender qualifies (``merit_qualified=True``) ONLY if it succeeds without runtime errors,
   produces at least 1 real non-protected file edit, AND passes the verification test suite
   (``exit_code == 0``). Zero-edit or test-failing contenders receive ``rank=None`` and are
   never placed on the winner podium or ordered alphabetically.
2. Objective Merit Tie-Breaking among qualified contenders:
   ``(total_delta_lines ASC, changed_files ASC, duration_ms ASC)`` — a surgical minimal fix
   that passes tests beats bloated hallucinations; lower latency breaks exact diff-size ties.
3. One-Click Adoption into Per-Hunk Review:
   ``adopt_contender`` converts the chosen contender's captured file edits into a standard
   ``ProposalStore`` proposal on the developer's primary workspace, while ephemeral Arena
   worktrees are always reaped on completion.
"""
from __future__ import annotations

import asyncio
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .. import agent, config
from .checkpoints import CheckpointStore
from .external_cli import _kill_process_group, _load_configured_adapters, _scrubbed_cli_env
from .proposals import ProposalStore
from .test_runner import WorkspaceTestRunner
from .worktree_manager import (
    DEFAULT_PROTECTED_GLOBS,
    WorktreeManager,
    extract_edits_from_snapshot,
    overlay_workspace_dirty_files,
    snapshot_workspace_files,
)


def _rank_contenders(contenders: list[dict[str, Any]]) -> tuple[str | None, str]:
    """Apply strict merit-only ranking in place and return ``(winner_id, verdict)``."""
    qualified = [
        c
        for c in contenders
        if c.get("status") == "succeeded"
        and int(c.get("stats", {}).get("changed_files") or 0) > 0
        and c.get("test_passed") is True
    ]
    for c in contenders:
        c["merit_qualified"] = c in qualified
        c["rank"] = None

    if not qualified:
        return None, "awaiting_qualified_solution"

    qualified.sort(
        key=lambda c: (
            int(c.get("stats", {}).get("total_delta_lines") or 0),
            int(c.get("stats", {}).get("changed_files") or 0),
            int(c.get("duration_ms") or 0),
        )
    )
    for idx, c in enumerate(qualified, start=1):
        c["rank"] = idx
    return qualified[0]["id"], "merit_winner_selected"


class ArenaRunner:
    """Runs 2-contender coding evaluations in isolated Git worktrees."""

    def __init__(self, data_root: Path):
        self.data_root = Path(data_root).resolve()
        self._wt_mgr = WorktreeManager(self.data_root)
        self._test_runner = WorkspaceTestRunner(self.data_root / "arena_test_worktrees")
        self._lock = threading.RLock()
        self._runs: dict[str, dict[str, Any]] = {}

    def start_arena(
        self,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        goal: str,
        contenders: list[dict[str, Any]],
        selection_context: str = "",
        test_command: str | None = None,
        protected_globs: list[str] | None = None,
        timeout_s: float = 180.0,
        wait: bool = False,
    ) -> dict[str, Any]:
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("Goal prompt is required for Compare Solutions Arena.")
        if len(contenders) != 2:
            raise ValueError("Compare Solutions Arena requires exactly 2 contenders.")

        arena_id = f"arena_{uuid.uuid4().hex[:10]}"
        globs = protected_globs if protected_globs is not None else list(DEFAULT_PROTECTED_GLOBS)
        full_prompt = (
            f"{selection_context.strip()}\n\n{clean_goal}"
            if selection_context.strip()
            else clean_goal
        )

        contender_records: list[dict[str, Any]] = []
        for idx, raw in enumerate(contenders, start=1):
            kind = str(raw.get("kind") or "model").strip().lower()
            if kind not in ("model", "external_cli"):
                raise ValueError(f"Unsupported contender kind: {kind!r}")
            cid = f"c{idx}"
            label = str(
                raw.get("label")
                or (raw.get("harness_id") if kind == "external_cli" else raw.get("model"))
                or f"Contender {idx}"
            )
            contender_records.append({
                "id": cid,
                "kind": kind,
                "label": label,
                "provider": raw.get("provider"),
                "model": raw.get("model") or "",
                "effort": raw.get("effort") or "Low",
                "harness_id": raw.get("harness_id"),
                "status": "running",
                "answer": "",
                "error": None,
                "stats": {"changed_files": 0, "added_lines": 0, "deleted_lines": 0, "total_delta_lines": 0},
                "edits": [],
                "test_passed": None,
                "test_exit_code": None,
                "test_output": "",
                "duration_ms": None,
                "merit_qualified": False,
                "rank": None,
            })

        arena_rec: dict[str, Any] = {
            "id": arena_id,
            "workspace_id": workspace_id,
            "goal": clean_goal,
            "test_command": test_command or "",
            "status": "running",
            "winner_id": None,
            "verdict": "running",
            "contenders": contender_records,
            "adopted_proposal_id": None,
            "started_at": time.time(),
            "finished_at": None,
        }
        with self._lock:
            self._runs[arena_id] = arena_rec

        done_evt = threading.Event()

        def _execute_one(c_rec: dict[str, Any]) -> dict[str, Any]:
            t0 = time.time()
            parent_root = Path(workspace_root).resolve()
            wt = self._wt_mgr.create_worktree(
                workspace_id=workspace_id,
                workspace_root=parent_root,
                label=f"arena-{c_rec['id']}",
                register_workspace=True,
            )
            wt_root = Path(wt["worktree_root"]).resolve()
            wt_wid = str(wt["worktree_workspace_id"])
            tmp_prop_store = ProposalStore(self.data_root / "arena_tmp_proposals" / arena_id / c_rec["id"])
            tmp_ckpt_store = CheckpointStore(self.data_root / "arena_tmp_checkpoints" / arena_id / c_rec["id"])

            try:
                overlay_workspace_dirty_files(parent_root, wt_root, protected_globs=globs)
                before_snap = snapshot_workspace_files(wt_root, protected_globs=globs)

                if c_rec["kind"] == "external_cli":
                    adapters = _load_configured_adapters()
                    hid = str(c_rec.get("harness_id") or "")
                    spec = adapters.get(hid)
                    if not spec:
                        raise ValueError(f"Unknown external CLI harness: {hid!r}")
                    binary = spec["binary"]
                    import os as _os
                    import shutil as _shutil
                    resolved = binary if Path(binary).is_file() and _os.access(binary, _os.X_OK) else _shutil.which(binary)
                    if not resolved:
                        raise FileNotFoundError(f"External CLI {binary!r} not found on PATH.")
                    argv = [
                        (resolved if i == 0 and tok == binary else tok.replace("{goal}", full_prompt))
                        for i, tok in enumerate(spec["argv_template"])
                    ]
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
                    try:
                        out_txt, _ = proc.communicate(timeout=max(2.0, float(timeout_s)))
                    except subprocess.TimeoutExpired as exc:
                        _kill_process_group(proc)
                        raise TimeoutError(f"External CLI timed out after {timeout_s}s") from exc
                    c_rec["answer"] = (out_txt or "").strip()[:4000]
                    if proc.returncode != 0:
                        c_rec["status"] = "failed"
                        c_rec["error"] = f"CLI exited with code {proc.returncode}"
                else:
                    # Built-in model turn running against the isolated worktree
                    ans_parts: list[str] = []
                    err_parts: list[str] = []
                    staged_prop_ids: list[str] = []

                    async def _drive_model() -> None:
                        async for ev in agent.run_turn(
                            goal=full_prompt,
                            history=[],
                            active_project=None,
                            model=str(c_rec["model"]),
                            provider=c_rec.get("provider"),
                            effort=str(c_rec.get("effort") or "Low"),
                            permission_mode="auto",
                            workspace_root=str(wt_root),
                            workspace_rules={"workspace_id": wt_wid, "protected": list(globs)},
                            turn_id=f"{arena_id}_{c_rec['id']}",
                        ):
                            et = ev.get("type")
                            if et == "delta" and ev.get("scope") == "answer":
                                ans_parts.append(str(ev.get("text") or ""))
                            elif et == "error":
                                err_parts.append(str(ev.get("text") or ""))
                            elif et == "patch_proposed":
                                p_obj = ev.get("proposal") or {}
                                if p_obj.get("id"):
                                    staged_prop_ids.append(str(p_obj["id"]))

                    asyncio.run(_drive_model())
                    c_rec["answer"] = "".join(ans_parts).strip()

                    # Apply any `propose_patch` proposals emitted during the turn onto THIS isolated worktree
                    # so the test suite verifies the contender's proposed code!
                    global_prop_store = ProposalStore(config.REPO_ROOT / "proposals")
                    for pid in staged_prop_ids:
                        try:
                            global_prop_store.apply_proposal(
                                pid,
                                workspace_id=wt_wid,
                                workspace_root=wt_root,
                                checkpoint_store=tmp_ckpt_store,
                            )
                        except Exception as apply_exc:
                            err_parts.append(f"Patch apply failed: {apply_exc}")

                    if err_parts and not staged_prop_ids:
                        c_rec["status"] = "failed"
                        c_rec["error"] = "; ".join(err_parts)

                # Extract net file edits inside this worktree
                edits, stats = extract_edits_from_snapshot(before_snap, wt_root, protected_globs=globs)
                c_rec["edits"] = edits
                c_rec["stats"] = stats

                if c_rec["status"] != "failed":
                    if len(edits) == 0:
                        c_rec["status"] = "succeeded"
                        c_rec["test_passed"] = False
                        c_rec["test_output"] = "No file modifications produced by contender."
                    else:
                        tr = self._test_runner.start_run(
                            workspace_id=wt_wid,
                            workspace_root=wt_root,
                            command=(test_command or "").strip() or None,
                            use_worktree=False,
                            proposal_store=tmp_prop_store,
                            checkpoint_store=tmp_ckpt_store,
                            timeout_s=min(120.0, float(timeout_s)),
                            wait=True,
                        )
                        c_rec["test_passed"] = tr.get("status") == "passed" and tr.get("exit_code") == 0
                        c_rec["test_exit_code"] = tr.get("exit_code")
                        c_rec["test_output"] = str(tr.get("output") or "")[:8000]
                        c_rec["status"] = "succeeded"
            except Exception as exc:
                c_rec["status"] = "failed"
                c_rec["error"] = str(exc)
                c_rec["test_passed"] = False
            finally:
                c_rec["duration_ms"] = int((time.time() - t0) * 1000)
                try:
                    self._wt_mgr.remove_worktree(wt["id"], workspace_id=workspace_id, force=True)
                except Exception:
                    pass
            return c_rec

        def _coordinator() -> None:
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(_execute_one, contender_records))
                winner_id, verdict = _rank_contenders(results)
                with self._lock:
                    rec = self._runs[arena_id]
                    rec["contenders"] = results
                    rec["winner_id"] = winner_id
                    rec["verdict"] = verdict
                    rec["status"] = "completed"
                    rec["finished_at"] = time.time()
            finally:
                done_evt.set()

        t = threading.Thread(target=_coordinator, daemon=True)
        t.start()
        if wait:
            done_evt.wait(timeout=max(5.0, float(timeout_s) * 2 + 10.0))
        return self.get_arena(arena_id, workspace_id=workspace_id)

    def _public_view(self, rec: dict[str, Any]) -> dict[str, Any]:
        out = dict(rec)
        # Keep response payload compact by summarizing file paths rather than shipping raw full contents twice
        pub_c: list[dict[str, Any]] = []
        for c in rec.get("contenders", []):
            cc = {k: v for k, v in c.items() if k != "edits"}
            cc["edited_paths"] = [e["path"] for e in c.get("edits", [])]
            pub_c.append(cc)
        out["contenders"] = pub_c
        return out

    def get_arena(self, arena_id: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(arena_id)
            if not rec or (workspace_id and rec.get("workspace_id") != workspace_id):
                raise FileNotFoundError(f"Arena run not found: {arena_id}")
            return self._public_view(rec)

    def list_arenas(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            items = [self._public_view(r) for r in self._runs.values() if r.get("workspace_id") == workspace_id]
        items.sort(key=lambda x: float(x.get("started_at") or 0), reverse=True)
        return items

    def adopt_contender(
        self,
        arena_id: str,
        contender_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        proposal_store: ProposalStore,
        protected_globs: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(arena_id)
            if not rec or rec.get("workspace_id") != workspace_id:
                raise FileNotFoundError(f"Arena run not found: {arena_id}")
            target = next((c for c in rec.get("contenders", []) if c["id"] == contender_id), None)
            if not target:
                raise FileNotFoundError(f"Contender {contender_id!r} not found in {arena_id}")
            edits = list(target.get("edits") or [])
        if not edits:
            raise ValueError(f"Contender {target['label']!r} produced no file edits to stage.")
        prop = proposal_store.create_proposal(
            workspace_id=workspace_id,
            workspace_root=Path(workspace_root).resolve(),
            edits=edits,
            summary=f"[Compare: {target['label']}] {rec['goal'][:72]}",
            protected_globs=protected_globs,
        )
        with self._lock:
            self._runs[arena_id]["adopted_proposal_id"] = prop["id"]
        return {"ok": True, "arena_id": arena_id, "contender_id": contender_id, "proposal": prop}
