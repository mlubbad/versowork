"""Slice 2 tests: unified workspace authority, optimistic-concurrency editor writes,
policy-gated context extraction, multi-file & per-hunk staged patch review, stale-buffer
protection, disposable worktree test runner with process-group Cancel, and non-destructive
reverse-hunk checkpoint rewind."""
from __future__ import annotations

import json
import sys
import time

import pytest
from app.main import app
from fastapi.testclient import TestClient
from ocd_core import config, llm
from ocd_core import workspace_registry as wr
from ocd_core.testing import (
    LoopbackLLMServer,
    build_mixed_unicode_repo,
    build_py_repo,
    sha256_file,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "REPO_ROOT", appdata)
    monkeypatch.setattr(wr, "_STORE", appdata / "workspaces.json")
    return TestClient(app), tmp_path


def test_unified_workspace_authority_jail_and_protected_hygiene(env):
    client, tmp_path = env
    mix = build_mixed_unicode_repo(tmp_path / "mix")
    wid = client.post("/harness/workspaces", json={"root": str(mix["root"])}).json()["id"]

    # Both /harness/workspaces/{wid}/tree and /code/tree?workspace_id={wid} resolve the real repo
    t1 = client.get(f"/harness/workspaces/{wid}/tree")
    t2 = client.get("/code/tree", params={"workspace_id": wid})
    assert t1.status_code == 200 and t2.status_code == 200
    paths1 = {e["path"] for e in t1.json()["entries"]}
    paths2 = {e["path"] for e in t2.json()["entries"]}
    assert paths1 == paths2
    assert "src/محلل_النصوص.py" in paths1
    assert ".env" in paths1

    # Traversal outside workspace root is rejected with 403
    trav = client.get(f"/harness/workspaces/{wid}/file", params={"path": "../../etc/passwd"})
    assert trav.status_code == 403

    # Search finds Arabic source content but NEVER leaks protected .env secret values
    s_ar = client.get(f"/harness/workspaces/{wid}/search", params={"q": "count_tokens"})
    assert s_ar.status_code == 200
    assert any(m["path"] == "src/محلل_النصوص.py" for m in s_ar.json()["matches"])

    s_secret = client.get(f"/harness/workspaces/{wid}/search", params={"q": "PRIVATE_FIXTURE_TOKEN"})
    assert s_secret.status_code == 200
    assert s_secret.json()["matches"] == []

    # Context extraction extracts exact line range + sha256, and refuses protected .env and denied rules
    ctx = client.post(
        f"/harness/workspaces/{wid}/context",
        json={"path": "src/محلل_النصوص.py", "start_line": 4, "end_line": 5},
    )
    assert ctx.status_code == 200
    assert "def normalize_whitespace" in ctx.json()["snippet"]
    assert ctx.json()["start_line"] == 4 and ctx.json()["end_line"] == 5

    ctx_env = client.post(
        f"/harness/workspaces/{wid}/context",
        json={"path": ".env", "start_line": 1, "end_line": 1},
    )
    assert ctx_env.status_code == 403

    client.put(
        f"/harness/workspaces/{wid}/rules",
        json={"allow": [], "deny": ["read_file(docs/*)"], "ask": []},
    )
    ctx_denied = client.post(
        f"/harness/workspaces/{wid}/context",
        json={"path": "docs/ملاحظات_التصميم.md", "start_line": 1, "end_line": 2},
    )
    assert ctx_denied.status_code == 403


