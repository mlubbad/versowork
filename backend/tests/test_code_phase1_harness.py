"""Slice 1 tests: deterministic repository fixtures, loopback streaming provider,
and explicit 5-dimension per-model capability matrix."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest
from app.main import app
from fastapi.testclient import TestClient
from ocd_core import config, llm
from ocd_core import workspace_registry as wr
from ocd_core.testing import (
    FIXTURE_VERSION,
    LoopbackLLMServer,
    build_mixed_unicode_repo,
    build_py_repo,
    build_ts_repo,
    sha256_file,
)


def _parse_sse(raw_text: str) -> list[dict]:
    events: list[dict] = []
    for line in raw_text.splitlines():
        if line.startswith("data: "):
            data = line[6:].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def test_three_versioned_repo_fixtures_self_verify(tmp_path):
    ts_info = build_ts_repo(tmp_path / "ts-repo")
    py_info = build_py_repo(tmp_path / "py-repo")
    mix_info = build_mixed_unicode_repo(tmp_path / "mix-repo")

    assert ts_info["version"] == FIXTURE_VERSION
    assert py_info["version"] == FIXTURE_VERSION
    assert mix_info["version"] == FIXTURE_VERSION

    # Python and Mixed/Unicode fixture test suites pass out of the box offline
    py_run = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=py_info["root"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert py_run.returncode == 0, py_run.stderr

    mix_run = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=mix_info["root"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert mix_run.returncode == 0, mix_run.stderr

    # Deliberately dirty file has uncommitted modifications while sentinel digest matches
    assert "uncommitted manual user note" in mix_info["dirty_file"].read_text(encoding="utf-8")
    assert sha256_file(mix_info["sentinel"]) == mix_info["sentinel_sha256"]
    assert mix_info["unicode_file"].name == "محلل_النصوص.py"


def test_five_dimension_capability_matrix_never_overpromises(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "_STORE", tmp_path / "workspaces.json")
    client = TestClient(app)

    # Standard reasoning chat model: chat + tool_calls + edit_review, NOT inline_completion or embeddings
    r1 = client.get("/providers/capabilities", params={"model": "claude-sonnet-5"})
    assert r1.status_code == 200
    c1 = r1.json()["capabilities"]
    assert c1["chat"] is True
    assert c1["tool_calls"] is True
    assert c1["edit_review"] is True
    assert c1["inline_completion"] is False
    assert c1["embeddings"] is False

    # Non-tool reasoning model (deepseek-reasoner): chat=True, tool_calls=False
    r2 = client.get("/providers/capabilities", params={"model": "deepseek-reasoner"})
    c2 = r2.json()["capabilities"]
    assert c2["chat"] is True
    assert c2["tool_calls"] is False
    assert c2["edit_review"] is False

    # Dedicated FIM/code model (codestral-latest): inline_completion=True, embeddings=False
    r3 = client.get("/providers/capabilities", params={"model": "codestral-latest"})
    c3 = r3.json()["capabilities"]
    assert c3["inline_completion"] is True
    assert c3["embeddings"] is False

    # Dedicated embedding model: embeddings=True, chat=False, tool_calls=False
    r4 = client.get("/providers/capabilities", params={"model": "text-embedding-3-small"})
    c4 = r4.json()["capabilities"]
    assert c4["embeddings"] is True
    assert c4["chat"] is False
    assert c4["tool_calls"] is False
    assert c4["edit_review"] is False


def test_loopback_provider_streams_end_to_end_without_leaking_protected_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "appdata")
    (tmp_path / "appdata").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wr, "_STORE", tmp_path / "appdata" / "workspaces.json")

    mix = build_mixed_unicode_repo(tmp_path / "mix-repo")
    sentinel_before = mix["sentinel_sha256"]

    with LoopbackLLMServer() as srv:
        monkeypatch.setenv("LLM_PROVIDER", "vllm")
        monkeypatch.setenv("LLM_BASE_URL", srv.base_url)
        llm.reset_clients()

        srv.queue_tool_call("read_file", {"path": "src/محلل_النصوص.py"})
        srv.queue_text("تم فحص ملف معالجة النصوص بنجاح دون لمس الملفات المحمية.")

        client = TestClient(app)
        reg = client.post("/harness/workspaces", json={"root": str(mix["root"])})
        assert reg.status_code == 200
        wid = reg.json()["id"]

        resp = client.post(
            "/agent/turn",
            json={
                "goal": "Read src/محلل_النصوص.py and summarize what count_tokens does.",
                "model": "loopback-coder-v1",
                "provider": "vllm",
                "workspace_id": wid,
                "permission_mode": "acceptEdits",
                "options": {
                    "web_search": False,
                    "web_fetch": False,
                    "text_editor": True,
                    "bash": False,
                },
            },
        )
        assert resp.status_code == 200
        events = _parse_sse(resp.text)

    llm.reset_clients()
    types = [e.get("type") for e in events]
    assert "turn_start" in types
    assert "done" in types
    answer_out = "".join(
        e.get("text", "")
        for e in events
        if e.get("type") == "delta" and e.get("scope") == "answer"
    )
    assert "تم فحص ملف معالجة النصوص بنجاح" in answer_out
    assert any(e.get("type") == "tool_call" and e.get("name") == "read_file" and e.get("ok") is True for e in events)
    serialized_reqs = json.dumps(srv.recorded_requests, ensure_ascii=False)
    assert "PRIVATE_FIXTURE_TOKEN" not in serialized_reqs
    assert sha256_file(mix["sentinel"]) == sentinel_before
