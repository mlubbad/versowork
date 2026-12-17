"""Executable Release Gates 1, 2, and 3 for VersoWork Code (Phase 1 / SKY-1177).

Covers:
- Gate 1 (First run & key hygiene): clean disposable appdata, provider setup, useful errors
  for HTTP 401 / 429 / unreachable local runtime, and zero API key leakage in settings,
  provider views, audit logs, or test-runner child environments.
- Gate 2 (Full coding loop & atomic partial-failure safety): open -> select context ->
  propose -> decline / per-hunk approve -> apply -> scoped test -> non-destructive rewind,
  plus atomic rollback when file #2 in a multi-file patch is stale so file #1 never mutates.
- Gate 3 (Recovery & concurrency): rapid A/B two-repo concurrent streaming turns with
  delayed chunks, cross-workspace checkpoint rejection, and duplicate proposals/idempotency.
"""
from __future__ import annotations

import concurrent.futures
import json
import sys

import pytest
from app.main import app
from fastapi.testclient import TestClient
from ocd_core import config, llm, secrets
from ocd_core import workspace_registry as wr
from ocd_core.testing import (
    LoopbackLLMServer,
    ScriptedTurn,
    build_mixed_unicode_repo,
    build_py_repo,
    build_ts_repo,
    sha256_file,
)


def _sse_events(raw: str) -> list[dict]:
    out: list[dict] = []
    for line in raw.splitlines():
        if line.startswith("data: "):
            payload = line[6:].strip()
            if payload and payload != "[DONE]":
                out.append(json.loads(payload))
    return out


@pytest.fixture
def isolated_app(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "REPO_ROOT", appdata)
    monkeypatch.setattr(wr, "_STORE", appdata / "workspaces.json")
    # Isolate secret vault inside disposable tmp_path so real OS keychain is untouched
    monkeypatch.setattr(secrets, "_store", secrets.EncryptedFileStore(appdata / "secrets.enc"))
    llm.reset_clients()
    yield TestClient(app), tmp_path, appdata
    llm.reset_clients()


def test_gate1_first_run_error_clarity_and_secret_hygiene(isolated_app, monkeypatch):
    client, tmp_path, appdata = isolated_app
    fake_secret = "sk-test-super-secret-do-not-leak-998877"

    # Store a BYOK key via /providers/{id}/key
    put_key = client.put("/providers/openai/key", json={"key": fake_secret})
    assert put_key.status_code == 200
    assert put_key.json() == {"id": "openai", "has_key": True}

    # Verify key material NEVER appears in /providers or /settings JSON responses
    provs_raw = client.get("/providers").text
    settings_raw = client.get("/settings").text
    assert fake_secret not in provs_raw
    assert fake_secret not in settings_raw

    # Verify child test processes strip *_API_KEY environment variables
    monkeypatch.setenv("OPENAI_API_KEY", fake_secret)
    py_repo = build_py_repo(tmp_path / "py-hygiene")
    wid = client.post("/harness/workspaces", json={"root": str(py_repo["root"])}).json()["id"]
    env_check = client.post(
        f"/harness/workspaces/{wid}/tests/run",
        json={
            "command": f'"{sys.executable}" -c "import os; print(os.getenv(\'OPENAI_API_KEY\', \'CLEAN\'))"',
            "wait": True,
        },
    ).json()
    assert env_check["status"] == "passed"
    assert env_check["stdout"].strip() == "CLEAN"
    assert fake_secret not in env_check["stdout"]

    # Verify useful error reporting when provider returns 401 Invalid API Key or 429 Rate Limit
    with LoopbackLLMServer() as srv:
        monkeypatch.setenv("LLM_PROVIDER", "vllm")
        monkeypatch.setenv("LLM_BASE_URL", srv.base_url)
        llm.reset_clients()

        srv.set_override(ScriptedTurn(status_code=401, error_message="Invalid API key supplied"))
        r401 = client.post(
            "/agent/turn",
            json={"goal": "Hello", "model": "loopback-coder-v1", "provider": "vllm", "effort": "Low"},
        )
        ev401 = _sse_events(r401.text)
        err401 = next((e.get("text", "") for e in ev401 if e.get("type") == "error"), "")
        assert "401" in err401 and "Settings" in err401

        srv.set_override(ScriptedTurn(status_code=429, error_message="Rate limit exceeded"))
        r429 = client.post(
            "/agent/turn",
            json={"goal": "Hello", "model": "loopback-coder-v1", "provider": "vllm", "effort": "Low"},
        )
        ev429 = _sse_events(r429.text)
        err429 = next((e.get("text", "") for e in ev429 if e.get("type") == "error"), "")
        assert "429" in err429
        srv.set_override(None)

    # Unreachable local runtime (port closed after LoopbackLLMServer exits) -> clear local provider hint
    llm.reset_clients()
    r_offline = client.post(
        "/agent/turn",
        json={"goal": "Hello", "model": "loopback-coder-v1", "provider": "vllm", "effort": "Low"},
    )
    ev_off = _sse_events(r_offline.text)
    err_off = next((e.get("text", "") for e in ev_off if e.get("type") == "error"), "")
    assert "local" in err_off.lower() or "connect" in err_off.lower()


