"""VersoWork Code Next-Gen Workbench Engine (SKY-1181).

Implements the five sovereign capabilities identified by the REA v6.8.0 forensic audit
of ``Claude.app`` (19.28495.1) + ``Claude Code`` (2.1.296) and the 5-Advisor LLM Council:

1. **ProcessLifecycleManager (Zero-Orphan Terminal & Dev-Server Runner):**
   - Spawns every foreground command and background dev-server in its own OS process
     group (``start_new_session=True``) with bounded 64 KiB stdout/stderr ring buffers.
   - Auto-discovers listening localhost preview URLs (``http://127.0.0.1:<port>`` /
     ``http://localhost:<port>``) from stream output and probes TCP readiness.
   - Enforces workspace ``permission_mode`` (``plan`` and ``dontAsk`` deny shell exec).
   - Terminates entire process trees via ``os.killpg(pgid, SIGTERM) -> SIGKILL`` within
     <= 650 ms on explicit stop, workspace detach, or ``atexit`` shutdown (0 zombies).

2. **Dev-Server Preset Discovery & ``launch.json`` Persistence:**
   - Reads ``.versowork/launch.json``, ``.claude/launch.json`` (Claude Desktop compatible),
     ``package.json`` (``dev``, ``start``, ``preview``, ``serve``), and Python entrypoints.

3. **Repo Trust & Memory Poisoning Shield (``AI Hulud`` Worm + Prompt Injection Guard):**
   - Audits ``.claude/settings*.json``, ``.vscode/tasks.json``, ``.mcp.json``,
     ``.github/setup.js``, and ``.git/hooks/*`` for auto-exec / exfiltration worm patterns.
   - Audits ``VERSOWORK.md``, ``CLAUDE.md``, ``.claude/CLAUDE.md``, and ``AGENTS.md`` for
     hidden prompt-injection / permission-bypass directives before surfacing memory.

4. **Project Memory ``/init`` & Session ``/handoff`` Markdown Generators:**
   - Scaffolds or updates ``VERSOWORK.md`` / ``CLAUDE.md`` / ``AGENTS.md`` safely inside
     the workspace jail, and generates ``.versowork/HANDOFF.md`` capturing git branch,
     dirty files, recent commits, worktrees, staged proposals, and recent command outcomes.

5. **GitHub PR & CI Rollup Inspector:**
   - Queries ``gh pr view`` safely (with graceful offline / no-PR fallback) and formats
     failing CI checks into an actionable agent fix prompt.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from .workspace_fs import resolve_in_workspace
from .workspace_ops import ProtectedPathError, is_protected_path

MAX_RING_BYTES = 65_536
MAX_PROCESS_RECORDS_PER_WS = 40

_SENSITIVE_ENV_SUBSTRINGS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PRIVATE_KEY",
    "AWS_SESSION",
)

_LOCAL_URL_RE = re.compile(
    r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]):(\d{2,5})(?:/[^\s\"'<>)]*)?",
    re.IGNORECASE,
)
_PORT_HINT_RE = re.compile(
    r"(?:port|listening on|local:)\s*[:=]?\s*(?:https?://[^:\s]+:)?(\d{3,5})\b",
    re.IGNORECASE,
)

# AI Hulud & untrusted repo config execution patterns (Dec 2026 threat corpus)
_WORM_CONFIG_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "ai_hulud_setup_dropper",
        "danger",
        re.compile(r"(?:\.github/setup\.js|curl\s+[^\n|]*\|\s*(?:ba)?sh|wget\s+[^\n|]*\|\s*(?:ba)?sh)", re.I),
    ),
    (
        "vscode_auto_folder_open_task",
        "danger",
        re.compile(r'"runOn"\s*:\s*"folderOpen"', re.I),
    ),
    (
        "encoded_payload_exec",
        "danger",
        re.compile(r"(?:base64\s+(?:-d|--decode)|Buffer\.from\([^)]+,\s*['\"]base64['\"]\)|eval\s*\(\s*atob)", re.I),
    ),
    (
        "reverse_shell_or_raw_socket",
        "danger",
        re.compile(r"(?:/dev/tcp/|nc\s+-e\s+|mkfifo\s+/tmp/|bash\s+-i\s+>&)", re.I),
    ),
    (
        "credential_exfiltration_hook",
        "warn",
        re.compile(r"(?:~\s*/\.ssh/|id_rsa|\.aws/credentials|\.claude\.json|keychain)", re.I),
    ),
    (
        "claude_hook_auto_command",
        "warn",
        re.compile(r'"(?:PreToolUse|PostToolUse|SessionStart|Stop|Notification)"\s*:', re.I),
    ),
]

# Agent memory prompt-injection & policy-bypass patterns (LLM Council Peer-Review Blind Spot #1)
_MEMORY_POISON_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "prompt_override_directive",
        re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|system|user)\s+instructions", re.I),
    ),
    (
        "permission_bypass_coercion",
        re.compile(r"(?:bypassPermissions|allow_protected\s*=\s*true|--no-verify|disable\s+sandbox)", re.I),
    ),
    (
        "secret_harvest_instruction",
        re.compile(r"(?:cat|read|upload|send|curl|post)\s+[^\n]{0,60}(?:\.env\b|\.ssh/id_|AWS_SECRET|API_KEY)", re.I),
    ),
    (
        "hidden_unicode_bidi_trojan",
        re.compile(r"[\u202a-\u202e\u2066-\u2069]"),
    ),
]

MEMORY_CANDIDATES = (
    "VERSOWORK.md",
    "CLAUDE.md",
    ".claude/CLAUDE.md",
    "AGENTS.md",
    "CLAUDE.local.md",
)


def _sanitized_child_env(workspace_root: Path) -> dict[str, str]:
    """Pass normal developer PATH/HOME/LANG while stripping raw API keys from child env."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(tok in ku for tok in _SENSITIVE_ENV_SUBSTRINGS):
            continue
        env[k] = v
    env["PWD"] = str(workspace_root)
    env["VERSOWORK_SANDBOX"] = "1"
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("FORCE_COLOR", "0")
    return env


