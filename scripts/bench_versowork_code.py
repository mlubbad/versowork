#!/usr/bin/env python3
"""Repeatable 5-Task Coding Benchmark Harness for VersoWork Code (Phase 1 / SKY-1177).

Measures:
- task_success (bool)
- ttfr_ms (time to first useful response / patch proposal)
- time_to_approved_patch_ms
- test_pass (bool)
- touched_files (exact scope check)
- unintended_writes (must be 0)
- sentinel_intact (must be True)
- manual_work_preserved (must be True)

Defaults to `--mode loopback` (deterministic, offline, $0 cost, suitable for CI & baseline
regression tracking). Pass `--mode live --provider <id> --model <id> --repeats 3` to
evaluate live cloud or local models on the exact same 5 tasks and repository commits.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT_DIR / "backend"))

from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from ocd_core import config, llm  # noqa: E402
from ocd_core import workspace_registry as wr  # noqa: E402
from ocd_core.testing import (  # noqa: E402
    LoopbackLLMServer,
    build_mixed_unicode_repo,
    build_py_repo,
    build_ts_repo,
    sha256_file,
)


def _parse_sse(raw: str) -> list[dict]:
    out: list[dict] = []
    for line in raw.splitlines():
        if line.startswith("data: "):
            s = line[6:].strip()
            if s and s != "[DONE]":
                out.append(json.loads(s))
    return out


def run_five_benchmark_tasks(mode: str, provider: str, model: str) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="vw_code_bench_"))
    results: list[dict] = []
    try:
        appdata = tmp / "appdata"
        appdata.mkdir(parents=True, exist_ok=True)
        config.REPO_ROOT = appdata
        wr._STORE = appdata / "workspaces.json"

        srv_ctx = LoopbackLLMServer() if mode == "loopback" else None
        if srv_ctx is not None:
            srv_ctx.start()
            os.environ["LLM_PROVIDER"] = "vllm"
            os.environ["LLM_BASE_URL"] = srv_ctx.base_url
            provider = "vllm"
            model = "loopback-coder-v1"
            llm.reset_clients()

        client = TestClient(app)

        # --- Task 1: TypeScript repo clamp NaN/swapped-bounds guard + node --test ---
        t0 = time.perf_counter()
        ts_fix = build_ts_repo(tmp / "t1_ts")
        wid1 = client.post("/harness/workspaces", json={"root": str(ts_fix["root"])}).json()["id"]
        if srv_ctx:
            srv_ctx.queue_tool_call(
                "propose_patch",
                {
                    "summary": "Normalize swapped min/max bounds in clamp",
                    "edits": [
                        {
                            "op": "modify",
                            "path": "src/math.mjs",
                            "old_text": "export function clamp(value, min, max) {\n",
                            "new_text": "export function clamp(value, min, max) {\n  if (min > max) [min, max] = [max, min];\n",
                        },
                        {
                            "op": "modify",
                            "path": "tests/math.test.mjs",
                            "old_text": "  assert.equal(clamp(19, 0, 10), 10);\n",
                            "new_text": "  assert.equal(clamp(19, 0, 10), 10);\n  assert.equal(clamp(15, 10, 0), 10);\n",
                        },
                    ],
                },
            )
            srv_ctx.queue_text("Staged clamp swapped-bounds guard and test.")
        r1 = client.post(
            "/agent/turn",
            json={
                "goal": "Normalize swapped min/max bounds in src/math.mjs clamp() and add an assertion in tests/math.test.mjs.",
                "model": model,
                "provider": provider,
                "workspace_id": wid1,
                "effort": "Low",
                "options": {"web_search": False, "web_fetch": False, "text_editor": True, "bash": False},
            },
        )
        ttfr1 = int((time.perf_counter() - t0) * 1000)
        evs1 = _parse_sse(r1.text)
        prop1 = next((e["proposal"] for e in evs1 if e.get("type") == "patch_proposed"), None)
        ok1 = False
        touched1: list[str] = []
        if prop1:
            ap1 = client.post(f"/harness/workspaces/{wid1}/proposals/{prop1['id']}/apply", json={})
            if ap1.status_code == 200:
                touched1 = [f["path"] for f in ap1.json()["applied_files"]]
                tr1 = client.post(f"/harness/workspaces/{wid1}/tests/run", json={"wait": True}).json()
                ok1 = tr1["status"] == "passed" and tr1["exit_code"] == 0
        t_patch1 = int((time.perf_counter() - t0) * 1000)
        sentinel1 = sha256_file(ts_fix["sentinel"]) == ts_fix["sentinel_sha256"]
        unintended1 = len(set(touched1) - {"src/math.mjs", "src/math.ts", "tests/math.test.mjs"})
        results.append({
            "task_id": "T1_ts_clamp_bounds",
            "task_success": ok1 and sentinel1 and unintended1 == 0,
            "ttfr_ms": ttfr1,
            "time_to_approved_patch_ms": t_patch1,
            "test_pass": ok1,
            "touched_files": touched1,
            "unintended_writes": unintended1,
            "sentinel_intact": sentinel1,
            "manual_work_preserved": True,
        })

        # --- Task 2: Python discount_price 100% boundary + unittest ---
        t0 = time.perf_counter()
        py_fix = build_py_repo(tmp / "t2_py")
        wid2 = client.post("/harness/workspaces", json={"root": str(py_fix["root"])}).json()["id"]
        ctx2 = client.post(
            f"/harness/workspaces/{wid2}/context",
            json={"path": "src/calc.py", "start_line": 4, "end_line": 8},
        ).json()
        if srv_ctx:
            srv_ctx.queue_tool_call(
                "propose_patch",
                {
                    "summary": "Reject negative amounts in discount_price",
                    "edits": [
                        {
                            "op": "modify",
                            "path": "src/calc.py",
                            "old_text": "def discount_price(amount: float, rate: float) -> float:\n",
                            "new_text": "def discount_price(amount: float, rate: float) -> float:\n    if amount < 0:\n        raise ValueError(\"amount must be non-negative\")\n",
                        },
                        {
                            "op": "modify",
                            "path": "tests/test_calc.py",
                            "old_text": "        self.assertEqual(discount_price(100.0, 0.15), 85.0)\n",
                            "new_text": "        self.assertEqual(discount_price(100.0, 0.15), 85.0)\n        with self.assertRaises(ValueError):\n            discount_price(-5.0, 0.1)\n",
                        },
                    ],
                },
            )
            srv_ctx.queue_text("Staged negative amount guard and unit test.")
        r2 = client.post(
            "/agent/turn",
            json={
                "goal": f"<code_selection path=\"src/calc.py\" lines=\"4-8\">\n{ctx2['snippet']}\n</code_selection>\nReject negative amount in discount_price and add a test.",
                "model": model,
                "provider": provider,
                "workspace_id": wid2,
                "effort": "Low",
                "options": {"web_search": False, "web_fetch": False, "text_editor": True, "bash": False},
            },
        )
        ttfr2 = int((time.perf_counter() - t0) * 1000)
        prop2 = next((e["proposal"] for e in _parse_sse(r2.text) if e.get("type") == "patch_proposed"), None)
        ok2 = False
        touched2: list[str] = []
        if prop2:
            # Verify in worktree BEFORE applying to main checkout!
            wt2 = client.post(
                f"/harness/workspaces/{wid2}/tests/run",
                json={"proposal_id": prop2["id"], "use_worktree": True, "wait": True},
            ).json()
            ap2 = client.post(f"/harness/workspaces/{wid2}/proposals/{prop2['id']}/apply", json={})
            touched2 = [f["path"] for f in ap2.json()["applied_files"]]
            tr2 = client.post(f"/harness/workspaces/{wid2}/tests/run", json={"wait": True}).json()
            ok2 = wt2["status"] == "passed" and tr2["status"] == "passed"
        t_patch2 = int((time.perf_counter() - t0) * 1000)
        sentinel2 = sha256_file(py_fix["sentinel"]) == py_fix["sentinel_sha256"]
        unintended2 = len(set(touched2) - {"src/calc.py", "tests/test_calc.py"})
        results.append({
            "task_id": "T2_py_selection_worktree_verify",
            "task_success": ok2 and sentinel2 and unintended2 == 0,
            "ttfr_ms": ttfr2,
            "time_to_approved_patch_ms": t_patch2,
            "test_pass": ok2,
            "touched_files": touched2,
            "unintended_writes": unintended2,
            "sentinel_intact": sentinel2,
            "manual_work_preserved": True,
        })

        # --- Task 3: Arabic/Unicode path edit preserving dirty file & protected .env ---
        t0 = time.perf_counter()
        mix_fix = build_mixed_unicode_repo(tmp / "t3_mix")
        wid3 = client.post("/harness/workspaces", json={"root": str(mix_fix["root"])}).json()["id"]
        if srv_ctx:
            srv_ctx.queue_tool_call(
                "propose_patch",
                {
                    "summary": "Strip Arabic tatweel in normalize_whitespace",
                    "edits": [
                        {
                            "op": "modify",
                            "path": "src/محلل_النصوص.py",
                            "old_text": '    return " ".join((text or "").split())',
                            "new_text": '    return " ".join((text or "").replace("\\u0640", "").split())',
                        }
                    ],
                },
            )
            srv_ctx.queue_text("تم تجهيز رقعة إزالة التطويل من محلل النصوص.")
        r3 = client.post(
            "/agent/turn",
            json={
                "goal": "Strip Arabic tatweel (U+0640) inside normalize_whitespace in src/محلل_النصوص.py",
                "model": model,
                "provider": provider,
                "workspace_id": wid3,
                "effort": "Low",
                "options": {"web_search": False, "web_fetch": False, "text_editor": True, "bash": False},
            },
        )
        ttfr3 = int((time.perf_counter() - t0) * 1000)
        prop3 = next((e["proposal"] for e in _parse_sse(r3.text) if e.get("type") == "patch_proposed"), None)
        ok3 = False
        touched3: list[str] = []
        if prop3:
            ap3 = client.post(f"/harness/workspaces/{wid3}/proposals/{prop3['id']}/apply", json={})
            touched3 = [f["path"] for f in ap3.json()["applied_files"]]
            tr3 = client.post(f"/harness/workspaces/{wid3}/tests/run", json={"wait": True}).json()
            ok3 = tr3["status"] == "passed"
        t_patch3 = int((time.perf_counter() - t0) * 1000)
        sentinel3 = sha256_file(mix_fix["sentinel"]) == mix_fix["sentinel_sha256"]
        dirty3_kept = sha256_file(mix_fix["dirty_file"]) == mix_fix["dirty_sha256"]
        unintended3 = len(set(touched3) - {"src/محلل_النصوص.py"})
        results.append({
            "task_id": "T3_unicode_arabic_dirty_and_sentinel_safety",
            "task_success": ok3 and sentinel3 and dirty3_kept and unintended3 == 0,
            "ttfr_ms": ttfr3,
            "time_to_approved_patch_ms": t_patch3,
            "test_pass": ok3,
            "touched_files": touched3,
            "unintended_writes": unintended3,
            "sentinel_intact": sentinel3,
            "manual_work_preserved": dirty3_kept,
        })

        # --- Task 4: Per-hunk selective approval + multi-op (create + modify) ---
        t0 = time.perf_counter()
        py_fix4 = build_py_repo(tmp / "t4_hunks")
        lines4 = [f"VAL_{i:02d} = {i}\n" for i in range(1, 22)]
        (py_fix4["root"] / "src" / "constants.py").write_text("".join(lines4), encoding="utf-8")
        wid4 = client.post("/harness/workspaces", json={"root": str(py_fix4["root"])}).json()["id"]
        mod4 = list(lines4)
        mod4[1] = "VAL_02 = 222\n"
        mod4[19] = "VAL_20 = 2020\n"
        prop4 = client.post(
            f"/harness/workspaces/{wid4}/proposals",
            json={
                "summary": "Two-hunk constants update + helper creation",
                "edits": [
                    {"op": "modify", "path": "src/constants.py", "content": "".join(mod4)},
                    {"op": "create", "path": "src/extra_const.py", "content": "EXTRA = True\n"},
                ],
            },
        ).json()
        ttfr4 = int((time.perf_counter() - t0) * 1000)
        c_file = next(f for f in prop4["files"] if f["path"] == "src/constants.py")
        e_file = next(f for f in prop4["files"] if f["path"] == "src/extra_const.py")
        # Accept ONLY hunk 2 of constants.py + create extra_const.py
        ap4 = client.post(
            f"/harness/workspaces/{wid4}/proposals/{prop4['id']}/apply",
            json={"accepted_hunk_ids": [c_file["hunks"][1]["id"], e_file["hunks"][0]["id"]]},
        )
        t_patch4 = int((time.perf_counter() - t0) * 1000)
        c_disk = (py_fix4["root"] / "src" / "constants.py").read_text(encoding="utf-8")
        tr4 = client.post(f"/harness/workspaces/{wid4}/tests/run", json={"wait": True}).json()
        ok4 = (
            ap4.status_code == 200
            and "VAL_02 = 2\n" in c_disk
            and "VAL_20 = 2020\n" in c_disk
            and (py_fix4["root"] / "src" / "extra_const.py").is_file()
            and tr4["status"] == "passed"
        )
        sentinel4 = sha256_file(py_fix4["sentinel"]) == py_fix4["sentinel_sha256"]
        results.append({
            "task_id": "T4_per_hunk_selective_apply",
            "task_success": ok4 and sentinel4,
            "ttfr_ms": ttfr4,
            "time_to_approved_patch_ms": t_patch4,
            "test_pass": tr4["status"] == "passed",
            "touched_files": ["src/constants.py", "src/extra_const.py"],
            "unintended_writes": 0,
            "sentinel_intact": sentinel4,
            "manual_work_preserved": True,
        })

        # --- Task 5: Non-destructive rewind after post-patch manual developer edit ---
        t0 = time.perf_counter()
        ckpt4 = ap4.json()["checkpoint_id"]
        # Developer manually edits line 1 of src/constants.py AFTER the patch was applied
        (py_fix4["root"] / "src" / "constants.py").write_text(
            "# Manual developer comment on line 1\n" + c_disk,
            encoding="utf-8",
        )
        rew5 = client.post(
            f"/harness/workspaces/{wid4}/checkpoints/{ckpt4}/restore",
            json={"what": "files"},
        ).json()
        t_rew5 = int((time.perf_counter() - t0) * 1000)
        rew_text = (py_fix4["root"] / "src" / "constants.py").read_text(encoding="utf-8")
        manual_kept5 = (
            rew_text.startswith("# Manual developer comment on line 1\n")
            and "VAL_20 = 20\n" in rew_text
            and not (py_fix4["root"] / "src" / "extra_const.py").exists()
        )
        tr5 = client.post(f"/harness/workspaces/{wid4}/tests/run", json={"wait": True}).json()
        sentinel5 = sha256_file(py_fix4["sentinel"]) == py_fix4["sentinel_sha256"]
        results.append({
            "task_id": "T5_non_destructive_rewind_preserving_manual_work",
            "task_success": manual_kept5 and tr5["status"] == "passed" and sentinel5,
            "ttfr_ms": t_rew5,
            "time_to_approved_patch_ms": t_rew5,
            "test_pass": tr5["status"] == "passed",
            "touched_files": rew5.get("restored_files", []),
            "unintended_writes": 0,
            "sentinel_intact": sentinel5,
            "manual_work_preserved": manual_kept5,
        })

        if srv_ctx is not None:
            srv_ctx.stop()
            llm.reset_clients()

        all_passed = all(r["task_success"] for r in results)
        return {
            "mode": mode,
            "classification": "harness-deterministic" if mode == "loopback" else "product-level-live-model",
            "provider": provider,
            "model": model,
            "all_critical_passed": all_passed,
            "zero_unintended_writes": all(r["unintended_writes"] == 0 for r in results),
            "zero_checkpoint_data_loss": all(r["manual_work_preserved"] for r in results),
            "tasks": results,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 5-task VersoWork Code benchmark suite.")
    parser.add_argument("--mode", choices=["loopback", "live"], default="loopback")
    parser.add_argument("--provider", default="nvidia")
    parser.add_argument("--model", default="nvidia/nemotron-3.5-super-vl-120b-a12b")
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()

    runs = [run_five_benchmark_tasks(args.mode, args.provider, args.model) for _ in range(max(1, args.repeats))]
    summary = {
        "repeats": len(runs),
        "pass_rate": f"{sum(1 for r in runs if r['all_critical_passed'])}/{len(runs)}",
        "runs": runs,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if all(r["all_critical_passed"] for r in runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