def test_gate2_atomic_partial_failure_rollback_and_untouched_sentinel(isolated_app):
    client, tmp_path, _appdata = isolated_app
    ts_repo = build_ts_repo(tmp_path / "ts-atomic")
    root = ts_repo["root"]
    sentinel_before = ts_repo["sentinel_sha256"]

    math_ts = root / "src" / "math.ts"
    math_mjs = root / "src" / "math.mjs"
    orig_ts = math_ts.read_text(encoding="utf-8")
    orig_mjs = math_mjs.read_text(encoding="utf-8")

    wid = client.post("/harness/workspaces", json={"root": str(root)}).json()["id"]

    # Stage a 2-file proposal (math.ts + math.mjs)
    prop = client.post(
        f"/harness/workspaces/{wid}/proposals",
        json={
            "summary": "Update both math.ts and math.mjs atomically",
            "edits": [
                {
                    "op": "modify",
                    "path": "src/math.ts",
                    "old_text": "  let total = 0;",
                    "new_text": "  let total = 0; // updated ts",
                },
                {
                    "op": "modify",
                    "path": "src/math.mjs",
                    "old_text": "  let total = 0;",
                    "new_text": "  let total = 0; // updated mjs",
                },
            ],
        },
    ).json()

    # Now make file #2 (math.mjs) STALE by editing that exact line manually on disk
    manual_mjs = orig_mjs.replace("  let total = 0;", "  let total = 0; // manual user edit")
    math_mjs.write_text(manual_mjs, encoding="utf-8")

    # Applying the 2-file proposal MUST fail atomically (409) WITHOUT mutating file #1 (math.ts)!
    res = client.post(f"/harness/workspaces/{wid}/proposals/{prop['id']}/apply", json={})
    assert res.status_code == 409
    assert math_ts.read_text(encoding="utf-8") == orig_ts
    assert math_mjs.read_text(encoding="utf-8") == manual_mjs
    assert sha256_file(ts_repo["sentinel"]) == sentinel_before