def test_optimistic_concurrency_editor_save_blocks_stale_and_protected_writes(env):
    client, tmp_path = env
    mix = build_mixed_unicode_repo(tmp_path / "mix")
    wid = client.post("/harness/workspaces", json={"root": str(mix["root"])}).json()["id"]

    f_read = client.get(f"/harness/workspaces/{wid}/file", params={"path": "src/dirty_notes.txt"}).json()
    orig_sha = f_read["sha256"]

    # Clean save succeeds and returns updated sha256
    w1 = client.put(
        f"/harness/workspaces/{wid}/file",
        json={
            "path": "src/dirty_notes.txt",
            "content": f_read["content"] + "saved from monaco\n",
            "expected_sha256": orig_sha,
        },
    )
    assert w1.status_code == 200
    new_sha = w1.json()["sha256"]
    assert new_sha != orig_sha

    # Stale save using the old sha256 is rejected with 409 without overwriting disk
    w_stale = client.put(
        f"/harness/workspaces/{wid}/file",
        json={
            "path": "src/dirty_notes.txt",
            "content": "clobber attempt\n",
            "expected_sha256": orig_sha,
        },
    )
    assert w_stale.status_code == 409
    assert "saved from monaco" in (mix["root"] / "src" / "dirty_notes.txt").read_text(encoding="utf-8")

    # Protected .env write is blocked unless allow_protected=True
    w_env = client.put(
        f"/harness/workspaces/{wid}/file",
        json={"path": ".env", "content": "OVERWRITTEN=1\n"},
    )
    assert w_env.status_code == 403


def test_per_hunk_selection_stale_detection_and_non_destructive_rewind(env):
    client, tmp_path = env
    py_repo = build_py_repo(tmp_path / "py")
    root = py_repo["root"]
    sentinel_sha = py_repo["sentinel_sha256"]

    # Add a file to test rename and a file to test delete alongside a 2-hunk modify and a create
    (root / "src" / "legacy.py").write_text("OLD_FLAG = True\n", encoding="utf-8")
    (root / "src" / "obsolete.py").write_text("REMOVE_ME = 1\n", encoding="utf-8")
    # Build a spacious 25-line file so hunk 1 (top) and hunk 2 (bottom) are two distinct hunks
    spacious_lines = [f"LINE_{i:02d} = {i}\n" for i in range(1, 26)]
    (root / "src" / "two_hunks.py").write_text("".join(spacious_lines), encoding="utf-8")

    wid = client.post("/harness/workspaces", json={"root": str(root)}).json()["id"]

    modified_lines = list(spacious_lines)
    modified_lines[1] = "LINE_02 = 200  # hunk 1 change\n"
    modified_lines[23] = "LINE_24 = 2400  # hunk 2 change\n"

    prop_res = client.post(
        f"/harness/workspaces/{wid}/proposals",
        json={
            "summary": "Multi-file patch with two hunks, create, delete, and rename",
            "turn_id": "turn_multifile_1",
            "edits": [
                {"op": "modify", "path": "src/two_hunks.py", "content": "".join(modified_lines)},
                {"op": "create", "path": "src/added.py", "content": "ADDED_CONST = 42\n"},
                {"op": "delete", "path": "src/obsolete.py"},
                {"op": "rename", "path": "src/legacy.py", "new_path": "src/modern.py", "content": "OLD_FLAG = False\n"},
            ],
        },
    )
    assert prop_res.status_code == 200
    prop = prop_res.json()
    pid = prop["id"]

    # Nothing on disk was touched by staging the proposal!
    assert not (root / "src" / "added.py").exists()
    assert (root / "src" / "obsolete.py").exists()
    assert (root / "src" / "legacy.py").exists()

    two_hunks_file = next(f for f in prop["files"] if f["path"] == "src/two_hunks.py")
    assert len(two_hunks_file["hunks"]) == 2
    assert two_hunks_file["hunks"][0]["id"] != two_hunks_file["hunks"][1]["id"]
    hunk2_id = two_hunks_file["hunks"][1]["id"]

    # Accept ONLY hunk 2 on two_hunks.py (rejecting hunk 1!), plus create, delete, and rename
    other_hunks = [
        h["id"]
        for f in prop["files"]
        if f["path"] != "src/two_hunks.py"
        for h in f["hunks"]
    ]
    apply_res = client.post(
        f"/harness/workspaces/{wid}/proposals/{pid}/apply",
        json={"accepted_hunk_ids": [hunk2_id, *other_hunks]},
    )
    assert apply_res.status_code == 200
    ckpt_id = apply_res.json()["checkpoint_id"]
    assert ckpt_id == "turn_multifile_1"

    # Verify hunk 1 was NOT applied while hunk 2, create, delete, and rename WERE applied
    disk_two = (root / "src" / "two_hunks.py").read_text(encoding="utf-8")
    assert "LINE_02 = 2\n" in disk_two
    assert "LINE_24 = 2400  # hunk 2 change\n" in disk_two
    assert (root / "src" / "added.py").read_text(encoding="utf-8") == "ADDED_CONST = 42\n"
    assert not (root / "src" / "obsolete.py").exists()
    assert not (root / "src" / "legacy.py").exists()
    assert (root / "src" / "modern.py").read_text(encoding="utf-8") == "OLD_FLAG = False\n"

    # NOW simulate manual user work at the TOP of src/two_hunks.py AFTER the agent patch!
    manual_top = "# Developer manual header added after agent turn\n" + disk_two
    (root / "src" / "two_hunks.py").write_text(manual_top, encoding="utf-8")

    # Rewind checkpoint: must reverse hunk 2 + create + delete + rename WHILE PRESERVING manual_top!
    rew = client.post(
        f"/harness/workspaces/{wid}/checkpoints/{ckpt_id}/restore",
        json={"what": "files"},
    )
    assert rew.status_code == 200
    rjson = rew.json()
    assert rjson["conflicts"] == []
    assert "src/two_hunks.py" in rjson["preserved_manual_edits"]

    after_rewind_two = (root / "src" / "two_hunks.py").read_text(encoding="utf-8")
    assert after_rewind_two.startswith("# Developer manual header added after agent turn\n")
    assert "LINE_24 = 24\n" in after_rewind_two
    assert "hunk 2 change" not in after_rewind_two
    assert not (root / "src" / "added.py").exists()
    assert (root / "src" / "obsolete.py").read_text(encoding="utf-8") == "REMOVE_ME = 1\n"
    assert (root / "src" / "legacy.py").read_text(encoding="utf-8") == "OLD_FLAG = True\n"
    assert not (root / "src" / "modern.py").exists()
    assert sha256_file(py_repo["sentinel"]) == sentinel_sha