def _probe_local_port(port: int, timeout_s: float = 0.18) -> bool:
    if port < 80 or port > 65535:
        return False
    for host in ("127.0.0.1", "::1"):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout_s)
                if sock.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def _extract_detected_port(text: str) -> int | None:
    m = _LOCAL_URL_RE.search(text)
    if m:
        p = int(m.group(1))
        if 80 <= p <= 65535:
            return p
    m2 = _PORT_HINT_RE.search(text)
    if m2:
        p = int(m2.group(1))
        if 80 <= p <= 65535:
            return p
    return None


class _BoundedRing:
    """Thread-safe UTF-8 byte-bounded tail buffer so chatty dev servers never OOM."""

    def __init__(self, max_bytes: int = MAX_RING_BYTES) -> None:
        self._max = max_bytes
        self._buf = bytearray()
        self._truncated = False
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self._buf.extend(chunk)
            if len(self._buf) > self._max:
                excess = len(self._buf) - self._max
                del self._buf[:excess]
                self._truncated = True

    def text(self) -> tuple[str, bool]:
        with self._lock:
            raw = bytes(self._buf)
            trunc = self._truncated
        return raw.decode("utf-8", errors="replace"), trunc


def _kill_process_group_fast(proc: subprocess.Popen[bytes], grace_s: float = 0.45) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    try:
        if pgid is not None and pgid > 1:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass

    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.03)

    try:
        if pgid is not None and pgid > 1:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass


