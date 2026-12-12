"""Comprehensive cross-platform (macOS + Windows) tests for SKY-1152 Computer Use."""
from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
import zipfile
from pathlib import Path

import pytest
from app.main import app
from fastapi.testclient import TestClient
from ocd_core import agent, computer_use, permissions, settings


@pytest.fixture(autouse=True)
def _isolated_cu(tmp_path, monkeypatch):
    monkeypatch.setattr(computer_use.config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(settings.config, "SETTINGS_FILE", tmp_path / "settings.json")
    eng = computer_use.ComputerUseEngine()
    monkeypatch.setattr(computer_use, "engine", eng)
    settings.save_settings({
        "computer_use_enabled": True,
        "computer_use_require_approval": True,
        "computer_use_denied_apps": ["1Password", "Bitwarden", "Keychain Access", "Credential Manager"],
    })
    yield eng
    eng.emergency_stop()


def test_platform_matrix_and_pinned_sha256_digests():
    assert computer_use.current_platform_key("darwin", "arm64") == "darwin-arm64"
    assert computer_use.current_platform_key("darwin", "x86_64") == "darwin-x86_64"
    assert computer_use.current_platform_key("win32", "AMD64") == "windows-x86_64"
    assert computer_use.current_platform_key("win32", "ARM64") == "windows-arm64"
    assert computer_use.current_platform_key("linux", "x86_64") == "linux-x86_64"
    assert computer_use.current_platform_key("linux", "aarch64") == "linux-arm64"

    for pk, spec in computer_use.PINNED_DRIVER_ASSETS.items():
        assert len(spec["sha256"]) == 64
        if pk.startswith("windows"):
            assert spec["binary_name"] == "cua-driver.exe"
            assert spec["archive_kind"] == "zip"
        else:
            assert spec["binary_name"] == "cua-driver"
            assert spec["archive_kind"] == "tar.gz"


def test_windows_zip_and_macos_targz_sha256_installer_and_tamper_rejection(tmp_path, monkeypatch):
    # 1. Build a synthetic Windows zip archive and pin its exact SHA-256
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("nested/bin/cua-driver.exe", b"MZ-FAKE-WIN32-DRIVER")
    win_bytes = buf.getvalue()
    win_sha = hashlib.sha256(win_bytes).hexdigest()

    monkeypatch.setitem(
        computer_use.PINNED_DRIVER_ASSETS,
        "windows-x86_64",
        {
            "asset": "cua-driver-win.zip",
            "sha256": win_sha,
            "archive_kind": "zip",
            "binary_name": "cua-driver.exe",
        },
    )

    meta = computer_use.install_driver(
        plat_key="windows-x86_64",
        downloader=lambda _url, dest: dest.write_bytes(win_bytes),
    )
    installed_exe = Path(meta["binary_path"])
    assert installed_exe.name == "cua-driver.exe"
    assert installed_exe.read_bytes() == b"MZ-FAKE-WIN32-DRIVER"

    # 2. Tampered byte in archive MUST raise SecurityError before extraction!
    tampered = win_bytes[:-1] + (b"X" if win_bytes[-1:] != b"X" else b"Y")
    with pytest.raises(computer_use.SecurityError, match="SHA-256 verification failed"):
        computer_use.install_driver(
            plat_key="windows-x86_64",
            downloader=lambda _url, dest: dest.write_bytes(tampered),
        )

    # 3. macOS tar.gz verified extraction
    tbuf = io.BytesIO()
    with tarfile.open(fileobj=tbuf, mode="w:gz") as tf:
        payload = b"#!/bin/sh\necho 'cua-driver 0.73.7'\n"
        ti = tarfile.TarInfo("CuaDriver/cua-driver")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    mac_bytes = tbuf.getvalue()
    mac_sha = hashlib.sha256(mac_bytes).hexdigest()

    monkeypatch.setitem(
        computer_use.PINNED_DRIVER_ASSETS,
        "darwin-arm64",
        {
            "asset": "cua-driver-mac.tar.gz",
            "sha256": mac_sha,
            "archive_kind": "tar.gz",
            "binary_name": "cua-driver",
        },
    )
    mac_meta = computer_use.install_driver(
        plat_key="darwin-arm64",
        downloader=lambda _url, dest: dest.write_bytes(mac_bytes),
    )
    assert Path(mac_meta["binary_path"]).is_file()


def test_denied_apps_firewall_blocks_by_name_pid_and_element_token(_isolated_cu, monkeypatch):
    eng = _isolated_cu

    def _fake_driver_call(tool_name, arguments, timeout=25.0):
        if tool_name == "list_windows":
            return {
                "ok": True,
                "text": (
                    "Found 3 window(s).\n"
                    '- 1Password (pid 901) "Vault" [window_id: 10]\n'
                    '- Credential Manager (pid 902) "Windows Credentials" [window_id: 11]\n'
                    '- Notes (pid 404) "Meeting Notes" [window_id: 22]\n'
                ),
                "structured": {},
                "error": None,
            }
        if tool_name == "get_window_state":
            return {
                "ok": True,
                "text": "snapshot_id: s0000002a\n[1] AXButton 'New Note'",
                "structured": {},
                "error": None,
            }
        return {"ok": True, "text": f"Executed {tool_name}", "structured": {}, "error": None}

    monkeypatch.setattr(eng, "call_driver_tool", _fake_driver_call)

    # list_windows hides 1Password and Credential Manager
    lw = computer_use.execute_computer_use_sync({"action": "list_windows"})
    assert lw["ok"] is True
    assert "1Password" not in lw["result"]
    assert "Credential Manager" not in lw["result"]
    assert "Notes (pid 404)" in lw["result"]
    assert "2 window(s) hidden by Denied Apps policy" in lw["result"]

    # Direct launch_app of Bitwarden -> BLOCKED
    la = computer_use.execute_computer_use_sync({"action": "launch_app", "app": "Bitwarden"})
    assert la["ok"] is False and "BLOCKED" in la["result"]

    # Attempting to inspect 1Password by raw pid=901 (without passing app name!) -> BLOCKED
    ax_denied = computer_use.execute_computer_use_sync(
        {"action": "accessibility_tree", "pid": 901, "window_id": 10}
    )
    assert ax_denied["ok"] is False and "1Password" in ax_denied["result"]

    # Allowed app (Notes pid=404) succeeds and binds snapshot s0000002a -> pid 404
    ax_ok = computer_use.execute_computer_use_sync(
        {"action": "accessibility_tree", "pid": 404, "window_id": 22}
    )
    assert ax_ok["ok"] is True
    assert "<untrusted_desktop_content" in ax_ok["result"]

    # If user then adds Notes to denied_apps, even clicking via element_token s0000002a:1 is BLOCKED!
    settings.save_settings({"computer_use_denied_apps": ["1Password", "Notes"]})
    clk_denied = computer_use.execute_computer_use_sync(
        {"action": "click", "element_token": "s0000002a:1"}
    )
    assert clk_denied["ok"] is False and "Notes" in clk_denied["result"]


def test_http_routes_and_agent_hitl_gate(_isolated_cu, monkeypatch):
    client = TestClient(app)
    st = client.get("/computer-use/status")
    assert st.status_code == 200
    assert st.json()["enabled"] is True

    pol = client.put(
        "/computer-use/policy",
        json={"require_approval": True, "denied_apps": ["1Password", "Keychain Access"]},
    )
    assert pol.status_code == 200
    assert pol.json()["denied_apps"] == ["1Password", "Keychain Access"]

    # Agent HITL gate: even when general permission_mode='auto', mutating computer_use
    # actions MUST prompt approval_required when computer_use_require_approval=True!
    monkeypatch.setattr(agent, "resolve_turn_client", lambda m, p=None: (object(), m, None))
    monkeypatch.setattr(agent.schema_catalog, "ensure_catalog", lambda: None)

    ran = []

    async def _fake_cu_exec(args, **_kw):
        ran.append(args)
        return {"ok": True, "summary": "Clicked button", "result": "Clicked"}

    monkeypatch.setattr(computer_use, "execute_computer_use", _fake_cu_exec)

    class _TC:
        def __init__(self):
            self.id = "tc_cu1"
            self.function = type(
                "F", (), {"name": "computer_use", "arguments": '{"action":"click","element_token":"s00000001:3"}'}
            )()

        def model_dump(self):
            return {
                "id": self.id,
                "type": "function",
                "function": {"name": self.function.name, "arguments": self.function.arguments},
            }

    step = {"n": 0}

    async def _fake_stream(llm, model, messages, tools, *_a, **_kw):
        step["n"] += 1
        if step["n"] == 1:
            assert any(t["function"]["name"] == "computer_use" for t in (tools or []))
            yield {"__done__": {"content": "", "tool_calls": [_TC()], "note": None}}
        else:
            yield {"type": "delta", "scope": "answer", "text": "Clicked"}
            yield {"__done__": {"content": "Clicked", "tool_calls": [], "note": None}}

    monkeypatch.setattr(agent, "_stream_llm", _fake_stream)

    async def _run():
        evs = []

        async def _approve():
            for _ in range(400):
                if permissions.registry.pending("turn_cu_hitl"):
                    permissions.registry.resolve("turn_cu_hitl", "tc_cu1", True)
                    return
                await asyncio.sleep(0.005)

        t = asyncio.create_task(_approve())
        async for ev in agent.run_turn(
            "Click button",
            [],
            None,
            "m",
            effort="Low",
            turn_id="turn_cu_hitl",
            permission_mode="auto",
        ):
            evs.append(ev)
        await t
        return evs

    events = asyncio.run(_run())
    assert any(e.get("type") == "approval_required" and e.get("name") == "computer_use" for e in events)
    assert len(ran) == 1