def test_stale_proposal_keeps_overlapping_manual_edit_untouched(env):
    client, tmp_path = env
    py_repo = build_py_repo(tmp_path / "py-stale")
    root = py_repo["root"]
    wid = client.post("/harness/workspaces", json={"root": str(root)}).json()["id"]

    prop = client.post(
        f"/harness/workspaces/{wid}/proposals",
        json={
            "summary": "Change discount rounding",
            "edits": [
                {
                    "op": "modify",
                    "path": "src/calc.py",
                    "old_text": "    return round(amount * (1.0 - rate), 2)",
                    "new_text": "    return round(amount * (1.0 - rate), 4)",
                }
            ],
        },
    ).json()

    # User manually edits the exact same line before approving the proposal!
    calc_path = root / "src" / "calc.py"
    manual_text = calc_path.read_text(encoding="utf-8").replace(
        "return round(amount * (1.0 - rate), 2)",
        "return round(amount * (1.0 - rate), 3)  # manual user precision",
    )
    calc_path.write_text(manual_text, encoding="utf-8")

    inspected = client.get(f"/harness/workspaces/{wid}/proposals/{prop['id']}").json()
    assert inspected["has_stale"] is True
    assert inspected["files"][0]["stale"] is True

    apply_stale = client.post(f"/harness/workspaces/{wid}/proposals/{prop['id']}/apply", json={})
    assert apply_stale.status_code == 409
    assert calc_path.read_text(encoding="utf-8") == manual_text