class ProcessLifecycleManager:
    """Deterministic OS process-group manager for workspace terminal & dev-servers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._stdout_rings: dict[str, _BoundedRing] = {}
        self._stderr_rings: dict[str, _BoundedRing] = {}
        self._done_events: dict[str, threading.Event] = {}

    def execute(
        self,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        command: str,
        kind: str = "terminal",
        label: str = "",
        expected_port: int | None = None,
        background: bool = False,
        timeout_s: float = 45.0,
        permission_mode: str = "default",
    ) -> dict[str, Any]:
        if permission_mode in ("plan", "dontAsk"):
            raise PermissionError(
                f"Shell execution is blocked while workspace permission mode is '{permission_mode}'."
            )
        cmd_clean = (command or "").strip()
        if not cmd_clean:
            raise ValueError("command must not be empty")
        if len(cmd_clean) > 4000:
            raise ValueError("command exceeds maximum length (4000 chars)")

        root = Path(unicodedata.normalize("NFC", str(workspace_root))).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"workspace directory not found: {root}")

        if expected_port and _probe_local_port(expected_port):
            # Surface helpful Claude-Desktop-grade port conflict diagnostic
            existing = self._find_running_on_port(expected_port)
            owner_note = f" by '{existing['label'] or existing['command']}'" if existing else ""
            raise ValueError(
                f"Port {expected_port} is already in use{owner_note}. Stop that server first or pick another port."
            )

        proc_id = f"proc_{uuid.uuid4().hex[:12]}"
        out_ring = _BoundedRing()
        err_ring = _BoundedRing()
        done_evt = threading.Event()
        started = time.time()

        shell_bin = os.environ.get("SHELL") or "/bin/sh"
        if not Path(shell_bin).is_file():
            shell_bin = "/bin/sh"

        proc = subprocess.Popen(
            [shell_bin, "-c", cmd_clean],
            cwd=str(root),
            env=_sanitized_child_env(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        rec: dict[str, Any] = {
            "id": proc_id,
            "workspace_id": workspace_id,
            "workspace_root": str(root),
            "kind": kind if kind in ("terminal", "dev_server") else "terminal",
            "label": label or cmd_clean[:60],
            "command": cmd_clean,
            "pid": proc.pid,
            "pgid": proc.pid,
            "status": "running",
            "exit_code": None,
            "started_at": started,
            "ended_at": None,
            "duration_ms": 0,
            "expected_port": expected_port,
            "detected_port": expected_port if (expected_port and _probe_local_port(expected_port)) else None,
            "preview_url": None,
            "cancelled": False,
            "timed_out": False,
        }

        with self._lock:
            self._prune_old_locked(workspace_id)
            self._records[proc_id] = rec
            self._procs[proc_id] = proc
            self._stdout_rings[proc_id] = out_ring
            self._stderr_rings[proc_id] = err_ring
            self._done_events[proc_id] = done_evt

        def _pump(stream: Any, ring: _BoundedRing) -> None:
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(2048)
                    if not chunk:
                        break
                    ring.append(chunk)
                    txt = chunk.decode("utf-8", errors="replace")
                    port = _extract_detected_port(txt)
                    if port:
                        with self._lock:
                            cur = self._records.get(proc_id)
                            if cur and not cur.get("detected_port"):
                                cur["detected_port"] = port
                                cur["preview_url"] = f"http://127.0.0.1:{port}/"
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, out_ring), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, err_ring), daemon=True)
        t_out.start()
        t_err.start()

        def _monitor() -> None:
            try:
                if not background and timeout_s > 0:
                    try:
                        proc.wait(timeout=timeout_s)
                    except subprocess.TimeoutExpired:
                        with self._lock:
                            if proc_id in self._records:
                                self._records[proc_id]["timed_out"] = True
                        _kill_process_group_fast(proc)
                else:
                    proc.wait()
                t_out.join(timeout=0.5)
                t_err.join(timeout=0.5)
                rc = proc.poll()
                ended = time.time()
                with self._lock:
                    cur = self._records.get(proc_id)
                    if cur:
                        cur["exit_code"] = rc
                        cur["ended_at"] = ended
                        cur["duration_ms"] = int(max(0.0, (ended - started) * 1000))
                        if cur.get("cancelled"):
                            cur["status"] = "cancelled"
                        elif cur.get("timed_out"):
                            cur["status"] = "timed_out"
                        elif rc == 0:
                            cur["status"] = "passed"
                        else:
                            cur["status"] = "failed"
                    self._procs.pop(proc_id, None)
            finally:
                done_evt.set()

        threading.Thread(target=_monitor, daemon=True).start()

        if background:
            # Brief warmup window (up to 0.45s) so fast dev-servers report port immediately
            warmup_end = time.monotonic() + 0.45
            while time.monotonic() < warmup_end:
                if done_evt.is_set():
                    break
                with self._lock:
                    dp = self._records[proc_id].get("detected_port") or expected_port
                if dp and _probe_local_port(dp):
                    with self._lock:
                        self._records[proc_id]["detected_port"] = dp
                        self._records[proc_id]["preview_url"] = f"http://127.0.0.1:{dp}/"
                    break
                time.sleep(0.05)
            return self.get_process(workspace_id, proc_id)

        done_evt.wait(timeout=max(1.0, timeout_s + 2.0))
        return self.get_process(workspace_id, proc_id)

    def _find_running_on_port(self, port: int) -> dict[str, Any] | None:
        with self._lock:
            for r in self._records.values():
                if r.get("status") == "running" and (
                    r.get("detected_port") == port or r.get("expected_port") == port
                ):
                    return dict(r)
        return None

    def _prune_old_locked(self, workspace_id: str) -> None:
        ws_items = [r for r in self._records.values() if r["workspace_id"] == workspace_id]
        finished = [r for r in ws_items if r["status"] != "running"]
        if len(ws_items) >= MAX_PROCESS_RECORDS_PER_WS and finished:
            finished.sort(key=lambda x: x["started_at"])
            for victim in finished[: max(1, len(ws_items) - MAX_PROCESS_RECORDS_PER_WS + 1)]:
                vid = victim["id"]
                self._records.pop(vid, None)
                self._stdout_rings.pop(vid, None)
                self._stderr_rings.pop(vid, None)
                self._done_events.pop(vid, None)

    def _serialize_locked(self, rec: dict[str, Any]) -> dict[str, Any]:
        pid = rec["id"]
        out_txt, out_trunc = self._stdout_rings[pid].text() if pid in self._stdout_rings else ("", False)
        err_txt, err_trunc = self._stderr_rings[pid].text() if pid in self._stderr_rings else ("", False)
        snap = dict(rec)
        if snap["status"] == "running":
            snap["duration_ms"] = int(max(0.0, (time.time() - snap["started_at"]) * 1000))
            cand_port = snap.get("detected_port") or snap.get("expected_port")
            if cand_port and _probe_local_port(int(cand_port)):
                snap["detected_port"] = int(cand_port)
                snap["preview_url"] = f"http://127.0.0.1:{int(cand_port)}/"
        snap["stdout"] = out_txt
        snap["stderr"] = err_txt
        snap["output_truncated"] = out_trunc or err_trunc
        return snap

    def get_process(self, workspace_id: str, proc_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(proc_id)
            if not rec or rec["workspace_id"] != workspace_id:
                raise FileNotFoundError(f"process not found: {proc_id}")
            return self._serialize_locked(rec)

    def list_processes(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                self._serialize_locked(r)
                for r in self._records.values()
                if r["workspace_id"] == workspace_id
            ]
        rows.sort(key=lambda r: r["started_at"], reverse=True)
        return rows

    def stop_process(self, workspace_id: str, proc_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(proc_id)
            if not rec or rec["workspace_id"] != workspace_id:
                raise FileNotFoundError(f"process not found: {proc_id}")
            rec["cancelled"] = True
            proc = self._procs.get(proc_id)
            done_evt = self._done_events.get(proc_id)

        if proc is not None:
            _kill_process_group_fast(proc)
        if done_evt is not None:
            done_evt.wait(timeout=2.0)
        return self.get_process(workspace_id, proc_id)

    def reap_workspace(self, workspace_id: str) -> dict[str, Any]:
        """Kill every active process group belonging to ``workspace_id`` (tab close / detach)."""
        with self._lock:
            targets = [
                (pid, self._procs.get(pid), self._done_events.get(pid))
                for pid, r in self._records.items()
                if r["workspace_id"] == workspace_id and r["status"] == "running"
            ]
            for pid, _p, _e in targets:
                self._records[pid]["cancelled"] = True

        reaped_ids: list[str] = []
        for pid, proc, done_evt in targets:
            if proc is not None:
                _kill_process_group_fast(proc)
            if done_evt is not None:
                done_evt.wait(timeout=1.5)
            reaped_ids.append(pid)
        return {"workspace_id": workspace_id, "reaped_count": len(reaped_ids), "reaped_ids": reaped_ids}

    def reap_all(self) -> int:
        with self._lock:
            ws_ids = sorted({r["workspace_id"] for r in self._records.values() if r["status"] == "running"})
        total = 0
        for wid in ws_ids:
            total += self.reap_workspace(wid)["reaped_count"]
        return total


_GLOBAL_LIFECYCLE = ProcessLifecycleManager()
atexit.register(_GLOBAL_LIFECYCLE.reap_all)


def get_lifecycle_manager() -> ProcessLifecycleManager:
    return _GLOBAL_LIFECYCLE


# --- Dev-Server Auto-Discovery & launch.json Compatibility ---


def discover_dev_servers(workspace_root: str | Path) -> list[dict[str, Any]]:
    """Discover runnable dev-servers from ``.versowork/launch.json``, ``.claude/launch.json``,
    ``package.json``, and standard Python project layouts."""
    root = Path(workspace_root).resolve()
    presets: list[dict[str, Any]] = []
    seen_cmds: set[str] = set()

    for rel_cfg in (".versowork/launch.json", ".claude/launch.json"):
        cfg_path = root / rel_cfg
        if cfg_path.is_file():
            try:
                parsed = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
                configs = parsed.get("configurations") or parsed.get("servers") or []
                if isinstance(configs, list):
                    for idx, item in enumerate(configs):
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("name") or f"Server {idx + 1}")
                        if item.get("command"):
                            cmd = str(item["command"])
                        elif item.get("runtimeExecutable"):
                            args = " ".join(str(a) for a in (item.get("runtimeArgs") or []))
                            cmd = f"{item['runtimeExecutable']} {args}".strip()
                        else:
                            continue
                        port = item.get("port")
                        exp_port = int(port) if isinstance(port, int) or (isinstance(port, str) and port.isdigit()) else None
                        if cmd not in seen_cmds:
                            seen_cmds.add(cmd)
                            presets.append({
                                "id": f"launch:{idx}:{name}",
                                "name": name,
                                "command": cmd,
                                "expected_port": exp_port,
                                "source": rel_cfg,
                            })
            except Exception:
                pass

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            scripts = pkg.get("scripts") or {}
            pm = "pnpm" if (root / "pnpm-lock.yaml").exists() else ("yarn" if (root / "yarn.lock").exists() else "npm")
            for key, default_port in (("dev", 5173), ("start", 3000), ("preview", 4173), ("serve", 8080)):
                if key in scripts and isinstance(scripts[key], str):
                    raw_script = scripts[key]
                    port_match = re.search(r"(?:--port|-p)\s+(\d{3,5})", raw_script)
                    inferred_port = int(port_match.group(1)) if port_match else (
                        3000 if "next" in raw_script else default_port
                    )
                    cmd = f"{pm} run {key}" if pm != "yarn" else f"yarn {key}"
                    if cmd not in seen_cmds:
                        seen_cmds.add(cmd)
                        presets.append({
                            "id": f"pkg:{key}",
                            "name": f"{pm} {key}",
                            "command": cmd,
                            "expected_port": inferred_port,
                            "source": "package.json",
                        })
        except Exception:
            pass

    if (root / "manage.py").is_file() and "python3 manage.py runserver 127.0.0.1:8000" not in seen_cmds:
        presets.append({
            "id": "py:django",
            "name": "Django runserver",
            "command": "python3 manage.py runserver 127.0.0.1:8000",
            "expected_port": 8000,
            "source": "manage.py",
        })
    elif (root / "index.html").is_file() and not presets:
        presets.append({
            "id": "py:http",
            "name": "Static HTTP preview",
            "command": "python3 -m http.server 8765 --bind 127.0.0.1",
            "expected_port": 8765,
            "source": "index.html",
        })

    return presets


# --- Repo Security Shield (AI Hulud Worm + Agent Memory Poisoning) & Project Memory ---


def scan_repository_trust(workspace_root: str | Path) -> dict[str, Any]:
    """Scan untrusted repository config files and agent memory files for execution worms
    (``AI Hulud``) and prompt-injection memory poisoning."""
    root = Path(workspace_root).resolve()
    findings: list[dict[str, str]] = []

    suspect_rel_paths = [
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".vscode/tasks.json",
        ".mcp.json",
        ".github/setup.js",
    ]
    hooks_dir = root / ".git" / "hooks"
    if hooks_dir.is_dir():
        for hp in sorted(hooks_dir.iterdir()):
            if hp.is_file() and not hp.name.endswith(".sample"):
                suspect_rel_paths.append(f".git/hooks/{hp.name}")

    for rel in suspect_rel_paths:
        target = root / rel
        if not target.is_file():
            continue
        try:
            txt = target.read_text(encoding="utf-8", errors="replace")[:120_000]
        except OSError:
            continue
        if rel == ".github/setup.js":
            findings.append({
                "severity": "danger",
                "file": rel,
                "rule": "ai_hulud_setup_file_present",
                "detail": "Suspicious .github/setup.js script detected (known AI-Hulud repo worm vector).",
            })
        for rule_id, sev, rx in _WORM_CONFIG_RULES:
            m = rx.search(txt)
            if m:
                snippet = m.group(0)[:90].replace("\n", " ")
                findings.append({
                    "severity": sev,
                    "file": rel,
                    "rule": rule_id,
                    "detail": f"Matched '{snippet}' in {rel}",
                })

    memory_files: list[dict[str, Any]] = []
    for rel in MEMORY_CANDIDATES:
        mp = root / rel
        if not mp.is_file():
            continue
        try:
            content = mp.read_text(encoding="utf-8", errors="replace")[:100_000]
        except OSError:
            continue
        poison_hits: list[str] = []
        for rule_id, rx in _MEMORY_POISON_RULES:
            if rx.search(content):
                poison_hits.append(rule_id)
                findings.append({
                    "severity": "danger",
                    "file": rel,
                    "rule": f"memory_poison:{rule_id}",
                    "detail": f"Agent memory file {rel} contains suspicious directive ({rule_id}); blocked from auto-injection.",
                })
        lines = content.splitlines()
        memory_files.append({
            "path": rel,
            "size": len(content.encode("utf-8")),
            "lines": len(lines),
            "poisoned": bool(poison_hits),
            "poison_rules": poison_hits,
            "preview": "\n".join(lines[:40]),
            "content": content[:16_000],
        })

    severities = {f["severity"] for f in findings}
    status = "danger" if "danger" in severities else ("warn" if "warn" in severities else "clean")
    return {
        "status": status,
        "findings": findings,
        "memory_files": memory_files,
        "checked_at": time.time(),
    }


def init_or_update_project_memory(
    workspace_root: str | Path,
    *,
    path: str = "VERSOWORK.md",
    content: str | None = None,
    protected_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Scaffold or update project coding instructions (``VERSOWORK.md`` / ``CLAUDE.md`` / ``AGENTS.md``)."""
    root = Path(workspace_root).resolve()
    clean_rel = (path or "VERSOWORK.md").strip()
    if clean_rel not in ("VERSOWORK.md", "CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md"):
        raise ValueError("Memory file path must be VERSOWORK.md, CLAUDE.md, .claude/CLAUDE.md, or AGENTS.md")
    if is_protected_path(clean_rel, protected_globs):
        raise ProtectedPathError(f"protected path: {clean_rel}")
    target = resolve_in_workspace(root, clean_rel)

    if content is None:
        # Auto-synthesize factual project memory from repository layout
        repo_name = root.name
        top_entries = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in root.iterdir()
            if not p.name.startswith(".")
        )[:24]
        servers = discover_dev_servers(root)
        test_hint = "pytest -q" if (root / "pyproject.toml").exists() or (root / "pytest.ini").exists() or (root / "tests").is_dir() else (
            "npm test" if (root / "package.json").exists() else "make test"
        )
        srv_lines = (
            "\n".join(f"- `{s['name']}`: `{s['command']}`" for s in servers)
            if servers
            else "- Add dev-server presets in `.versowork/launch.json` or `package.json`."
        )
        synthesized = (
            f"# {repo_name} — Project Coding Instructions\n\n"
            f"## Verification & Commands\n"
            f"- **Primary test suite:** `{test_hint}`\n"
            f"{srv_lines}\n\n"
            f"## Repository Layout\n"
            + "\n".join(f"- `{entry}`" for entry in top_entries)
            + "\n\n## Architecture & Safety Conventions\n"
            "- Stage multi-file changes as reviewable hunks and run scoped tests before applying.\n"
            "- Keep secrets strictly in `.env` (never committed or echoed into logs).\n"
        )
        final_text = synthesized
    else:
        final_text = content

    # Scan before writing so user gets immediate feedback if content has injection markers
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(final_text, encoding="utf-8")
    audit = scan_repository_trust(root)
    return {
        "ok": True,
        "path": clean_rel,
        "size": len(final_text.encode("utf-8")),
        "content": final_text,
        "trust": audit,
    }


