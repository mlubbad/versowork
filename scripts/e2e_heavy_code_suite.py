#!/usr/bin/env python3
"""Full-Stack Heavy E2E & Adversarial Verification Suite for VersoWork Code (SKY-1181).

Modes:
1. ``python3 scripts/e2e_heavy_code_suite.py`` (default):
   Boots a real ``uvicorn.Server`` FastAPI backend + ``LoopbackLLMServer`` on isolated
   loopback ports against a fresh AppData directory and a real multi-branch Git repository
   (containing Python tests, Arabic ``src/محلل_النصوص.py``, a live web preview app in ``web/``,
   ``.versowork/launch.json``, and an ``AI Hulud`` untrusted config trap), executes 12 heavy
   real-network E2E scenarios over HTTP, and asserts 100% pass with 0 leaked child processes.

2. ``python3 scripts/e2e_heavy_code_suite.py --serve --api-port 18439 --web-port 1439``:
   Boots both the real ``uvicorn`` sidecar AND a static HTTP server serving ``desktop/dist``
   with the exact Tauri v2 ``Content-Security-Policy`` header from ``tauri.conf.json`` for
   live Chromium / Playwright browser E2E testing across 4 themes and responsive viewports.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import http.server
import json
import mimetypes
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
DESKTOP_DIR = REPO_ROOT / "desktop"
TAURI_CONF = DESKTOP_DIR / "src-tauri" / "tauri.conf.json"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return e.code, parsed
    except urllib.error.URLError as e:
        return 0, {"error": str(e)}


def prepare_isolated_environment(work_dir: Path, web_port: int = 1439) -> tuple[Path, int, Any, Any]:
    """Configure AppData, deterministic External CLI adapter, LoopbackLLMServer, and demo Git repo."""
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    appdata = work_dir / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    os.environ["OCD_DATA_DIR"] = str(appdata)

    mock_cli = work_dir / "mock_claude_cli.py"
    mock_cli.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "goal = sys.argv[1] if len(sys.argv) > 1 else 'fix'\n"
        "p = pathlib.Path('src/calc.py')\n"
        "txt = p.read_text('utf-8')\n"
        "extra = '\\n# cli-audit-1\\n# cli-audit-2\\n# cli-audit-3\\n'\n"
        "if 'amount < 0' not in txt:\n"
        "    txt = txt.replace('if rate < 0 or rate > 1:', 'if amount < 0:\\n        raise ValueError(\"negative amount\")\\n    if rate < 0 or rate > 1:') + extra\n"
        "p.write_text(txt, 'utf-8')\n"
        "print('External CLI completed in isolated worktree for:', goal[:56])\n",
        encoding="utf-8",
    )
    mock_cli.chmod(mock_cli.stat().st_mode | stat.S_IXUSR)

    os.environ["OCD_EXTERNAL_CLI_ADAPTERS"] = json.dumps(
        {
            "claude-sandbox": {
                "label": "Claude Code CLI (Sandbox)",
                "binary": str(mock_cli),
                "argv_template": [str(mock_cli), "{goal}"],
            }
        }
    )

    from ocd_core import config, llm, settings
    from ocd_core import workspace_registry as wr
    from ocd_core.testing import LoopbackLLMServer, build_mixed_unicode_repo, build_py_repo

    config.REPO_ROOT = appdata
    wr._STORE = appdata / "workspaces.json"

    repo_dir = work_dir / "demo-repo"
    build_py_repo(repo_dir, init_git=False)
    build_mixed_unicode_repo(repo_dir, init_git=False)

    # Add an 8-line invariant block in src/calc.py so multi-hunk edits produce 2 distinct hunks
    calc_path = repo_dir / "src" / "calc.py"
    calc_orig = calc_path.read_text(encoding="utf-8")
    calc_path.write_text(
        calc_orig
        + "\n"
        + "".join(f"# invariant_anchor_{i}\n" for i in range(8))
        + "\ndef format_receipt(total: float) -> str:\n    return f'USD {total:.2f}'\n",
        encoding="utf-8",
    )

    # Add a live preview web app + `.versowork/launch.json` + one `.vscode/tasks.json` folderOpen warning
    preview_port = _pick_free_port()
    (repo_dir / "web").mkdir(exist_ok=True)
    (repo_dir / "web" / "index.html").write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>VersoWork Live Preview</title>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;background:#FAF9F5;color:#1D1B18;margin:0;padding:16px}"
        ".badge{display:inline-block;padding:3px 9px;border-radius:999px;background:#E8DFD3;color:#6E492D;font-size:11px;font-weight:600}"
        "h3{margin:8px 0 4px;font-size:16px}p{margin:0;font-size:12.5px;color:#686660}</style></head>"
        "<body><span class='badge'>LIVE PREVIEW · LOOPBACK READY</span>"
        "<h3>Local Dev Server Preview</h3>"
        "<p>Rendered inside VersoWork Code Workbench under Tauri v2 frame-src CSP.</p></body></html>",
        encoding="utf-8",
    )
    (repo_dir / ".versowork").mkdir(exist_ok=True)
    (repo_dir / ".versowork" / "launch.json").write_text(
        json.dumps(
            {
                "configurations": [
                    {
                        "name": "Web Preview Server",
                        "command": f"{sys.executable} -m http.server {preview_port} --bind 127.0.0.1 -d web",
                        "port": preview_port,
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (repo_dir / ".vscode").mkdir(exist_ok=True)
    (repo_dir / ".vscode" / "tasks.json").write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "tasks": [
                    {
                        "label": "Untrusted folderOpen sample",
                        "command": "echo sample",
                        "runOptions": {"runOn": "folderOpen"},
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=E2E", "-c", "user.email=e2e@versowork.local", "commit", "-m", "initial fixture"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )

    llm_srv = LoopbackLLMServer()
    llm_srv.start()
    os.environ["LLM_PROVIDER"] = "vllm"
    os.environ["LLM_BASE_URL"] = llm_srv.base_url
    llm.reset_clients()
    settings.save_settings({"provider": "vllm", "model": "loopback-coder-v1", "effort": "Low"})

    # Queue deterministic responses for Arena Contender A, /btw side queries, and revision turns
    llm_srv.queue_tool_call(
        "propose_patch",
        {
            "summary": "Surgical non-negative amount guard",
            "edits": [
                {
                    "op": "modify",
                    "path": "src/calc.py",
                    "old_text": "    if rate < 0 or rate > 1:",
                    "new_text": '    if amount < 0:\n        raise ValueError("amount must be >= 0")\n    if rate < 0 or rate > 1:',
                }
            ],
        },
    )
    llm_srv.queue_text("Staged surgical 2-line non-negative amount guard.")
    llm_srv.queue_text("Side answer (/btw): SHA-256 optimistic concurrency prevents overwriting concurrent disk edits.")
    llm_srv.queue_text("Addressed anchored hunk review comment and preserved formatting invariants.")
    llm_srv.queue_text("Background audit verified Arabic normalization in src/محلل_النصوص.py.")

    from app.main import app
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            f"http://127.0.0.1:{web_port}",
            f"http://localhost:{web_port}",
            "http://127.0.0.1:1420",
            "http://localhost:1420",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return repo_dir, preview_port, app, llm_srv


def run_12_stage_heavy_api_e2e() -> dict[str, Any]:
    import uvicorn
    from ocd_core.harness.code_workbench import get_lifecycle_manager

    work_dir = Path(tempfile.mkdtemp(prefix="vw_heavy_e2e_"))
    api_port = _pick_free_port()
    repo, preview_port, app, llm_srv = prepare_isolated_environment(work_dir)
    uv_srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning"))
    t = threading.Thread(target=uv_srv.run, daemon=True)
    t.start()

    base = f"http://127.0.0.1:{api_port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        code, _ = _http_json("GET", f"{base}/health", timeout=1.0)
        if code in (200, 401):
            break
        time.sleep(0.1)

    stages: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        stages.append({"stage": name, "passed": ok, "detail": detail})
        if not ok:
            raise AssertionError(f"Stage failed [{name}]: {detail}")

    try:
        # Stage 1: Attach Workspace
        st, ws = _http_json("POST", f"{base}/harness/workspaces", {"root": str(repo)})
        record("1_workspace_attach", st == 200 and "id" in ws, f"status={st} wid={ws.get('id')}")
        wid = ws["id"]

        # Stage 2: Arabic NFC Tree Authority
        st, tree = _http_json("GET", f"{base}/harness/workspaces/{wid}/tree")
        paths = {e["path"] for e in tree.get("entries", [])}
        record(
            "2_arabic_tree_authority",
            st == 200 and "src/محلل_النصوص.py" in paths and "src/calc.py" in paths,
            f"entries={len(paths)}",
        )

        # Stage 3: Repo Trust Shield (`AI Hulud` folderOpen task detection)
        st, trust = _http_json("GET", f"{base}/harness/workspaces/{wid}/trust")
        rules = {f["rule"] for f in trust.get("findings", [])}
        record(
            "3_repo_trust_ai_hulud_shield",
            st == 200 and trust.get("status") == "danger" and "vscode_auto_folder_open_task" in rules,
            f"status={trust.get('status')} rules={sorted(rules)}",
        )

        # Stage 4: Optimistic Concurrency SHA-256 Save & 409 Conflict Gate
        st, f_calc = _http_json("GET", f"{base}/harness/workspaces/{wid}/file?path=src/calc.py")
        orig_sha = f_calc["sha256"]
        orig_text = f_calc["content"]
        st_bad, _ = _http_json(
            "PUT",
            f"{base}/harness/workspaces/{wid}/file",
            {"path": "src/calc.py", "content": orig_text + "\n# edit\n", "expected_sha256": "0" * 64},
        )
        record("4_sha256_optimistic_concurrency_409", st_bad == 409, f"conflict_http={st_bad}")

        # Stage 5: Multi-Hunk Proposal + Anchored Review Comments + Revision Prompt
        proposed_calc = orig_text.replace(
            "    if rate < 0 or rate > 1:",
            '    if amount < 0:\n        raise ValueError("amount must be >= 0")\n    if rate < 0 or rate > 1:',
        ).replace("USD {total:.2f}", "SAR {total:.2f}")
        st, prop = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/proposals",
            {
                "summary": "Guard negative amount and update currency label",
                "edits": [{"op": "modify", "path": "src/calc.py", "content": proposed_calc}],
            },
        )
        pid = prop["id"]
        hunks = prop["files"][0]["hunks"]
        st_c, prop_c = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/proposals/{pid}/comments",
            {
                "file_path": "src/calc.py",
                "hunk_id": hunks[1]["id"],
                "body": "Keep USD currency prefix in format_receipt; only apply hunk 1.",
            },
        )
        st_rev, rev = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/proposals/{pid}/revision-prompt",
            {"extra_note": "Revise hunk 2"},
        )
        record(
            "5_anchored_hunk_comments_and_revision_prompt",
            st == 200 and len(hunks) == 2 and st_c == 200 and st_rev == 200 and "<patch_review_feedback" in rev["prompt"],
            f"hunks={len(hunks)} comments={len(prop_c.get('comments', []))}",
        )

        # Stage 6: Disposable Worktree Verification on Partial Hunks
        st_tr, tr = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/tests/run",
            {
                "use_worktree": True,
                "proposal_id": pid,
                "accepted_hunk_ids": [hunks[0]["id"]],
                "wait": True,
            },
        )
        record(
            "6_disposable_worktree_partial_hunk_test",
            st_tr == 200 and tr.get("status") == "passed" and tr.get("exit_code") == 0,
            f"test_status={tr.get('status')} exit={tr.get('exit_code')}",
        )

        # Stage 7: Partial Hunk Apply + Non-Destructive Byte-Exact Rewind
        st_ap, ap = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/proposals/{pid}/apply",
            {"accepted_hunk_ids": [hunks[0]["id"]]},
        )
        ckpt_id = ap["checkpoint_id"]
        st_rw, _ = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/checkpoints/{ckpt_id}/restore",
            {"what": "files", "force": False},
        )
        disk_sha_after_rewind = hashlib.sha256((repo / "src" / "calc.py").read_bytes()).hexdigest()
        record(
            "7_partial_apply_and_byte_exact_rewind",
            st_ap == 200 and st_rw == 200 and disk_sha_after_rewind == orig_sha,
            f"sha_match={disk_sha_after_rewind == orig_sha}",
        )

        # Stage 8: 4 Concurrent Session Worktrees + 4-Gate Preflight
        def _mk_wt(i: int) -> dict[str, Any]:
            sc, body = _http_json("POST", f"{base}/harness/workspaces/{wid}/worktrees", {"label": f"parallel-{i}"})
            assert sc == 200
            return body

        with ThreadPoolExecutor(max_workers=4) as ex:
            wts = list(ex.map(_mk_wt, range(4)))
        st_pf, pf = _http_json("GET", f"{base}/harness/workspaces/{wid}/worktrees/{wts[0]['id']}/preflight")
        record(
            "8_concurrent_worktrees_and_4gate_preflight",
            len({w["port"] for w in wts}) == 4 and st_pf == 200 and pf.get("gate4_conflict_free") is True,
            f"worktrees={len(wts)} conflict_free={pf.get('gate4_conflict_free')}",
        )

        # Stage 9: Workbench Live Background Dev-Server + HTTP Loopback Fetch + Zero-Orphan Reaper
        st_wb, wb_info = _http_json("GET", f"{base}/harness/workspaces/{wid}/workbench/processes")
        preset = wb_info["dev_server_presets"][0]
        st_srv, srv = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/workbench/exec",
            {
                "command": preset["command"],
                "kind": "dev_server",
                "label": preset["name"],
                "expected_port": preset["expected_port"],
                "background": True,
            },
        )
        srv_pid = srv["pid"]
        live_html = ""
        for _ in range(25):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{preview_port}/", timeout=1.0) as r:
                    live_html = r.read().decode("utf-8", errors="replace")
                    if "LIVE PREVIEW" in live_html:
                        break
            except Exception:
                time.sleep(0.1)
        st_reap, reap = _http_json("POST", f"{base}/harness/workspaces/{wid}/workbench/reap", {})
        time.sleep(0.1)
        record(
            "9_live_dev_server_preview_and_zero_orphan_reaper",
            st_srv == 200
            and "LIVE PREVIEW" in live_html
            and st_reap == 200
            and reap["reaped_count"] >= 1
            and not _pid_alive(srv_pid),
            f"reaped={reap.get('reaped_count')} pid_dead={not _pid_alive(srv_pid)}",
        )

        # Stage 10: /init Project Memory & /handoff Provenance
        st_in, _ = _http_json("POST", f"{base}/harness/workspaces/{wid}/memory/init", {"path": "VERSOWORK.md"})
        st_ho, ho = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/handoff",
            {"goal": "Finalize heavy E2E verification", "notes": "All 12 stages green"},
        )
        record(
            "10_project_memory_init_and_handoff",
            st_in == 200 and st_ho == 200 and (repo / "VERSOWORK.md").is_file() and (repo / ".versowork" / "HANDOFF.md").is_file(),
            f"handoff_branch={ho.get('branch')}",
        )

        # Stage 11: Sandboxed External CLI Adapter -> Staged Hunk Proposal Bridge
        st_cli, cli_run = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/external-runs",
            {"harness_id": "claude-sandbox", "goal": "Guard negative amounts"},
        )
        for _ in range(40):
            if cli_run.get("status") != "running":
                break
            time.sleep(0.12)
            _, cli_run = _http_json("GET", f"{base}/harness/workspaces/{wid}/external-runs/{cli_run['id']}")
        record(
            "11_sandboxed_external_cli_to_proposal_bridge",
            st_cli == 200 and cli_run.get("status") == "succeeded" and bool(cli_run.get("proposal_id")),
            f"cli_status={cli_run.get('status')} proposal_id={cli_run.get('proposal_id')}",
        )

        # Stage 12: 2-Contender Merit-Only Compare Arena (Model Contender A vs Sandboxed CLI Contender B)
        st_ar, arena = _http_json(
            "POST",
            f"{base}/harness/workspaces/{wid}/arena",
            {
                "goal": "Reject negative amounts in calc.py",
                "contenders": [
                    {"kind": "model", "provider": "vllm", "model": "loopback-coder-v1", "label": "Surgical Model"},
                    {"kind": "external_cli", "harness_id": "claude-sandbox", "label": "Sandbox CLI"},
                ],
                "test_command": f"{sys.executable} -m pytest -q",
                "wait": True,
            },
            timeout=60.0,
        )
        c_win = next(c for c in arena["contenders"] if c["id"] == arena["winner_id"])
        record(
            "12_merit_only_2contender_arena",
            st_ar == 200
            and arena["verdict"] == "merit_winner_selected"
            and c_win["merit_qualified"] is True
            and c_win["rank"] == 1
            and c_win["label"] == "Surgical Model",
            f"winner={c_win['label']} delta={c_win['stats']['total_delta_lines']}",
        )

        for w in wts:
            _http_json("POST", f"{base}/harness/workspaces/{wid}/worktrees/{w['id']}/remove", {"force": True})

        return {"ok": True, "total_stages": len(stages), "passed_stages": len(stages), "stages": stages}
    finally:
        get_lifecycle_manager().reap_all()
        uv_srv.should_exit = True
        llm_srv.stop()
        shutil.rmtree(work_dir, ignore_errors=True)


def serve_live_preview_stack(api_port: int, web_port: int, work_dir: Path) -> None:
    import uvicorn
    from ocd_core.harness.code_workbench import get_lifecycle_manager

    repo, preview_port, app, llm_srv = prepare_isolated_environment(work_dir, web_port=web_port)
    csp_raw = json.loads(TAURI_CONF.read_text(encoding="utf-8"))["app"]["security"]["csp"]
    csp = csp_raw.replace(
        "http://127.0.0.1:18410",
        f"http://127.0.0.1:18410 http://127.0.0.1:{api_port}",
    ).replace(
        "ws://127.0.0.1:18410",
        f"ws://127.0.0.1:18410 ws://127.0.0.1:{api_port}",
    )

    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("font/woff2", ".woff2")
    mimetypes.add_type("font/ttf", ".ttf")

    class CspStaticHandler(http.server.SimpleHTTPRequestHandler):
        def end_headers(self) -> None:
            self.send_header("Content-Security-Policy", csp)
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    handler = functools.partial(CspStaticHandler, directory=str(DESKTOP_DIR / "dist"))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", web_port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    uv_srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning"))
    threading.Thread(target=uv_srv.run, daemon=True).start()

    meta = {
        "api_url": f"http://127.0.0.1:{api_port}",
        "web_url": f"http://127.0.0.1:{web_port}",
        "demo_repo": str(repo),
        "preview_port": preview_port,
    }
    (work_dir / "stack_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta), flush=True)

    def _shutdown(*_a: Any) -> None:
        get_lifecycle_manager().reap_all()
        httpd.shutdown()
        uv_srv.should_exit = True
        llm_srv.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    while True:
        time.sleep(0.5)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true", help="Serve live backend + Tauri-CSP frontend")
    ap.add_argument("--api-port", type=int, default=18439)
    ap.add_argument("--web-port", type=int, default=1439)
    ap.add_argument(
        "--work-dir",
        type=str,
        default="/Users/muhammed/.hermes/cache/scratch/vw_nextgen_e2e",
    )
    args = ap.parse_args()
    if args.serve:
        serve_live_preview_stack(args.api_port, args.web_port, Path(args.work_dir))
    else:
        report = run_12_stage_heavy_api_e2e()
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