def test_disposable_worktree_test_before_apply_and_process_cancel(env):
    client, tmp_path = env
    py_repo = build_py_repo(tmp_path / "py-wt")
    root = py_repo["root"]
    wid = client.post("/harness/workspaces", json={"root": str(root)}).json()["id"]

    # Stage a proposal that breaks a test — verify running tests in disposable worktree catches failure
    # WITHOUT modifying src/calc.py in the user's real checkout!
    orig_calc = (root / "src" / "calc.py").read_text(encoding="utf-8")
    bad_prop = client.post(
        f"/harness/workspaces/{wid}/proposals",
        json={
            "summary": "Introduce deliberate bug to verify worktree pre-apply test gate",
            "edits": [
                {
                    "op": "modify",
                    "path": "src/calc.py",
                    "old_text": "    return round(amount * (1.0 - rate), 2)",
                    "new_text": "    return -999.0",
                }
            ],
        },
    ).json()

    trun = client.post(
        f"/harness/workspaces/{wid}/tests/run",
        json={"proposal_id": bad_prop["id"], "use_worktree": True, "wait": True},
    )
    assert trun.status_code == 200
    tdata = trun.json()
    assert tdata["mode"] == "worktree"
    assert tdata["status"] == "failed"
    assert tdata["exit_code"] != 0
    # Main checkout was NEVER modified, and disposable worktree directory was cleaned up!
    assert (root / "src" / "calc.py").read_text(encoding="utf-8") == orig_calc
    assert list((config.REPO_ROOT / "worktrees").glob("wt_*")) == []

    # Start a slow test run and explicitly Cancel it mid-flight
    slow = client.post(
        f"/harness/workspaces/{wid}/tests/run",
        json={"command": f'"{sys.executable}" -c "import time; time.sleep(30)"', "wait": False},
    ).json()
    assert slow["status"] == "running"
    time.sleep(0.15)
    cancelled = client.post(f"/harness/workspaces/{wid}/tests/{slow['run_id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


def test_agent_propose_patch_tool_emits_sse_without_mutating_disk(env, monkeypatch):
    client, tmp_path = env
    py_repo = build_py_repo(tmp_path / "py-agent-prop")
    root = py_repo["root"]
    orig_calc = (root / "src" / "calc.py").read_text(encoding="utf-8")
    wid = client.post("/harness/workspaces", json={"root": str(root)}).json()["id"]

    with LoopbackLLMServer() as srv:
        monkeypatch.setenv("LLM_PROVIDER", "vllm")
        monkeypatch.setenv("LLM_BASE_URL", srv.base_url)
        llm.reset_clients()

        srv.queue_tool_call(
            "propose_patch",
            {
                "summary": "Add zero-amount fast path in discount_price",
                "edits": [
                    {
                        "op": "modify",
                        "path": "src/calc.py",
                        "old_text": "def discount_price(amount: float, rate: float) -> float:\n",
                        "new_text": "def discount_price(amount: float, rate: float) -> float:\n    if amount == 0:\n        return 0.0\n",
                    }
                ],
            },
        )
        srv.queue_text("I staged the patch proposal for your review.")

        resp = client.post(
            "/agent/turn",
            json={
                "goal": "Optimize zero amount in discount_price",
                "model": "loopback-coder-v1",
                "provider": "vllm",
                "workspace_id": wid,
                "permission_mode": "default",
                "options": {"web_search": False, "web_fetch": False, "text_editor": True, "bash": False},
            },
        )
        assert resp.status_code == 200

    llm.reset_clients()
    events = [
        json.loads(line[6:])
        for line in resp.text.splitlines()
        if line.startswith("data: ") and line[6:].strip() != "[DONE]"
    ]
    proposed_events = [e for e in events if e.get("type") == "patch_proposed"]
    assert len(proposed_events) == 1
    assert proposed_events[0]["proposal"]["files"][0]["path"] == "src/calc.py"
    # Disk is STILL untouched until user approves!
    assert (root / "src" / "calc.py").read_text(encoding="utf-8") == orig_calc