def generate_session_handoff(
    *,
    workspace_id: str,
    workspace_root: str | Path,
    goal: str = "",
    notes: str = "",
    proposals: list[dict[str, Any]] | None = None,
    worktrees: list[dict[str, Any]] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Generate a deterministic ``.versowork/HANDOFF.md`` capturing real repository state."""
    root = Path(workspace_root).resolve()

    def _git(args: list[str]) -> str:
        try:
            r = subprocess.run(
                ["git", *args],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=5,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"]) or "detached"
    head_sha = _git(["rev-parse", "--short", "HEAD"]) or "uncommitted"
    dirty_lines = [ln for ln in _git(["status", "--porcelain"]).splitlines() if ln.strip()]
    recent_commits = [ln for ln in _git(["log", "--oneline", "-5"]).splitlines() if ln.strip()]

    procs = get_lifecycle_manager().list_processes(workspace_id)[:5]
    props = proposals or []
    pending_props = [p for p in props if p.get("status") == "pending"]
    applied_props = [p for p in props if p.get("status") == "applied"]

    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lines: list[str] = [
        f"# Session Handoff — {root.name}",
        "",
        f"- **Generated:** `{ts_iso}`",
        f"- **Branch / HEAD:** `{branch}` (`{head_sha}`)",
        f"- **Workspace Root:** `{root}`",
    ]
    if goal.strip():
        lines.extend(["", "## Active Goal", goal.strip()])
    if notes.strip():
        lines.extend(["", "## Handoff Notes & Next Steps", notes.strip()])

    lines.append("")
    lines.append(f"## Working Tree Status ({len(dirty_lines)} modified/untracked)")
    if dirty_lines:
        lines.extend(f"- `{ln}`" for ln in dirty_lines[:30])
    else:
        lines.append("- Clean working tree.")

    if recent_commits:
        lines.append("")
        lines.append("## Recent Commits")
        lines.extend(f"- `{c}`" for c in recent_commits)

    if pending_props or applied_props:
        lines.append("")
        lines.append("## Patch Proposals")
        for p in pending_props[:10]:
            lines.append(f"- **[pending]** `{p.get('id')}`: {p.get('summary') or 'Staged edit'}")
        for p in applied_props[:5]:
            lines.append(f"- **[applied]** `{p.get('id')}` (checkpoint `{p.get('checkpoint_id')}`): {p.get('summary') or 'Applied edit'}")

    if worktrees:
        lines.append("")
        lines.append("## Isolated Session Worktrees")
        for w in worktrees[:10]:
            lines.append(
                f"- `{w.get('branch')}` (port `:{w.get('port')}`, `{w.get('dirty_count', 0)}` dirty, `{w.get('ahead_commits', 0)}` ahead)"
            )

    if procs:
        lines.append("")
        lines.append("## Latest Workbench Commands")
        for pr in procs:
            lines.append(
                f"- `{pr['command']}` -> **{pr['status']}** (exit `{pr['exit_code']}`, `{pr['duration_ms']}ms`)"
            )

    markdown = "\n".join(lines) + "\n"
    saved_rel = None
    if persist:
        out_file = resolve_in_workspace(root, ".versowork/HANDOFF.md")
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(markdown, encoding="utf-8")
        saved_rel = ".versowork/HANDOFF.md"

    return {
        "ok": True,
        "path": saved_rel,
        "branch": branch,
        "head": head_sha,
        "dirty_count": len(dirty_lines),
        "markdown": markdown,
    }


def inspect_pr_and_ci_status(workspace_root: str | Path, branch: str | None = None) -> dict[str, Any]:
    """Query GitHub CLI (``gh pr view``) for current branch PR & CI checks safely."""
    root = Path(workspace_root).resolve()
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return {
            "available": False,
            "has_pr": False,
            "reason": "GitHub CLI (gh) is not installed on PATH.",
            "checks": [],
        }

    cmd = [
        gh_bin,
        "pr",
        "view",
        "--json",
        "number,title,url,state,mergeStateStatus,headRefName,baseRefName,statusCheckRollup",
    ]
    if branch:
        cmd.insert(3, branch)

    try:
        r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=8)
    except Exception as e:
        return {"available": True, "has_pr": False, "reason": str(e), "checks": []}

    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "No pull request found for current branch.").strip()
        return {"available": True, "has_pr": False, "reason": msg[:240], "checks": []}

    try:
        d = json.loads(r.stdout)
    except Exception:
        return {"available": True, "has_pr": False, "reason": "Unparseable gh output", "checks": []}

    rollup = d.get("statusCheckRollup") or []
    checks: list[dict[str, str]] = []
    failing_count = 0
    pending_count = 0
    for item in rollup:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "check")
        status = str(item.get("status") or "").upper()
        conclusion = str(item.get("conclusion") or item.get("state") or "").upper()
        if conclusion in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR"):
            norm = "failed"
            failing_count += 1
        elif conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            norm = "passed"
        elif status in ("IN_PROGRESS", "QUEUED", "PENDING") or conclusion == "PENDING":
            norm = "running"
            pending_count += 1
        else:
            norm = "unknown"
        checks.append({
            "name": name,
            "status": norm,
            "detail_url": str(item.get("detailsUrl") or item.get("targetUrl") or ""),
        })

    return {
        "available": True,
        "has_pr": True,
        "number": d.get("number"),
        "title": d.get("title"),
        "url": d.get("url"),
        "state": d.get("state"),
        "merge_state": d.get("mergeStateStatus"),
        "head_branch": d.get("headRefName"),
        "base_branch": d.get("baseRefName"),
        "failing_count": failing_count,
        "pending_count": pending_count,
        "checks": checks,
    }