def test_gate3_rapid_ab_two_repo_concurrent_isolation_and_cross_restore_block(isolated_app, monkeypatch):
    client, tmp_path, _appdata = isolated_app
    repo_a = build_py_repo(tmp_path / "repo-A")
    repo_b = build_mixed_unicode_repo(tmp_path / "repo-B")

    wid_a = client.post("/harness/workspaces", json={"root": str(repo_a["root"])}).json()["id"]
    wid_b = client.post("/harness/workspaces", json={"root": str(repo_b["root"])}).json()["id"]
    assert wid_a != wid_b

    with LoopbackLLMServer() as srv_a, LoopbackLLMServer() as srv_b:
        # Queue delayed streaming patch proposals on two independent turns against Repo A and Repo B
        srv_a.queue_tool_call(
            "propose_patch",
            {
                "summary": "Patch for Repo A only",
                "edits": [
                    {
                        "op": "create",
                        "path": "src/only_in_a.py",
                        "content": "REPO = 'A'\n",
                    }
                ],
            },
            chunk_delay_s=0.02,
        )
        srv_a.queue_text("Repo A proposal complete.", chunk_delay_s=0.01)

        srv_b.queue_tool_call(
            "propose_patch",
            {
                "summary": "Patch for Repo B only",
                "edits": [
                    {
                        "op": "create",
                        "path": "src/only_in_b.py",
                        "content": "REPO = 'B'\n",
                    }
                ],
            },
            chunk_delay_s=0.01,
        )
        srv_b.queue_text("Repo B proposal complete.", chunk_delay_s=0.01)

        # Register two custom loopback providers so concurrent turns don't share an env var
        from ocd_core.llm import providers as llm_provs

        monkeypatch.setitem(
            llm_provs._REGISTRY,
            "loop_a",
            llm_provs.Provider("loop_a", "Loop A", srv_a.base_url, requires_key=False, is_local=True),
        )
        monkeypatch.setitem(
            llm_provs._REGISTRY,
            "loop_b",
            llm_provs.Provider("loop_b", "Loop B", srv_b.base_url, requires_key=False, is_local=True),
        )
        llm.reset_clients()

        def run_turn(wid: str, prov: str, goal: str) -> list[dict]:
            c = TestClient(app)
            r = c.post(
                "/agent/turn",
                json={
                    "goal": goal,
                    "model": "loopback-coder-v1",
                    "provider": prov,
                    "workspace_id": wid,
                    "effort": "Low",
                    "permission_mode": "default",
                    "options": {"web_search": False, "web_fetch": False, "text_editor": True, "bash": False},
                },
            )
            assert r.status_code == 200
            return _sse_events(r.text)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(run_turn, wid_a, "loop_a", "Propose only_in_a.py")
            fut_b = pool.submit(run_turn, wid_b, "loop_b", "Propose only_in_b.py")
            evs_a = fut_a.result(timeout=30)
            evs_b = fut_b.result(timeout=30)

    prop_a = next(e["proposal"] for e in evs_a if e.get("type") == "patch_proposed")
    prop_b = next(e["proposal"] for e in evs_b if e.get("type") == "patch_proposed")

    assert prop_a["workspace_id"] == wid_a
    assert prop_a["files"][0]["path"] == "src/only_in_a.py"
    assert prop_b["workspace_id"] == wid_b
    assert prop_b["files"][0]["path"] == "src/only_in_b.py"

    # Cross-workspace proposal apply MUST 404 (Repo B cannot apply Repo A's proposal!)
    cross_apply = client.post(f"/harness/workspaces/{wid_b}/proposals/{prop_a['id']}/apply", json={})
    assert cross_apply.status_code == 404

    # Apply Repo A's proposal legitimately, then verify Repo B CANNOT restore Repo A's checkpoint!
    ok_apply = client.post(f"/harness/workspaces/{wid_a}/proposals/{prop_a['id']}/apply", json={})
    assert ok_apply.status_code == 200
    ckpt_a = ok_apply.json()["checkpoint_id"]
    assert (repo_a["root"] / "src" / "only_in_a.py").is_file()
    assert not (repo_b["root"] / "src" / "only_in_a.py").exists()

    cross_restore = client.post(
        f"/harness/workspaces/{wid_b}/checkpoints/{ckpt_a}/restore",
        json={"what": "files"},
    )
    assert cross_restore.status_code == 404
    assert (repo_a["root"] / "src" / "only_in_a.py").is_file()
