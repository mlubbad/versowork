"""
Integrations domain layer — Skills, GitHub import, Connectors, Web search.

UI-agnostic. Everything here is plain sync Python (callers wrap blocking work in
asyncio.to_thread). Keeps the composer's "+" menu features out of core.py.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import zipfile
from pathlib import Path

from . import (
    bigquery,
    chroma,
    config,
    jsonstore,
    knowledge,
    llm,
    mcp_registry,
    tenancy,
    workspace_store,
)

SKILLS_DIR = Path(os.getenv("SKILLS_DIR", str(config.REPO_ROOT / "skills")))


# --------------------------------------------------------------------------- #
#  Skills  (skills/*.md with optional YAML-ish frontmatter)
#
#  Canonical implementation now lives in ocd_core.skills (merged with the copy
#  that used to live in root app.py). Re-exported here so the integrations
#  public API (list_skills/get_skill/matching_skill, plus the private alias
#  _split_frontmatter) is unchanged. ocd_core.skills defaults to
#  config.SKILLS_DIR, which resolves to the same skills/ dir as SKILLS_DIR above.
#  The returned dicts are a superset of the old ones (they additionally carry
#  file_triggers + references), which is backward-compatible for callers.
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
#  Plugins runtime — load plugins/*.py exposing TOOL (schema) + run(args)
# --------------------------------------------------------------------------- #
PLUGINS_DIR = Path(os.getenv("PLUGINS_DIR", str(config.REPO_ROOT / "plugins")))


# Loaded plugin modules are cached by (path, mtime). list_plugins()/plugin_tools()
# run on EVERY agent turn, so without this every turn re-imported and re-EXECUTED
# each plugin file's top-level code (paying its imports + side effects each time).
# We re-exec only when a file's mtime changes; a plugin edit is picked up on save.
_PLUGIN_CACHE: dict[Path, tuple[float, object]] = {}


def _load_plugin_module(path: Path):
    import importlib.util
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cached = _PLUGIN_CACHE.get(path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        spec = importlib.util.spec_from_file_location(
            f"ocd_plugin_{path.stem}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception:
        return None
    _PLUGIN_CACHE[path] = (mtime, mod)
    return mod


def list_plugins() -> list[dict]:
    out = []
    if not PLUGINS_DIR.is_dir():
        return out
    for f in sorted(PLUGINS_DIR.glob("*.py")):
        if f.name.startswith("_"):
            continue
        mod = _load_plugin_module(f)
        if mod and hasattr(mod, "TOOL") and hasattr(mod, "run"):
            out.append({
                "name": getattr(mod, "NAME", f.stem),
                "description": getattr(mod, "DESCRIPTION", "")[:120],
                "tool": mod.TOOL,
            })
    return out


def plugin_tools(enabled: list[str]) -> list[dict]:
    return [p["tool"] for p in list_plugins() if p["name"] in enabled]


def run_plugin(name: str, args: dict) -> str:
    for f in PLUGINS_DIR.glob("*.py"):
        if f.name.startswith("_"):
            continue
        mod = _load_plugin_module(f)
        if mod and getattr(mod, "NAME", f.stem) == name and hasattr(mod, "run"):
            try:
                return str(mod.run(args))
            except Exception as e:
                return f"Plugin '{name}' error: {e}"
    return f"Plugin '{name}' not found."


# --------------------------------------------------------------------------- #
#  Connectors — live status of built-in sources + managed REST connectors
#  User connectors persist to connectors.json and can be exposed as agent tools.
# --------------------------------------------------------------------------- #
CONNECTORS_FILE = config.REPO_ROOT / "connectors.json"


def _load_user_connectors() -> list[dict]:
    if tenancy.enforcing():
        return workspace_store.load_integrations("connector")
    return jsonstore.load_json(CONNECTORS_FILE, [])


def _save_user_connectors(items: list[dict]):
    if tenancy.enforcing():
        workspace_store.save_integrations("connector", items)
        return
    jsonstore.save_json(CONNECTORS_FILE, items)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_") or "rest"


def _connector_secret_key(cid: str) -> str:
    return f"connector:{cid}:auth"


def _connector_header_value(u: dict) -> str:
    """Resolve a connector's auth header value.

    Prefers the secret store (C3). Falls back to any legacy inline ``header_value``
    for back-compat with connectors saved before secrets were externalized.
    """
    if u.get("has_secret"):
        from . import secrets
        return secrets.get_secret_store().get(_connector_secret_key(u["id"])) or ""
    return u.get("header_value", "")


def add_connector(name: str, base_url: str, header_key: str = "",
                  header_value: str = "") -> dict:
    items = _load_user_connectors()
    cid = _slug(name)
    base = cid
    i = 2
    while any(it["id"] == cid for it in items):
        cid = f"{base}_{i}"
        i += 1
    item = {"id": cid, "name": name.strip() or cid, "type": "rest",
            "base_url": base_url.strip().rstrip("/"),
            "header_key": header_key.strip(), "has_secret": False}
    # C3: the secret value goes to the OS keychain / encrypted store, never to the
    # git-ignored-but-plaintext connectors.json.
    secret = (header_value or "").strip()
    if secret:
        from . import secrets
        secrets.get_secret_store().set(_connector_secret_key(cid), secret)
        item["has_secret"] = True
    items.append(item)
    _save_user_connectors(items)
    return item


def remove_connector(cid: str) -> bool:
    items = _load_user_connectors()
    found = any(it["id"] == cid for it in items)
    for it in items:
        if it["id"] == cid and it.get("has_secret"):
            from . import secrets
            secrets.get_secret_store().delete(_connector_secret_key(cid))
    _save_user_connectors([i for i in items if i["id"] != cid])
    return found


def _http_get(url: str, headers: dict, timeout: int = 15):
    from . import egress
    return egress.safe_get(url, headers=headers, timeout=timeout)


class ConnectorBlocked(Exception):
    """Raised when a connector URL targets a blocked host or unsupported scheme."""


def _safe_outbound_get(url: str, headers: dict, auth_header: str = "",
                       timeout: int = 15, max_redirects: int = 4):
    """SSRF-guarded GET for user-configured connectors (review finding H2).

    Delegates to ``egress.safe_get``, which: (1) rejects non-http(s) schemes and
    private/internal hosts via ``assert_public_url`` BEFORE connecting and pins the
    socket to the validated address, (2) re-validates every redirect hop manually
    (closing the redirect-to-internal SSRF), and (3) DROPS the connector's custom
    auth header on any cross-origin redirect so a hostile endpoint can't harvest
    the user's API key by bouncing the request elsewhere.
    """
    from . import egress

    try:
        return egress.safe_get(
            url,
            headers=headers,
            timeout=timeout,
            max_redirects=max_redirects,
            sensitive_headers=(auth_header,),
        )
    except egress.EgressBlocked as exc:
        raise ConnectorBlocked(str(exc)) from exc


def test_connector(cid: str) -> str:
    u = next((x for x in _load_user_connectors() if x["id"] == cid), None)
    if not u:
        return "Connector not found."
    headers = {"User-Agent": _UA}
    if u.get("header_key"):
        headers[u["header_key"]] = _connector_header_value(u)
    try:
        r = _safe_outbound_get(u["base_url"], headers, auth_header=u.get("header_key", ""))
        return f"OK — HTTP {r.status_code} from {u['base_url']}"
    except ConnectorBlocked as e:
        return f"Blocked: {e}"
    except Exception as e:
        return f"Failed: {str(e)[:120]}"


def list_connectors() -> list[dict]:
    connectors = []
    # BigQuery is an OPT-IN builtin: only advertise (and only touch Google auth) when
    # it's actually configured. A general model-agnostic install must not surface a
    # permanent "BigQuery — error" connector or run gcloud auth on every listing.
    if config.BIGQUERY_ENABLED:
        try:
            bigquery.get_bq_client()
            connectors.append({"id": "bigquery", "name": "BigQuery", "type": "builtin",
                               "status": "connected", "detail": config.PROJECT_ID})
        except Exception as e:
            connectors.append({"id": "bigquery", "name": "BigQuery", "type": "builtin",
                               "status": "error", "detail": str(e)[:80]})
    try:
        chroma._get_chroma()
        connectors.append({"id": "chromadb", "name": "ChromaDB (KB)", "type": "builtin",
                           "status": "connected", "detail": "local vector store"})
    except Exception as e:
        connectors.append({"id": "chromadb", "name": "ChromaDB (KB)", "type": "builtin",
                           "status": "error", "detail": str(e)[:80]})
    connectors.append({"id": "web", "name": "Web search", "type": "builtin",
                       "status": "available", "detail": "DuckDuckGo (keyless)"})
    for u in _load_user_connectors():
        connectors.append({"id": u["id"], "name": u["name"], "type": "rest",
                           "status": "configured", "detail": u.get("base_url", "")})
    return connectors


def connectors_attention() -> int:
    return sum(1 for c in list_connectors() if c["status"] == "error")


# ---- Connectors as agent tools (enabled REST connectors) ---- #
def _connector_tool_name(cid: str) -> str:
    return f"rest_{cid}"


def connector_tools(enabled_ids: list[str]) -> list[dict]:
    tools = []
    for u in _load_user_connectors():
        if u["id"] not in enabled_ids:
            continue
        tools.append({"type": "function", "function": {
            "name": _connector_tool_name(u["id"]),
            "description": (f"Call the '{u['name']}' REST API (base {u['base_url']}). "
                            "Provide `path` appended to the base URL "
                            "(e.g. '/v1/items?limit=5'). Returns the raw response."),
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "Path/query after the base URL."}},
                "required": ["path"]}}})
    return tools


def call_connector(cid: str, path: str) -> str:
    u = next((x for x in _load_user_connectors() if x["id"] == cid), None)
    if not u:
        return f"Connector '{cid}' not found."
    path = path or ""
    if path and not path.startswith("/") and not path.startswith("?"):
        path = "/" + path
    url = u["base_url"] + path
    headers = {"User-Agent": _UA, "Accept": "application/json, text/*"}
    if u.get("header_key"):
        headers[u["header_key"]] = _connector_header_value(u)
    try:
        r = _safe_outbound_get(url, headers, auth_header=u.get("header_key", ""), timeout=20)
        return f"HTTP {r.status_code} {url}\n{r.text[:3000]}"
    except ConnectorBlocked as e:
        return f"Connector '{cid}' blocked: {e}"
    except Exception as e:
        return f"Connector '{cid}' request failed: {str(e)[:160]}"


# --------------------------------------------------------------------------- #
#  MCP (Model Context Protocol) connectors — a real, non-REST connector path.
#  The app acts as an MCP *client*: it spawns/connects to an MCP server, discovers
#  its tools via list_tools(), and surfaces them to the agent as `mcp_<sid>_<tool>`.
#  This mirrors how Claude Desktop connectors actually work (MCP, not a REST key).
#
#  Tool specs are discovered ONCE at registration and cached in mcp_servers.json,
#  so the per-turn tool assembly stays synchronous; live sessions are owned by
#  the single-spawn mcp_registry (ONE persistent ClientSession per server,
#  reused across calls, with per-call timeouts + clean shutdown).
# --------------------------------------------------------------------------- #
MCP_FILE = config.REPO_ROOT / "mcp_servers.json"
# One-click desktop-extension bundles (.mcpb / legacy .dxt) unpack here, one dir
# per installed extension. Kept out of the repo tree via .gitignore.
EXTENSIONS_DIR = config.REPO_ROOT / "extensions"


# mtime-keyed cache of the registry file's TEXT. call_mcp re-reads the registry on
# EVERY MCP tool call (and mcp_tools on every turn), so the per-call disk read was a
# hot-path tax. Caching the text and parsing per call keeps the uncached semantics
# exactly — every caller still gets fresh objects it may mutate before saving.
# Writes go through _save_mcp_servers (jsonstore's atomic replace), which bumps the
# mtime and invalidates naturally — including edits by another process.
_MCP_CACHE: dict = {"mtime": None, "text": ""}


def _load_mcp_servers() -> list[dict]:
    if tenancy.enforcing():
        return workspace_store.load_integrations("mcp")
    try:
        mtime = MCP_FILE.stat().st_mtime_ns
    except OSError:
        return []
    if _MCP_CACHE["mtime"] != mtime:
        try:
            _MCP_CACHE.update({"mtime": mtime,
                               "text": MCP_FILE.read_text(encoding="utf-8")})
        except OSError:
            return []
    try:
        data = json.loads(_MCP_CACHE["text"])
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001 - corrupt file reads as empty, like load_json
        return []


def _save_mcp_servers(items: list[dict]):
    if tenancy.enforcing():
        workspace_store.save_integrations("mcp", items)
        return
    jsonstore.save_json(MCP_FILE, items)


# NOTE: the per-call spawn helpers (_run_async / _mcp_session /
# _mcp_discover_async / _mcp_call_async) were removed in favor of the
# single-spawn mcp_registry, which keeps ONE persistent ClientSession per
# server (reused across calls) with per-call timeouts and clean shutdown.


def _mcp_auth_key(sid: str) -> str:
    return f"mcp:{sid}:auth_token"


def _bundled_node() -> str:
    """Path to the desktop shell's bundled Node runtime, or "" when absent. The Tauri
    shell sets OCD_NODE when it spawns this backend so .mcpb extensions that launch
    `node` work on machines with no system Node — the packaged app ships its own
    runtime, mirroring the ${PYTHON} substitution for bundled-Python extensions."""
    p = os.getenv("OCD_NODE", "").strip()
    return p if p and Path(p).is_file() else ""


def _resolve_cfg(cfg: dict) -> dict:
    """Resolve a stored MCP server cfg for connection: expand portable placeholders
    (${PYTHON}, ${REPO_ROOT}) for stdio, and inject the auth Bearer header (from the
    keychain, never mcp_servers.json) for remote servers."""
    import sys
    repl = {"${PYTHON}": sys.executable, "${REPO_ROOT}": str(config.REPO_ROOT)}

    def _sub(s):
        if isinstance(s, str):
            for k, v in repl.items():
                s = s.replace(k, v)
        return s

    out = dict(cfg)
    out["env"] = cfg.get("env") or None
    if cfg.get("url"):
        headers = dict(cfg.get("headers") or {})
        if cfg.get("auth"):
            from . import secrets
            token = secrets.get_secret_store().get(_mcp_auth_key(cfg["id"]))
            if token:
                headers["Authorization"] = f"Bearer {token}"
        out["headers"] = headers or None
        # OAuth 2.1 connectors attach an httpx.Auth provider that adds the stored token
        # and refreshes it silently (raising ReauthorizationRequired if re-login needed).
        if cfg.get("auth_mode") == "oauth":
            from . import mcp_oauth
            out["auth_provider"] = mcp_oauth.background_provider(cfg["id"], cfg["url"])
    else:
        out["command"] = _sub(cfg.get("command", ""))
        out["args"] = [_sub(a) for a in cfg.get("args", [])]
        # Preflight the executable so a missing CLI fails with an ACTIONABLE message
        # instead of the OS's raw spawn error ("[WinError 2] The system cannot find
        # the file specified" told a user nothing about WHICH file). shutil.which
        # mirrors the spawn search — PATH, PATHEXT on Windows (docker.exe, npx.cmd),
        # and absolute paths — and re-runs on every connect, so installing the tool
        # and pressing Retry recovers without restarting the app.
        if out["command"] and not shutil.which(out["command"]):
            node = _bundled_node() if out["command"] in ("node", "node.exe") else ""
            if node:
                # No system Node, but the desktop shell bundles one: launch with it,
                # and put its dir first on PATH so anything the server spawns
                # (`#!/usr/bin/env node`, npm shims) resolves the same runtime.
                out["command"] = node
                env = dict(out.get("env") or {})
                env["PATH"] = (str(Path(node).parent) + os.pathsep
                               + env.get("PATH", os.environ.get("PATH", "")))
                out["env"] = env
            else:
                raise FileNotFoundError(
                    f"'{out['command']}' was not found on this machine. Install it and "
                    f"try again — if it was installed just now, restart the app so the "
                    f"updated PATH is picked up, then press Retry.")
    return out


def add_mcp_server(name: str, command: str = "", args: list[str] | None = None, *,
                   url: str = "", transport: str = "", env: dict | None = None,
                   headers: dict | None = None, auth_token: str = "") -> dict:
    """Register an MCP server (stdio command OR a remote Streamable-HTTP/SSE url) and
    cache its tool specs. A remote auth token is stored in the OS keychain, never in
    mcp_servers.json. Discovery happens now so the tool list assembles synchronously."""
    if not url.strip():
        _require_stdio_mcp_enabled()
    else:
        from . import egress
        egress.assert_public_url(url)
    sid = _slug(name)
    items = [s for s in _load_mcp_servers() if s["id"] != sid]
    if url.strip():
        item = {"id": sid, "name": name.strip() or sid,
                "transport": (transport.strip().lower() or "http"),
                "url": url.strip(), "env": env or {},
                "headers": headers or {}, "auth": bool(auth_token)}
    else:
        item = {"id": sid, "name": name.strip() or sid, "transport": "stdio",
                "command": command.strip(), "args": args or [], "env": env or {}}
    if auth_token:
        from . import secrets
        secrets.get_secret_store().set(_mcp_auth_key(sid), auth_token)
    try:
        # Bounded so a slow/hung server can't block the add request for ~70s (the
        # per-call default). A server that needs longer registers as errored below.
        item["tools"] = mcp_registry.registry.discover(
            _resolve_cfg(item), timeout=config.MCP_ADD_TIMEOUT_SEC)
        item["status"] = "connected"
        item["detail"] = f"{len(item['tools'])} tools"
    except TimeoutError:
        item["tools"] = []
        item["status"] = "error"
        item["detail"] = (f"connection timed out after {config.MCP_ADD_TIMEOUT_SEC}s — "
                          "a first run may still be downloading the server (npx/uvx "
                          "packages, docker images); press Retry once it's had time "
                          "to finish")
    except Exception as e:
        item["tools"] = []
        item["status"] = "error"
        item["detail"] = str(e)[:300]
    items.append(item)
    _save_mcp_servers(items)
    return item


def add_oauth_mcp_server(name: str, url: str, transport: str = "http") -> dict:
    """Register a remote MCP server that authenticates via OAuth 2.1. Discovery is
    deferred until the user completes the interactive authorize (``authorize_mcp_oauth``),
    since it requires a browser round-trip. The server starts in an 'unauthorized' state."""
    from . import egress
    egress.assert_public_url(url)
    sid = _slug(name)
    items = [s for s in _load_mcp_servers() if s["id"] != sid]
    item = {"id": sid, "name": name.strip() or sid,
            "transport": (transport.strip().lower() or "http"),
            "url": url.strip(), "env": {}, "headers": {},
            "auth": False, "auth_mode": "oauth",
            "tools": [], "status": "unauthorized",
            "detail": "Authorize to connect."}
    items.append(item)
    _save_mcp_servers(items)
    return item


def authorize_mcp_oauth(sid: str, open_url=None) -> dict:
    """Drive the interactive OAuth 2.1 authorize for an ``auth_mode=oauth`` server:
    start a loopback listener, open the provider's authorize URL in the browser, wait for
    the redirect, let the SDK exchange the code (tokens land in the keychain), then
    discover the server's tools. The loopback listener and the MCP session share one event
    loop, so the callback resolves in-band. Returns the updated server record.

    NOTE: the browser round-trip is exercised against a live OAuth MCP server; here we
    verify the wiring (provider construction, registration, status) with unit tests.
    """
    import asyncio

    from . import egress, mcp_oauth
    s = _find_mcp(sid)
    if not s or not s.get("url") or s.get("auth_mode") != "oauth":
        raise ValueError("Not an OAuth MCP server.")
    opener = open_url or mcp_oauth.open_in_browser

    async def _run() -> tuple[list[dict], str]:
        import contextlib as _ctx

        from mcp import ClientSession

        catcher = mcp_oauth.LoopbackAuthCatcher()
        redirect_uri = await catcher.start()
        provider = mcp_oauth.interactive_provider(
            sid, s["url"], redirect_uri, open_url=opener, callback=catcher.wait)
        try:
            # Transport-aware: legacy SSE connectors authorize too (P1-6), not just
            # Streamable-HTTP.
            async with _ctx.AsyncExitStack() as stack:
                if (s.get("transport") or "http").lower() == "sse":
                    from mcp.client.sse import sse_client
                    read, write = await stack.enter_async_context(
                        sse_client(
                            s["url"],
                            auth=provider,
                            httpx_client_factory=egress.mcp_httpx_client_factory,
                        ))
                else:
                    from mcp.client.streamable_http import streamablehttp_client
                    read, write, _ = await stack.enter_async_context(
                        streamablehttp_client(
                            s["url"],
                            auth=provider,
                            httpx_client_factory=egress.mcp_httpx_client_factory,
                        ))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()  # triggers the OAuth flow on a 401
                resp = await session.list_tools()
                tools = [{"name": t.name, "description": t.description or "",
                          "inputSchema": getattr(t, "inputSchema", None) or {}}
                         for t in resp.tools]
            return tools, ""
        finally:
            await catcher.close()

    items = _load_mcp_servers()
    server = next((x for x in items if x["id"] == sid), None)
    try:
        tools, _ = asyncio.run(_run())
        if server is not None:
            server["tools"] = tools
            server["status"] = "connected"
            server["detail"] = f"{len(tools)} tools"
    except Exception as e:
        if server is not None:
            server["status"] = "error"
            server["detail"] = str(e)[:300]
    _save_mcp_servers(items)
    return next((x for x in _load_mcp_servers() if x["id"] == sid), server or {})


# --------------------------------------------------------------------------- #
#  Desktop extension bundles (.mcpb / legacy .dxt)
#
#  A bundle is a plain zip with a manifest.json at its root describing a bundled
#  MCP server (Claude Desktop's one-click-install format). We validate + unpack it
#  and register the server through the normal MCP path so its tools join the
#  agent's toolset. The manifest schema is an open, documented convention — this is
#  an original parser, not vendored code.
# --------------------------------------------------------------------------- #
class McpbError(Exception):
    """Raised when a .mcpb/.dxt bundle is malformed, unsafe, or missing config."""


def _is_stdio_mcp(server: dict) -> bool:
    """Return whether a persisted server executes a child process on this host."""
    return not server.get("url") and server.get("transport", "stdio") == "stdio"


def _require_stdio_mcp_enabled(server: dict | None = None) -> None:
    """Fail before a disabled stdio MCP can install, spawn, reconnect, or dispatch."""
    if not config.STDIO_MCP_ENABLED and (server is None or _is_stdio_mcp(server)):
        raise McpbError(
            "stdio MCP is disabled during containment; set OCD_ENABLE_STDIO_MCP=1 "
            "only in a trusted local environment"
        )


_MCPB_VAR = re.compile(r"\$\{([^}]+)\}")


def _mcpb_read_manifest(zf: zipfile.ZipFile) -> dict:
    try:
        raw = zf.read("manifest.json")
    except KeyError:
        raise McpbError("bundle has no manifest.json at its root") from None
    try:
        m = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001 - report any parse failure as a clean error
        raise McpbError(f"manifest.json is not valid JSON: {e}") from e
    if not isinstance(m, dict):
        raise McpbError("manifest.json must be a JSON object")
    return m


def _mcpb_resolve_user_config(manifest: dict, provided: dict) -> dict:
    """Merge caller-provided user_config over manifest defaults and enforce that
    every `required` field ends up with a value. Returns the effective mapping."""
    spec = manifest.get("user_config")
    if not isinstance(spec, dict):
        return dict(provided)
    final = dict(provided)
    for key, s in spec.items():
        if key not in final and isinstance(s, dict) and "default" in s:
            final[key] = s["default"]
    missing = [k for k, s in spec.items()
               if isinstance(s, dict) and s.get("required") and final.get(k) in (None, "")]
    if missing:
        raise McpbError("missing required user_config: " + ", ".join(sorted(missing)))
    return final


def _mcpb_subst(value, dirname: str, user_values: dict):
    """Expand ${__dirname}, ${user_config.<key>}, and ${HOME} in a string / list of
    strings / string-valued dict. Unknown placeholders are left intact."""
    def one(s: str) -> str:
        def repl(m: re.Match) -> str:
            key = m.group(1).strip()
            if key == "__dirname":
                return dirname
            if key.startswith("user_config."):
                return str(user_values.get(key[len("user_config."):], ""))
            if key == "HOME":
                return os.path.expanduser("~")
            return m.group(0)
        return _MCPB_VAR.sub(repl, s)

    if isinstance(value, str):
        return one(value)
    if isinstance(value, list):
        return [one(x) if isinstance(x, str) else x for x in value]
    if isinstance(value, dict):
        return {k: (one(v) if isinstance(v, str) else v) for k, v in value.items()}
    return value


_MCPB_MAX_ENTRIES = int(os.getenv("OCD_MCPB_MAX_ENTRIES", "5000"))
_MCPB_MAX_TOTAL_BYTES = int(os.getenv("OCD_MCPB_MAX_TOTAL_BYTES", str(500 * 1024 * 1024)))
_MCPB_MAX_RATIO = int(os.getenv("OCD_MCPB_MAX_RATIO", "200"))


def _mcpb_safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    """Extract every member under ``dest``, rejecting path-traversal ("zip slip")
    entries (absolute paths or ``..`` escapes) AND zip-bomb bundles (too many entries,
    too large expanded, or an implausible compression ratio) BEFORE writing to disk."""
    root = dest.resolve()
    total = 0
    count = 0
    for info in zf.infolist():
        name = info.filename
        if not name or name.endswith("/"):
            continue  # directory entries are created implicitly on member extract
        count += 1
        total += info.file_size
        if count > _MCPB_MAX_ENTRIES:
            raise McpbError(f"bundle has too many files (> {_MCPB_MAX_ENTRIES})")
        if total > _MCPB_MAX_TOTAL_BYTES:
            raise McpbError("bundle expands beyond the allowed size")
        if info.compress_size > 0 and info.file_size / info.compress_size > _MCPB_MAX_RATIO:
            raise McpbError(f"suspicious compression ratio in bundle member: {name}")
        target = (dest / name).resolve()
        if target != root and root not in target.parents:
            raise McpbError(f"unsafe path in bundle: {name}")
    try:
        zf.extractall(dest)  # safe: every member validated against dest above
    except Exception as e:  # noqa: BLE001 - corrupt member CRCs raise lazily here
        raise McpbError(f"bundle extraction failed: {str(e)[:200]}") from e


def mcpb_manifest_info(path: str | Path) -> dict:
    """Read a bundle's manifest without installing — lets a UI collect user_config
    up front. Returns name/version/description/author and the raw user_config spec."""
    src = Path(path)
    if not src.is_file():
        raise McpbError(f"bundle not found: {src}")
    try:
        with zipfile.ZipFile(src) as zf:
            m = _mcpb_read_manifest(zf)
    except zipfile.BadZipFile:
        raise McpbError("not a valid .mcpb/.dxt archive (bad zip)") from None
    return {"name": str(m.get("name") or ""), "version": str(m.get("version") or ""),
            "description": str(m.get("description") or "")[:400],
            "author": m.get("author") or {}, "user_config": m.get("user_config") or {}}


def install_mcpb(path: str | Path, user_values: dict | None = None) -> dict:
    """Install a Claude-Desktop-style extension bundle (.mcpb / legacy .dxt).

    Validates the manifest and required user_config, unpacks the (path-traversal-
    checked) archive under extensions/<name>/, resolves the server launch config
    (${__dirname}, ${user_config.*}), then registers it via ``add_mcp_server`` so
    its tools become available to the agent. Returns the persisted server record.
    """
    _require_stdio_mcp_enabled()
    src = Path(path)
    if not src.is_file():
        raise McpbError(f"bundle not found: {src}")
    try:
        zf = zipfile.ZipFile(src)
    except zipfile.BadZipFile:
        raise McpbError("not a valid .mcpb/.dxt archive (bad zip)") from None

    with zf:
        manifest = _mcpb_read_manifest(zf)
        name = str(manifest.get("name") or "").strip()
        if not name:
            raise McpbError("manifest.json is missing 'name'")
        server = manifest.get("server")
        if not isinstance(server, dict):
            raise McpbError("manifest.json is missing a 'server' object")
        mcp_config = server.get("mcp_config")
        if not isinstance(mcp_config, dict) or not mcp_config.get("command"):
            raise McpbError("manifest server.mcp_config.command is required")
        # Fail fast on missing config BEFORE we touch the filesystem.
        resolved_uc = _mcpb_resolve_user_config(manifest, user_values or {})

        # Extract into a staging dir and swap only on success: a bad bundle (zip
        # slip, corrupt member, disk full) must never destroy a working install —
        # update_mcpb feeds remotely downloaded assets straight through here.
        dest = EXTENSIONS_DIR / _slug(name)
        staging = EXTENSIONS_DIR / (_slug(name) + ".staging")
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            _mcpb_safe_extract(zf, staging)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        staging.rename(dest)

    # An update must not silently undo the user's per-tool switches (P1-12 is also
    # the dispatch-time allowlist) — remember them across the re-register below.
    prev = next((s for s in _load_mcp_servers() if s["id"] == _slug(name)), None)
    prev_disabled = set(prev.get("disabled_tools", [])) if prev else set()

    dirname = str(dest.resolve())
    command = _mcpb_subst(mcp_config["command"], dirname, resolved_uc)
    args = _mcpb_subst(mcp_config.get("args") or [], dirname, resolved_uc)
    env = _mcpb_subst(mcp_config.get("env") or {}, dirname, resolved_uc)
    # Prefer the app's bundled/frozen interpreter over whatever "python" resolves to
    # on PATH — the packaged desktop app ships without a system Python.
    if command in ("python", "python3"):
        command = "${PYTHON}"

    item = add_mcp_server(name, command, list(args), env=env or None)

    # Tag the persisted record so uninstall can reclaim the unpacked files and the
    # UI can show manifest metadata / an update path. Only a parseable GitHub URL
    # is recorded — anything else can never be checked, so the UI shouldn't offer it.
    repo = manifest.get("repository")
    repo_url = repo.get("url") if isinstance(repo, dict) else repo
    candidate = str(repo_url or manifest.get("homepage") or "")
    items = _load_mcp_servers()
    for s in items:
        if s["id"] == item["id"]:
            s["source"] = "mcpb"
            s["dir"] = dirname
            s["version"] = str(manifest.get("version") or "")
            s["description"] = str(manifest.get("description") or "")[:200]
            s["repository"] = candidate if _gh_repo_of(candidate) else ""
            if prev_disabled:
                # Prune to tools that still exist; on a failed discovery (no tool
                # list yet) keep everything rather than forget the user's choices.
                names = {t.get("name") for t in s.get("tools", [])}
                s["disabled_tools"] = sorted(prev_disabled & names if names else prev_disabled)
            item = s
            break
    _save_mcp_servers(items)

    # Remember the user's config answers (API keys, paths…) in the OS keychain —
    # never in mcp_servers.json — so a later update can re-resolve the new manifest
    # without asking for everything again.
    if resolved_uc:
        from . import secrets
        with contextlib.suppress(Exception):
            secrets.get_secret_store().set(
                _mcpb_user_config_key(item["id"]),
                json.dumps({k: str(v) for k, v in resolved_uc.items()}))
    return item


def _mcpb_user_config_key(sid: str) -> str:
    return f"mcp:{sid}:user_config"


_GH_REPO = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def _gh_repo_of(url: str) -> tuple[str, str] | None:
    """(owner, repo) from a GitHub URL (https or git@, optional .git), else None."""
    m = _GH_REPO.search((url or "").strip())
    return (m.group(1), m.group(2)) if m else None


def _ver_key(v: str) -> tuple[int, ...]:
    """Order versions by their numeric runs ("v1.2.10" > "1.2.9") — good enough for
    release tags without a semver dependency. Unparseable strings sort lowest."""
    return tuple(int(n) for n in re.findall(r"\d+", v or "")) or (-1,)


def check_mcpb_update(sid: str) -> dict:
    """Check GitHub Releases for a newer bundle of an installed .mcpb extension,
    using the repository URL recorded from its manifest at install time (P1-13).
    Returns {current, latest, url, notes, tag}; ``latest`` is None when current."""
    s = _find_mcp(sid)
    if not s or s.get("source") != "mcpb":
        raise McpbError("not an installed extension")
    repo = _gh_repo_of(s.get("repository", ""))
    if not repo:
        raise McpbError("this extension's manifest declares no GitHub repository "
                        "to check for updates")
    try:
        r = _http_get(f"https://api.github.com/repos/{repo[0]}/{repo[1]}/releases/latest",
                      {"Accept": "application/vnd.github+json", "User-Agent": _UA})
    except Exception as e:
        raise McpbError("update check failed — GitHub is unreachable "
                        f"({str(e)[:120] or type(e).__name__})") from e
    if r.status_code != 200:
        raise McpbError(f"GitHub release lookup failed (HTTP {r.status_code})")
    try:
        rel = r.json()
    except Exception as e:
        raise McpbError("GitHub returned an unexpected (non-JSON) response") from e
    asset = next((a for a in rel.get("assets", [])
                  if str(a.get("name", "")).lower().endswith((".mcpb", ".dxt"))), None)
    if not asset:
        raise McpbError("the latest release has no .mcpb/.dxt asset")
    tag = str(rel.get("tag_name") or rel.get("name") or "")
    current = str(s.get("version") or "")
    out = {"current": current, "latest": None, "url": "", "notes": "", "tag": tag}
    # Numeric compare against the manifest version, PLUS tag identity against the
    # release we last installed — a repo whose tags carry more numeric runs than
    # its manifest version (tag v1.2.0, manifest "1.2"; date tags) would otherwise
    # look forever-newer and offer the same update in a loop.
    if tag != str(s.get("release_tag") or "") and _ver_key(tag) > _ver_key(current):
        out.update({"latest": tag.lstrip("vV"),
                    "url": str(asset.get("browser_download_url") or ""),
                    "notes": str(rel.get("body") or "")[:400]})
    return out


def update_mcpb(sid: str, user_values: dict | None = None) -> dict:
    """Download the newest release bundle and reinstall it in place (P1-13).

    The install-time user_config answers come back from the OS keychain and merge
    under any newly provided values — so an update that adds a required field fails
    with the same "missing required user_config" error the install UI already
    prompts for, and everything else updates with one click."""
    _require_stdio_mcp_enabled()
    import tempfile
    info = check_mcpb_update(sid)
    if not info.get("latest"):
        raise McpbError("already up to date")
    stored: dict = {}
    from . import secrets
    with contextlib.suppress(Exception):
        raw = secrets.get_secret_store().get(_mcpb_user_config_key(sid))
        stored = json.loads(raw) if raw else {}
    if not isinstance(stored, dict):
        stored = {}
    values = {**stored, **(user_values or {})}
    try:
        r = _http_get(info["url"], {"User-Agent": _UA, "Accept": "application/octet-stream"},
                      timeout=120)
    except Exception as e:
        raise McpbError(f"bundle download failed ({str(e)[:120] or type(e).__name__})") from e
    if r.status_code != 200:
        raise McpbError(f"bundle download failed (HTTP {r.status_code})")
    # Retire the running server only now, with the new bundle fully downloaded —
    # keeps the window where a tool call could respawn the old config as narrow
    # as the reinstall itself.
    s = _find_mcp(sid)
    if s:
        with contextlib.suppress(Exception):
            mcp_registry.registry.drop(_resolve_cfg(s))
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mcpb")
    try:
        tmp.write(r.content)
        tmp.close()
        item = install_mcpb(tmp.name, values)
    finally:
        Path(tmp.name).unlink(missing_ok=True)

    # Remember which release we just installed (see check_mcpb_update's tag-identity
    # guard), and — if the new manifest RENAMED the extension — retire the old
    # record so it doesn't linger half-updated next to the new one.
    items = _load_mcp_servers()
    for rec in items:
        if rec["id"] == item["id"]:
            rec["release_tag"] = info.get("tag", "")
            item = rec
            break
    _save_mcp_servers(items)
    if item["id"] != sid:
        with contextlib.suppress(Exception):
            remove_mcp_server(sid)
    return item


def remove_mcp_server(sid: str) -> bool:
    items = _load_mcp_servers()
    found = any(s["id"] == sid for s in items)
    for s in items:
        if s["id"] == sid:
            mcp_registry.registry.drop(_resolve_cfg(s))  # terminate the persistent session
            if s.get("auth"):
                from . import secrets
                with contextlib.suppress(Exception):
                    secrets.get_secret_store().delete(_mcp_auth_key(sid))
            # Forget any OAuth tokens + dynamic client registration for this connector.
            if s.get("auth_mode") == "oauth":
                from . import mcp_oauth
                mcp_oauth.clear_oauth(sid)
            # Reclaim a .mcpb extension's unpacked files, but only if the recorded
            # dir really lives under EXTENSIONS_DIR (never rmtree an arbitrary path).
            if s.get("source") == "mcpb":
                from . import secrets
                with contextlib.suppress(Exception):
                    secrets.get_secret_store().delete(_mcpb_user_config_key(sid))
                if s.get("dir"):
                    d = Path(s["dir"]).resolve()
                    if EXTENSIONS_DIR.resolve() in d.parents:
                        shutil.rmtree(d, ignore_errors=True)
    _save_mcp_servers([s for s in items if s["id"] != sid])
    return found


def refresh_mcp_server(sid: str) -> dict:
    """Re-connect a server from scratch (the error card's Retry): kill any live
    session, respawn, and re-discover with the same generous first-run timeout as
    add — a cold `npx`/`docker` download that timed out usually succeeds here."""
    items = _load_mcp_servers()
    for s in items:
        if s["id"] == sid:
            _require_stdio_mcp_enabled(s)
            try:
                mcp_registry.registry.drop(_resolve_cfg(s))  # respawn with fresh state
                s["tools"] = mcp_registry.registry.discover(
                    _resolve_cfg(s), timeout=config.MCP_ADD_TIMEOUT_SEC)
                s["status"] = "connected"
                s["detail"] = f"{len(s['tools'])} tools"
            except TimeoutError:
                s["status"] = "error"
                s["detail"] = (f"still timing out after {config.MCP_ADD_TIMEOUT_SEC}s — "
                               "check that the command runs in a terminal")
            except Exception as e:
                s["status"] = "error"
                s["detail"] = str(e)[:300]
            _save_mcp_servers(items)
            return s
    return {}


def _find_mcp(sid: str) -> dict | None:
    for s in _load_mcp_servers():
        if s["id"] == sid:
            return s
    return None


def mcp_resources(sid: str) -> list[dict]:
    """List an MCP server's resources ([] if it declares none / doesn't support them)."""
    s = _find_mcp(sid)
    if not s:
        return []
    if _is_stdio_mcp(s) and not config.STDIO_MCP_ENABLED:
        return []
    with contextlib.suppress(Exception):
        return mcp_registry.registry.list_resources(_resolve_cfg(s))
    return []


def mcp_read_resource(sid: str, uri: str) -> str:
    s = _find_mcp(sid)
    if not s:
        return ""
    _require_stdio_mcp_enabled(s)
    return mcp_registry.registry.read_resource(_resolve_cfg(s), uri)


def mcp_prompts(sid: str) -> list[dict]:
    """List an MCP server's prompts ([] if it declares none / doesn't support them)."""
    s = _find_mcp(sid)
    if not s:
        return []
    if _is_stdio_mcp(s) and not config.STDIO_MCP_ENABLED:
        return []
    with contextlib.suppress(Exception):
        return mcp_registry.registry.list_prompts(_resolve_cfg(s))
    return []


def mcp_get_prompt(sid: str, name: str, args: dict | None = None) -> dict:
    s = _find_mcp(sid)
    if not s:
        return {"messages": []}
    _require_stdio_mcp_enabled(s)
    return mcp_registry.registry.get_prompt(_resolve_cfg(s), name, args or {})


def _oauth_authorized(s: dict) -> bool:
    if s.get("auth_mode") != "oauth":
        return False
    from . import mcp_oauth
    return mcp_oauth.has_tokens(s["id"])


def _backfill_mcpb_repository(items: list[dict]) -> bool:
    """Extensions installed before the update feature have no `repository` recorded.
    Read it once from the unpacked manifest.json (and persist — even as "") so the
    update button appears for them without a remove/reinstall. Returns whether
    anything changed."""
    changed = False
    for s in items:
        if s.get("source") == "mcpb" and "repository" not in s:
            url = ""
            with contextlib.suppress(Exception):
                m = json.loads((Path(s.get("dir", "")) / "manifest.json")
                               .read_text(encoding="utf-8"))
                repo = m.get("repository")
                cand = str((repo.get("url") if isinstance(repo, dict) else repo)
                           or m.get("homepage") or "")
                url = cand if _gh_repo_of(cand) else ""
            s["repository"] = url
            changed = True
    return changed


def list_mcp_servers() -> list[dict]:
    """Registered MCP servers (tool NAMES included for the per-tool toggles, but not
    the verbose cached schemas)."""
    items = _load_mcp_servers()
    if _backfill_mcpb_repository(items):
        _save_mcp_servers(items)
    return [{"id": s["id"], "name": s["name"], "transport": s.get("transport", "stdio"),
             "command": s.get("command", ""), "args": s.get("args", []),
             "url": s.get("url", ""), "auth": bool(s.get("auth")),
             "auth_mode": s.get("auth_mode", ""), "authorized": _oauth_authorized(s),
             "source": s.get("source", ""), "version": s.get("version", ""),
             "repository": s.get("repository", ""),
             "status": s.get("status", "unknown"), "detail": s.get("detail", ""),
             "tool_count": len(s.get("tools", [])),
             "tools": [t.get("name", "") for t in s.get("tools", [])],
             "disabled_tools": s.get("disabled_tools", [])}
            for s in items]


def set_mcp_tool_enabled(sid: str, tool_name: str, enabled: bool) -> dict | None:
    """Enable/disable ONE tool within a connector (P1-12). Disabled tools are left out
    of the turn's tool assembly, so the model never sees them — and the dispatch-time
    allowlist (H6) means an injected call can't reach them either. Persisted on the
    server record."""
    items = _load_mcp_servers()
    server = next((s for s in items if s["id"] == sid), None)
    if server is None:
        return None
    disabled = set(server.get("disabled_tools", []))
    if enabled:
        disabled.discard(tool_name)
    else:
        disabled.add(tool_name)
    server["disabled_tools"] = sorted(disabled)
    _save_mcp_servers(items)
    return next(s for s in list_mcp_servers() if s["id"] == sid)


def mcp_oauth_status(sid: str) -> dict:
    """OAuth authorization status for a connector (never returns the token itself)."""
    from . import mcp_oauth
    return mcp_oauth.summarize_tokens(sid)


def mcp_tools(enabled_ids: list[str]) -> list[dict]:
    """Agent tool specs for the enabled MCP servers, named mcp_<sid>_<tool>.
    Tools the user disabled individually (P1-12) are left out — combined with the
    dispatch-time allowlist, they are unreachable for the turn."""
    out: list[dict] = []
    for s in _load_mcp_servers():
        if s["id"] not in enabled_ids:
            continue
        if _is_stdio_mcp(s) and not config.STDIO_MCP_ENABLED:
            continue
        disabled = set(s.get("disabled_tools", []))
        for t in s.get("tools", []):
            if t.get("name") in disabled:
                continue
            out.append({"type": "function", "function": {
                "name": f"mcp_{s['id']}_{t['name']}",
                "description": (t.get("description")
                               or f"{s['name']} · {t['name']}")[:1000],
                "parameters": t.get("inputSchema") or {"type": "object",
                                                        "properties": {}}}})
    return out


# A tool result carrying one of these means the connector needs re-auth, not that
# the model learned a fact — so we tag it to stop the agent inventing conclusions.
_AUTH_FAILURE_SIGNATURES = (
    "reauthentication", "gcloud auth", "application-default login", "invalid_grant",
    "invalid_rapt", "refresherror", "could not automatically determine credentials",
    "unauthorized", "permission denied", "access token", "not authenticated",
)


def _tag_auth_failure(result: str) -> str:
    """If a tool result reads like an auth failure, append a directive so a weak model
    doesn't treat the error text as data and hallucinate about the app."""
    if any(sig in result.lower() for sig in _AUTH_FAILURE_SIGNATURES):
        return (result + "\n\n[TOOL UNAVAILABLE — authentication problem. Do NOT infer "
                "anything about this application or its design from this error. Either "
                "answer from your own knowledge or tell the user the connector needs to "
                "be reconnected. Do not retry this tool.]")
    return result


def coerce_args_to_schema(args: dict, schema: dict) -> dict:
    """Best-effort repair of LLM-emitted argument types against the tool's JSON schema.

    Models (especially smaller BYOK ones) often stringify structured values —
    ``"[0, 0]"`` for an array, ``"true"`` for a boolean, ``"3"`` for an integer —
    which strict (pydantic-validated) MCP servers reject verbatim, and a weak model
    can then burn its whole step budget re-issuing the same failing call. Coerce ONLY
    when the value is a string and the parsed result matches the declared type;
    everything else passes through untouched so the server's own validation stays the
    source of truth."""
    props = (schema or {}).get("properties")
    if not isinstance(args, dict) or not isinstance(props, dict):
        return args
    out = dict(args)
    for key, val in args.items():
        spec = props.get(key)
        if not isinstance(spec, dict) or not isinstance(val, str):
            continue
        t = spec.get("type")
        if isinstance(t, list):  # union like ["array", "null"] — first concrete type
            t = next((x for x in t if x != "null"), None)
        try:
            if t in ("array", "object"):
                parsed = json.loads(val)
                if (t == "array" and isinstance(parsed, list)) or \
                        (t == "object" and isinstance(parsed, dict)):
                    out[key] = parsed
            elif t == "integer":
                out[key] = int(val.strip())
            elif t == "number":
                out[key] = float(val.strip())
            elif t == "boolean":
                low = val.strip().lower()
                if low in ("true", "false"):
                    out[key] = low == "true"
        except (ValueError, json.JSONDecodeError):
            pass  # leave as-is; the server's error message will guide the model
    return out


def call_mcp(full_name: str, args: dict) -> str:
    for s in _load_mcp_servers():
        prefix = f"mcp_{s['id']}_"
        if full_name.startswith(prefix):
            if _is_stdio_mcp(s) and not config.STDIO_MCP_ENABLED:
                return ("stdio MCP is disabled during containment; set "
                        "OCD_ENABLE_STDIO_MCP=1 only in a trusted local environment")
            tool = full_name[len(prefix):]
            spec = next((t for t in s.get("tools", []) if t["name"] == tool), None)
            if spec is not None:
                try:
                    coerced = coerce_args_to_schema(args or {}, spec.get("inputSchema") or {})
                    # The agent controls `coerced` (the tool call arguments) --
                    # redact known secret shapes out of it right before it's
                    # sent, so an injected prompt can't smuggle a key out
                    # through an MCP tool call. The server cfg (_resolve_cfg,
                    # carrying auth headers/env from the keychain) is NEVER
                    # touched -- only this agent-supplied payload.
                    from . import egress_redact, observability
                    redacted, redaction_count = egress_redact.redact_obj(coerced)
                    if redaction_count:
                        observability.audit({"event": "egress_redaction", "tool": "mcp",
                                             "count": redaction_count})
                    return _tag_auth_failure(mcp_registry.registry.call(_resolve_cfg(s), tool, redacted))
                except Exception as e:
                    return _tag_auth_failure(f"MCP '{s['id']}' call failed: {str(e)[:200]}")
    return f"MCP tool '{full_name}' not found."


# --------------------------------------------------------------------------- #
#  Unified tool dispatch + assembly (plugins + connectors + MCP)
# --------------------------------------------------------------------------- #
def agent_tools(enabled_plugins: list[str], enabled_connectors: list[str],
                enabled_mcp: list[str] | None = None) -> list[dict]:
    return (plugin_tools(enabled_plugins) + connector_tools(enabled_connectors)
            + mcp_tools(enabled_mcp or []))


def run_tool(name: str, args: dict) -> str:
    if name.startswith("rest_"):
        return call_connector(name[len("rest_"):], args.get("path", ""))
    if name.startswith("mcp_"):
        return call_mcp(name, args)
    return run_plugin(name, args)


# --------------------------------------------------------------------------- #
#  Web search — pluggable provider
#
#  Two backends behind one seam so the agent's research quality never depends on a
#  single scraped endpoint:
#    * "searxng" — a privacy-respecting metasearch engine with a clean JSON API,
#      free and self-hostable. The recommended option (set searxng_url in settings);
#      because it can run on localhost, its URL is trusted (not SSRF-filtered).
#    * "ddg"     — the keyless DuckDuckGo HTML endpoint, kept as a zero-config
#      fallback and used automatically when SearXNG is unset or unreachable.
# --------------------------------------------------------------------------- #
_DDG_URL = "https://html.duckduckgo.com/html/"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _clean_ddg_url(href: str) -> str:
    """DDG HTML results wrap targets in /l/?uddg=<encoded>. Unwrap to the real URL."""
    from urllib.parse import parse_qs, unquote, urlparse
    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    try:
        p = urlparse(href)
        if "duckduckgo.com" in p.netloc and p.path.startswith("/l/"):
            q = parse_qs(p.query)
            if q.get("uddg"):
                return unquote(q["uddg"][0])
    except Exception:
        pass
    return href


def _domain(url: str) -> str:
    from urllib.parse import urlparse
    try:
        net = urlparse(url).netloc
        return net[4:] if net.startswith("www.") else net
    except Exception:
        return ""


def _result_item(title: str, url: str, snippet: str) -> dict | None:
    """Normalize one hit into {title, url, snippet, domain, favicon}, or None if it
    lacks a title/url."""
    title = (title or "").strip()
    url = (url or "").strip()
    snippet = (snippet or "").strip()
    if not (title and url):
        return None
    dom = _domain(url)
    return {"title": title, "url": url, "snippet": snippet, "domain": dom,
            "favicon": (f"https://www.google.com/s2/favicons?domain={dom}&sz=64"
                        if dom else "")}


def _parse_ddg_html(html: str, n: int) -> list[dict]:
    """Extract structured results from a DuckDuckGo HTML SERP. Pure (no network) so it
    can be unit-tested against a fixture. Chunk-bounded so adversarial HTML can never
    trigger quadratic regex backtracking across the full document."""
    out: list[dict] = []
    src = html or ""
    marker = 'result__a"'
    pos = 0
    while len(out) < n:
        idx = src.find(marker, pos)
        if idx < 0:
            break
        # Bound each result window strictly so .*? never scans across the rest of the page.
        chunk = src[idx : idx + 8192]
        pos = idx + len(marker)
        m_a = re.match(r'result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', chunk, re.DOTALL)
        if not m_a:
            continue
        url = _clean_ddg_url(re.sub(r"<[^>]*>", "", m_a.group(1)).strip())
        title = re.sub(r"<[^>]*>", "", m_a.group(2)).strip()
        rest = chunk[m_a.end() :]
        m_snip = re.search(r'result__snippet"[^>]*>(.*?)</(?:a|div|span)>', rest, re.DOTALL)
        snippet = re.sub(r"<[^>]*>", "", m_snip.group(1)).strip() if m_snip else ""
        item = _result_item(title, url, snippet)
        if item:
            out.append(item)
    return out


def _parse_searxng_json(data: dict, n: int) -> list[dict]:
    """Map a SearXNG JSON response ({"results":[{title,url,content}...]}) to our shape.
    Pure (no network) for unit testing."""
    out: list[dict] = []
    for r in (data or {}).get("results", []) if isinstance(data, dict) else []:
        if not isinstance(r, dict):
            continue
        item = _result_item(r.get("title", ""), r.get("url", ""), r.get("content", ""))
        if item:
            out.append(item)
        if len(out) >= n:
            break
    return out


def _search_config() -> tuple[str, str]:
    """(provider, searxng_url) from settings, defaulting to the keyless DDG backend."""
    from . import settings
    s = settings.get_settings()
    return (s.get("search_provider") or "ddg").strip().lower(), (s.get("searxng_url") or "").strip()


def _ddg_html_results(query: str, n: int) -> list[dict]:
    try:
        from . import egress, egress_redact, observability
        # The query is agent-controlled -- redact known secret shapes before it
        # goes out, even though DDG is a fixed, trusted host (defense-in-depth
        # against prompt-injection exfil).
        query, redaction_count = egress_redact.redact_secrets(query)
        if redaction_count:
            observability.audit({"event": "egress_redaction", "tool": "web_search",
                                 "count": redaction_count})
        with egress.pinned_client(timeout=15, follow_redirects=False) as client:
            resp = client.post(_DDG_URL, data={"q": query}, headers={"User-Agent": _UA})
        return _parse_ddg_html(resp.text, n)
    except Exception:
        return []


_BING_SEARCH_URL = "https://www.bing.com/search"


def _unwrap_bing_url(href: str) -> str:
    import base64
    import html as _h
    from urllib.parse import parse_qs, urlparse

    href = _h.unescape(href or "").strip()
    if "bing.com/ck/a" in href:
        qs = parse_qs(urlparse(href).query)
        u_vals = qs.get("u") or []
        if u_vals:
            u = u_vals[0]
            if u.startswith("a1"):
                b64 = u[2:]
                b64 += "=" * (-len(b64) % 4)
                with contextlib.suppress(Exception):
                    return base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8", "replace")
    return href


def _parse_bing_html(html_src: str, n: int) -> list[dict]:
    """Extract structured organic results from Bing HTML SERP (`li.b_algo`). Pure."""
    import html as _h

    out: list[dict] = []
    seen: set[str] = set()
    for block in re.findall(
        r'<li[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>(.*?)</li>',
        html_src or "",
        re.DOTALL | re.IGNORECASE,
    ):
        m_a = re.search(
            r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        if not m_a:
            continue
        url = _unwrap_bing_url(m_a.group(1))
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        title = re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", m_a.group(2)))).strip()
        m_snip = re.search(
            r'<p[^>]*>(.*?)</p>|<div[^>]*class="[^"]*b_caption[^"]*"[^>]*>(.*?)</div>',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        snip_raw = (m_snip.group(1) or m_snip.group(2) or "") if m_snip else ""
        snippet = re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", snip_raw))).strip()[:300]
        item = _result_item(title, url, snippet)
        if item:
            seen.add(url)
            out.append(item)
            if len(out) >= n:
                break
    return out


def _parse_bing_rss(xml_src: str, n: int) -> list[dict]:
    """Extract structured results from Bing RSS (`format=rss`). Pure and chunk-bounded."""
    import html as _h

    out: list[dict] = []
    seen: set[str] = set()
    for raw_chunk in re.split(r"</item>", xml_src or "", flags=re.IGNORECASE):
        if len(out) >= n:
            break
        idx = raw_chunk.lower().find("<item")
        if idx < 0:
            continue
        item_xml = raw_chunk[idx : idx + 32768]
        m_t = re.search(r"<title[^>]*>(.*?)</title>", item_xml, re.DOTALL | re.IGNORECASE)
        m_l = re.search(r"<link[^>]*>(.*?)</link>", item_xml, re.DOTALL | re.IGNORECASE)
        if not m_t or not m_l:
            continue
        m_d = re.search(r"<description[^>]*>(.*?)</description>", item_xml, re.DOTALL | re.IGNORECASE)
        title = re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", m_t.group(1)))).strip()
        url = _unwrap_bing_url(_h.unescape(m_l.group(1)).strip())
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        desc_raw = m_d.group(1) if m_d else ""
        snippet = re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", desc_raw))).strip()[:300]
        item = _result_item(title, url, snippet)
        if item:
            seen.add(url)
            out.append(item)
    return out


def _bing_html_results(query: str, n: int) -> list[dict]:
    try:
        from . import egress, egress_redact, observability

        query, redaction_count = egress_redact.redact_secrets(query)
        if redaction_count:
            observability.audit({"event": "egress_redaction", "tool": "web_search",
                                 "count": redaction_count})
        with egress.pinned_client(timeout=15, follow_redirects=False) as client:
            resp = client.get(
                _BING_SEARCH_URL,
                params={"q": query},
                headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
            )
        return _parse_bing_html(resp.text, n)
    except Exception:
        return []


def _bing_rss_results(query: str, n: int) -> list[dict]:
    try:
        from . import egress, egress_redact, observability

        query, redaction_count = egress_redact.redact_secrets(query)
        if redaction_count:
            observability.audit({"event": "egress_redaction", "tool": "web_search",
                                 "count": redaction_count})
        with egress.pinned_client(timeout=15, follow_redirects=False) as client:
            resp = client.get(
                _BING_SEARCH_URL,
                params={"q": query, "format": "rss"},
                headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
            )
        return _parse_bing_rss(resp.text, n)
    except Exception:
        return []


def _searxng_results(query: str, n: int, base_url: str) -> list[dict]:
    """Query a SearXNG instance's JSON API. Rejects non-http(s) URLs; localhost is fine
    (a self-hosted instance is trusted, so it is deliberately NOT SSRF-filtered).

    base_url is TRUSTED CONFIG (a user setting, e.g. a loopback Option-A self-host) --
    NOT agent-controlled -- so this deliberately does NOT go through
    egress.pinned_client()/assert_public_url() (both would reject a private/loopback
    IP and break a legitimate local SearXNG). What IS agent-controlled is the search
    `query`, so redirects are disabled: a hostile/compromised SearXNG response can no
    longer turn that query into a redirect-to-internal SSRF."""
    from urllib.parse import urlparse
    base = (base_url or "").strip().rstrip("/")
    if urlparse(base).scheme not in ("http", "https"):
        return []
    try:
        from . import egress_redact, observability
        # The query is agent-controlled even though base_url is trusted config --
        # redact known secret shapes before it goes out (defense-in-depth against
        # prompt-injection exfil).
        query, redaction_count = egress_redact.redact_secrets(query)
        if redaction_count:
            observability.audit({"event": "egress_redaction", "tool": "web_search",
                                 "count": redaction_count})
        import httpx
        with httpx.Client(timeout=15, follow_redirects=False) as client:
            resp = client.get(f"{base}/search",
                              params={"q": query, "format": "json"},
                              headers={"User-Agent": _UA})
        return _parse_searxng_json(resp.json(), n)
    except Exception:
        return []


def _web_results(query: str, n: int = 5) -> list[dict]:
    """Structured web results via the configured provider, with a resilient keyless
    fallback chain (DDG HTML -> Bing HTML -> Bing RSS) whenever SearXNG is unconfigured
    or DuckDuckGo serves an HTTP 202 bot challenge."""
    query = (query or "").strip()
    if not query:
        return []
    provider, searxng_url = _search_config()
    if provider == "searxng" and searxng_url:
        results = _searxng_results(query, n, searxng_url)
        if results:
            return results
        # SearXNG down/misconfigured — degrade gracefully rather than returning nothing.
    for backend in (_ddg_html_results, _bing_html_results, _bing_rss_results):
        results = backend(query, n)
        if results:
            return results
    return []


def _format_web_block(query: str, results: list[dict]) -> str:
    from . import egress_redact
    # The no-results message reflects the query back into the tool result (and so
    # the transcript); redact any secret shape so it isn't re-exposed there. The
    # actual outbound query is redacted separately in the search backends.
    query = egress_redact.redact_secrets(query or "")[0]
    if not results:
        return "No query." if not query.strip() else \
            f"No web results for '{query}'."
    lines = [f"- {r['title']}\n  {r['snippet']}\n  {r['url']}" for r in results]
    return "Web results:\n" + "\n".join(lines)


def web_search(query: str, n: int = 5) -> str:
    """Return a compact text block of web results for the agent to read."""
    return _format_web_block(query, _web_results(query, n))


def web_search_with_sources(query: str, n: int = 5) -> tuple[str, list[dict]]:
    """Like web_search, but also returns the structured sources for the UI."""
    results = _web_results(query, n)
    return _format_web_block(query, results), results


# --------------------------------------------------------------------------- #
#  Research — parallel multi-source synthesis
# --------------------------------------------------------------------------- #
def _research_subqueries(topic: str, n: int) -> list[str]:
    """Expand a topic into n distinct search angles (LLM, heuristic fallback)."""
    try:
        client = llm.get_llm_client()
        resp = client.chat.completions.create(
            model=config.AGENT_MODEL, temperature=0.4, max_tokens=200,
            messages=[{"role": "user", "content":
                       f"Give exactly {n} distinct web-search queries (one per line, "
                       f"no numbering, no quotes) that together research this topic "
                       f"from different angles:\n{topic}"}])
        lines = [re.sub(r"^[\-\d\.\)\s•]+", "", ln).strip()
                 for ln in (resp.choices[0].message.content or "").splitlines()]
        subs = [ln for ln in lines if ln][:n]
        if subs:
            return subs
    except Exception:
        pass
    return [topic, f"{topic} statistics", f"{topic} 2025", f"{topic} overview"][:n]


def research_with_sources(topic: str, n: int = 4) -> tuple[str, list[dict]]:
    """Run n web searches (distinct angles) IN PARALLEL; return (combined text,
    deduplicated sources)."""
    import concurrent.futures
    topic = (topic or "").strip()
    if not topic:
        return "No research topic.", []
    subs = _research_subqueries(topic, n)
    texts: dict[str, str] = {}
    sources: list[dict] = []
    seen: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(subs), 5)) as ex:
        futs = {ex.submit(web_search_with_sources, sq, 4): sq for sq in subs}
        for fut in concurrent.futures.as_completed(futs):
            sq = futs[fut]
            try:
                texts[sq], srcs = fut.result()
            except Exception as e:
                texts[sq], srcs = f"(search failed: {e})", []
            for s in srcs:
                if s["url"] not in seen:
                    seen.add(s["url"])
                    sources.append(s)
    blocks = [f"# Multi-source research: {topic}",
              f"(searched {len(subs)} angles in parallel)\n"]
    for sq in subs:
        blocks.append(f"## Angle: {sq}\n{texts.get(sq, '(no results)')}\n")
    return "\n".join(blocks)[:7000], sources


def research(topic: str, n: int = 4) -> str:
    """Run n web searches (over distinct angles) IN PARALLEL and combine them."""
    return research_with_sources(topic, n)[0]


# --------------------------------------------------------------------------- #
#  Claude-equivalent built-in tools — web_fetch / code_execution / bash /
#  text_editor / memory. Implemented client-side to mirror Claude's tool
#  names, input schemas, and result strings. Sandboxed for this (Windows) host:
#  file/exec tools are jailed under _sandbox / agent_memory with timeouts +
#  output caps; the powerful ones are OFF by default (enabled in the UI).
# --------------------------------------------------------------------------- #
SANDBOX_ROOT = config.REPO_ROOT / "_sandbox"
MEMORY_ROOT = config.REPO_ROOT / "agent_memory"
_FETCH_CACHE: dict = {}
# C3: 'python' intentionally NOT allowlisted — `python -c "..."` is arbitrary code
# execution that bypasses the run_python container sandbox.
# Read-only, non-spawning utilities only. `find` is deliberately EXCLUDED: its
# -exec/-execdir/-ok/-delete/-fprintf primaries run arbitrary non-allowlisted
# programs (the command after -exec is just an argument), which turns the allowlist
# + path-jail into no containment at all. Use grep/ls for discovery instead.
_BASH_ALLOW = {"ls", "cat", "echo", "pwd", "grep", "wc", "head", "tail",
               "type", "dir", "date", "whoami", "sort", "uniq", "cut"}
# Workspace bash: the read-only base PLUS build/test runners — used ONLY when run_bash
# gets an explicit `allow` (a workspace turn). find/npx/env are deliberately EXCLUDED
# (find -delete/-exec; npx runs arbitrary packages; env fronts an interpreter) — a user
# can add them per-workspace via an `allow` rule. See the workspace-cwd-bash spec.
WORKSPACE_BASH_ALLOW = _BASH_ALLOW | {
    "pytest", "python", "python3", "node", "npm", "pnpm", "yarn",
    "go", "cargo", "make", "tsc", "ruff", "mypy", "eslint", "jest", "vitest",
    "git", "which", "tox", "poetry", "uv",
}
# Per-interpreter inline-eval flags (spaced form). Attached (-cCODE) and =-joined
# (--eval=CODE) forms are handled by _is_inline_eval_flag. deno/ruby/perl/php are
# forward-looking (not in WORKSPACE_BASH_ALLOW yet; the guard already covers them).
_EVAL_FLAGS = {
    "python": {"-c"}, "python3": {"-c"},
    "node": {"-e", "--eval", "-p", "--print"}, "deno": {"-e", "--eval", "-p", "--print"},
    "ruby": {"-e"}, "perl": {"-e"}, "php": {"-r"},
}
_INTERPRETERS = frozenset(_EVAL_FLAGS)          # keep the name other code references
_INLINE_EVAL_FLAGS = {"-c", "-e", "-p", "-r", "--eval", "--print"}  # kept for the constants test


def _is_inline_eval_flag(name: str, tok: str) -> bool:
    """True if tok is an inline-eval flag for interpreter ``name`` in ANY form:
    spaced (-c), attached (-cCODE), =-joined (--eval=CODE), or stdin ('-')."""
    flags = _EVAL_FLAGS.get(name, set())
    if tok == "-" or tok in flags:
        return True
    for f in flags:
        if f.startswith("--"):
            if tok.startswith(f + "="):
                return True
        elif len(tok) > 2 and tok.startswith(f) and tok[2] != "-":   # -cCODE / -eCODE
            return True
    return False


def _interpreter_runs_inline(parts: list) -> bool:
    """True if an interpreter token in ``parts`` runs inline code or a bare REPL rather
    than a workspace script / `-m module`. An eval flag counts only if it appears BEFORE
    any `-m` — anything after `-m <module>` belongs to that module (e.g. `python -m pytest
    -c cfg` is pytest's -c, not python's), so no per-interpreter value-option list is
    needed and value-fronted forms (`node --require x.js -e CODE`) can't hide an eval flag."""
    for i, tok in enumerate(parts):
        if tok not in _INTERPRETERS:
            continue
        rest = parts[i + 1:]
        if not rest:
            return True                         # bare REPL
        for a in rest:
            if a == "-m":
                break                           # module takes over; its flags aren't the interpreter's
            if _is_inline_eval_flag(tok, a):
                return True                     # eval flag before any -m = the interpreter's own
    return False


def _bash_arg_escapes_jail(tok: str, root: Path | None = None) -> bool:
    """Reject a bash argument that reaches outside ``root`` (default ``SANDBOX_ROOT``).

    The command loop blocks '..' and shell metacharacters, but ABSOLUTE-path arguments
    still escape (e.g. ``cat /etc/passwd``). Flags (leading '-') are fine. Anything that
    looks like an absolute POSIX path, a home-relative path, a Windows drive/UNC path, or
    that resolves outside ``root`` is rejected.
    """
    root = root if root is not None else SANDBOX_ROOT
    t = (tok or "").strip()
    if not t:
        return False
    if t.startswith("-"):
        # A --flag=value can smuggle a path in its value (git --git-dir=/etc). Inspect it.
        return _bash_arg_escapes_jail(t.partition("=")[2], root) if "=" in t else False
    if t.startswith(("/", "~", "\\")):
        return True
    if len(t) >= 2 and t[1] == ":" and t[0].isalpha():  # C:\ or C:/
        return True
    try:
        target = (root / t).resolve()
        target.relative_to(Path(root).resolve())
        return False
    except Exception:
        return True


def _ensure_dir(p: Path):
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def _cap(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[:n] + "\n…[truncated]…"


def _scrub_secrets(s: str) -> str:
    return re.sub(r"(?i)(api[_-]?key|secret|token|password|bearer)\s*[=:]\s*\S+",
                  r"\1=***", s or "")


def _iso_now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def _html_to_text(html_src: str) -> str:
    import html as _h
    # Drop non-content boilerplate wholesale (with their inner text) so the model sees
    # the article, not the chrome: scripts/styles, page head, nav/header/footer/aside,
    # forms/buttons, embedded frames, and no-JS fallbacks.
    s = re.sub(r"(?s)<!--.*?-->", " ", html_src)  # HTML comments
    s = re.sub(
        r"(?is)<(script|style|head|nav|header|footer|aside|form|button|iframe|noscript|"
        r"template|svg)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)</(p|div|h[1-6]|li|tr|section|article)>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = _h.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", s)
    return s.strip()


# ---- web_fetch (default ON, read-only, SSRF-guarded) ---- #
# (Host validation for web_fetch is now egress.assert_public_url + the pinned
# transport -- see web_fetch below. The old _blocked_host helper was removed as
# dead code once both its call sites moved onto the egress path.)


# Cap the bytes web_fetch will buffer from a single response. Prevents a huge (or
# endless, chunked) body from exhausting memory before the 24k-char text truncation.
_WEB_FETCH_MAX_BYTES = int(os.getenv("OCD_WEB_FETCH_MAX_BYTES", str(5 * 1024 * 1024)))


_HEAD_META_MAX_CHARS = 262_144
_DESC_META_KEYS = frozenset({"description", "og:description", "twitter:description"})


def _extract_html_meta(html_src: str) -> str:
    """Extract meta description / OpenGraph / JSON-LD text from <head> before it is
    stripped, so sparse SPA shells still surface any server-populated summary.

    Implemented with stdlib HTMLParser over a bounded slice rather than DOTALL regexes:
    multi-attribute regexes with `(.*?)` + `re.DOTALL` trigger catastrophic O(N^2)/O(N^3)
    backtracking inside C `_sre.c` on large Next.js/Docusaurus pages while holding the
    CPython GIL, starving uvicorn's event loop."""
    import html as _h
    from html.parser import HTMLParser

    if not html_src:
        return ""

    # Bound scanning to </head> (or the first 256 KB if </head> is absent/late so
    # JSON-LD scripts in <head> or top-of-body are captured in strictly O(N) time).
    head_slice = html_src[:_HEAD_META_MAX_CHARS]
    end_head = head_slice.lower().find("</head>")
    scan_src = head_slice[: end_head + 7] if end_head >= 0 else head_slice

    parts: list[str] = []
    seen: set[str] = set()

    def _push(raw_val: str, limit: int | None = None) -> None:
        val = re.sub(r"\s+", " ", _h.unescape(raw_val or "")).strip()
        if limit is not None:
            val = val[:limit]
        if val and val not in seen:
            seen.add(val)
            parts.append(val)

    class _HeadMetaParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self._in_ld_json = False
            self._ld_chunks: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t == "meta":
                attr_map = {(k or "").lower(): (v or "") for k, v in attrs if k}
                key = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
                if key in _DESC_META_KEYS and "content" in attr_map:
                    _push(attr_map["content"])
            elif t == "script":
                attr_map = {(k or "").lower(): (v or "") for k, v in attrs if k}
                stype = attr_map.get("type", "").split(";", 1)[0].strip().lower()
                if stype == "application/ld+json":
                    self._in_ld_json = True
                    self._ld_chunks = []

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() == "meta":
                self.handle_starttag(tag, attrs)

        def handle_data(self, data: str) -> None:
            if self._in_ld_json:
                self._ld_chunks.append(data)

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() == "script" and self._in_ld_json:
                self._in_ld_json = False
                raw_json = "".join(self._ld_chunks).strip()
                self._ld_chunks = []
                if not raw_json:
                    return
                with contextlib.suppress(Exception):
                    obj = json.loads(raw_json)
                    items = obj if isinstance(obj, list) else [obj]
                    for it in items:
                        if isinstance(it, dict):
                            for key in ("description", "articleBody", "text"):
                                v = it.get(key)
                                if isinstance(v, str):
                                    _push(v, limit=4000)

    parser = _HeadMetaParser()
    with contextlib.suppress(Exception):
        parser.feed(scan_src)
        parser.close()
    return "\n\n".join(parts)


def _needs_js_render(html_src: str, body_text: str, ctype: str = "text/html") -> bool:
    """True when an HTML response looks like an unrendered client-side SPA shell
    (e.g. React/Vite/Next/Kaggle shell with <280 chars of visible body text + scripts)."""
    if "html" not in (ctype or "").lower():
        return False
    if len((body_text or "").strip()) >= 280:
        return False
    low = (html_src or "").lower()
    if "<script" not in low:
        return False
    spa_markers = (
        "src=",
        'type="module"',
        "id=\"root\"",
        "id='root'",
        "id=\"app\"",
        "id='app'",
        "id=\"__next\"",
        "site-container",
        "enable javascript",
        "<noscript",
    )
    return any(tok in low for tok in spa_markers)


def _find_headless_chromium() -> str | None:
    """Locate a local Chromium-family binary across macOS, Linux, and Windows."""
    import shutil
    import sys

    override = (os.getenv("OCD_HEADLESS_BROWSER") or "").strip()
    if override:
        if override.lower() in ("0", "off", "false", "none"):
            return None
        if os.path.isfile(override):
            return override
    candidates: list[str] = []
    if sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ])
    elif sys.platform == "win32":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.getenv(env_key)
            if base:
                candidates.extend([
                    os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                    os.path.join(base, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                ])
    for cmd in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge", "brave-browser"):
        found = shutil.which(cmd)
        if found:
            candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


class _EgressGuardProxy:
    """Ephemeral localhost HTTP + CONNECT proxy enforcing `egress.assert_public_url`
    and connect-time DNS pinning (`egress._resolve_ips`) on EVERY request made by
    headless Chromium (including JS subresources, WebSockets, and redirects).

    Paired with Chromium's `--proxy-server=http://127.0.0.1:<port>` and
    `--proxy-bypass-list=<-loopback>`, Chromium cannot directly dial `127.0.0.1`,
    `localhost`, `169.254.169.254`, RFC1918 networks, or non-allowlisted ports."""

    def __init__(self) -> None:
        import socket
        import threading

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self.port: int = self._srv.getsockname()[1]
        self._closed = False
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def __enter__(self) -> _EgressGuardProxy:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._closed = True
        with contextlib.suppress(Exception):
            self._srv.close()

    def _accept_loop(self) -> None:
        import threading

        while not self._closed:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    @staticmethod
    def _pipe(src, dst) -> None:
        try:
            while True:
                data = src.recv(32768)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(Exception):
                dst.shutdown(1)

    def _handle_client(self, client_sock) -> None:
        import socket
        import threading
        from urllib.parse import urlsplit

        from . import egress

        upstream = None
        try:
            client_sock.settimeout(10.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = client_sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            first_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            parts = first_line.split(" ")
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host_port = target
                if host_port.startswith("["):
                    h_end = host_port.find("]")
                    host = host_port[1:h_end]
                    port_str = host_port[h_end + 2:] if len(host_port) > h_end + 2 else "443"
                elif ":" in host_port:
                    host, port_str = host_port.rsplit(":", 1)
                else:
                    host, port_str = host_port, "443"
                port = int(port_str)
                egress.assert_public_url(f"https://{host}:{port}/")
                ips = egress._resolve_ips(host, port)
                upstream = socket.create_connection((ips[0], port), timeout=10.0)
                client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
                t1 = threading.Thread(target=self._pipe, args=(client_sock, upstream), daemon=True)
                t2 = threading.Thread(target=self._pipe, args=(upstream, client_sock), daemon=True)
                t1.start()
                t2.start()
                t1.join(timeout=15.0)
                t2.join(timeout=15.0)
            else:
                sp = urlsplit(target)
                if sp.scheme.lower() != "http" or not sp.hostname:
                    client_sock.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                    return
                host = sp.hostname
                port = sp.port or 80
                egress.assert_public_url(target)
                ips = egress._resolve_ips(host, port)
                path_q = (sp.path or "/") + (f"?{sp.query}" if sp.query else "")
                hdr_lines = head.split(b"\r\n")[1:]
                rebuilt = [f"{method} {path_q} HTTP/1.1".encode("latin-1")]
                for hl in hdr_lines:
                    low_h = hl.lower()
                    if low_h.startswith((b"proxy-connection:", b"proxy-authorization:")):
                        continue
                    rebuilt.append(hl)
                rebuilt.append(b"Connection: close\r\n\r\n")
                upstream = socket.create_connection((ips[0], port), timeout=10.0)
                upstream.sendall(b"\r\n".join(rebuilt) + rest)
                self._pipe(upstream, client_sock)
        except Exception:
            with contextlib.suppress(Exception):
                client_sock.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        finally:
            with contextlib.suppress(Exception):
                client_sock.close()
            if upstream is not None:
                with contextlib.suppress(Exception):
                    upstream.close()


def _render_js_dom_safe(url: str, timeout_sec: float = 16.0) -> str:
    """Render a JS-heavy SPA URL using a local headless Chromium browser jailed behind
    `_EgressGuardProxy` and reaped via its own process group so no helpers leak."""
    import signal
    import subprocess
    import sys
    import tempfile

    from . import egress

    egress.assert_public_url(url)
    browser = _find_headless_chromium()
    if not browser:
        return ""
    with tempfile.TemporaryDirectory(prefix="vw-headless-") as profile_dir, _EgressGuardProxy() as proxy:
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--use-mock-keychain",
            "--password-store=basic",
            "--block-new-web-contents",
            "--blink-settings=imagesEnabled=false",
            f"--user-data-dir={profile_dir}",
            f"--proxy-server=http://127.0.0.1:{proxy.port}",
            "--proxy-bypass-list=<-loopback>",
            "--virtual-time-budget=5500",
            "--dump-dom",
            url,
        ]
        popen_kw: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if sys.platform == "win32":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kw)
        try:
            stdout, _ = proc.communicate(timeout=timeout_sec)
            return stdout or ""
        except subprocess.TimeoutExpired:
            return ""
        finally:
            if sys.platform != "win32":
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=2)


def web_fetch(url: str, approved_hosts: set[str] | None = None) -> tuple[str, list[dict]]:
    """Fetch one URL → (cleaned text for the model, source card list). http/https
    only, private/internal hosts blocked, HTML/text/JSON only.

    Redirects are followed MANUALLY so every hop is re-validated against
    egress.assert_public_url BEFORE connecting (closing the redirect-to-internal
    SSRF), AND the client itself is DNS-pinned (egress.pinned_client) so a
    rebinding resolver can't swing the socket to a private/metadata address
    between that validation and the actual connect. The body is streamed under a
    byte cap instead of being fully buffered.

    assert_public_url also enforces the configured domain policy and the 80/443
    port allowlist (OCD_EGRESS_ALLOW_PORTS) -- an intentional tightening versus the
    old _blocked_host-only check: an agent-supplied https://host:8443/... URL is
    now refused.

    `approved_hosts` closes the redirect side of first-contact DOMAIN approval
    (egress_policy): the agent loop gates the INITIAL host, then passes the
    project's approved-host snapshot here so a redirect to a host NOT in that set
    is refused (the agent must re-issue web_fetch on it, which re-gates). Called
    with `approved_hosts=None` (direct / non-agent callers) redirect-approval is
    off; SSRF re-validation and DNS pinning still apply on every hop regardless."""
    import time as _t
    from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

    from . import egress, egress_redact, observability
    url = (url or "").strip()
    if not url:
        return "web_fetch_tool_error: invalid_input", []
    if len(url) > 250:
        return "web_fetch_tool_error: url_too_long", []
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return "web_fetch_tool_error: invalid_input", []
    # Defense-in-depth against prompt-injection exfil: the agent controls this
    # URL (and thus its query string), so strip any recognizable secret shape
    # out of the query BEFORE anything validates, audits, or dials it -- so even
    # the blocked-host audit below can't record a secret. Only the INITIAL
    # agent-supplied URL is redacted here; redirect hops (re-validated per-hop
    # below) come from the remote server's response, not the agent.
    sp = urlsplit(url)
    red_query, redaction_count = egress_redact.redact_secrets(sp.query)
    if redaction_count:
        url = urlunsplit((sp.scheme, sp.netloc, sp.path, red_query, sp.fragment))
        observability.audit({"event": "egress_redaction", "tool": "web_fetch",
                             "count": redaction_count})

    try:
        egress.assert_public_url(url)
    except egress.EgressUnavailable:
        return "web_fetch_tool_error: url_not_accessible (dns lookup failed)", []
    except egress.EgressBlocked:
        observability.audit({"event": "egress_blocked", "tool": "web_fetch", "url": url})
        return "web_fetch_tool_error: url_not_allowed (private/internal host blocked)", []

    cached = _FETCH_CACHE.get(url)
    if cached and (_t.time() - cached[0] < 900):
        return cached[1], cached[2]
    try:
        body = b""
        ctype = ""
        with egress.pinned_client(timeout=15, follow_redirects=False) as client:
            cur = url
            hop = 0
            for _ in range(5):
                pp = urlparse(cur)
                if pp.scheme not in ("http", "https") or not pp.netloc:
                    return "web_fetch_tool_error: invalid_input", []
                egress.assert_public_url(cur)  # re-validated every hop; raises -> caught below
                # Redirect hops (hop>0) must ALSO target an approved host -- the
                # first-contact gate only OK'd the original host. Refuse an
                # unapproved cross-host redirect instead of following it silently;
                # the agent can re-issue web_fetch on it to get it gated. SSRF is
                # checked first (above), so a private-IP redirect still reads as
                # url_not_allowed, not this.
                if approved_hosts is not None and hop > 0:
                    hop_host = (pp.hostname or "").lower().rstrip(".")
                    if hop_host not in approved_hosts:
                        return (f"web_fetch_tool_error: redirect_to_unapproved_host "
                                f"({hop_host}) -- the page redirected to {cur} . Call "
                                f"web_fetch on that URL to review and approve reaching "
                                f"{hop_host}.", [])
                with client.stream("GET", cur, headers={"User-Agent": _UA}) as r:
                    loc = r.headers.get("location")
                    if r.status_code in (301, 302, 303, 307, 308) and loc:
                        cur = urljoin(cur, loc)  # re-validated at the top of the next loop
                        hop += 1
                        continue
                    ctype = (r.headers.get("content-type") or "").lower()
                    if not any(c in ctype for c in ("text/html", "text/plain", "application/json",
                                                    "application/xml", "text/xml")):
                        return f"web_fetch_tool_error: unsupported_content_type ({ctype or 'unknown'})", []
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) >= _WEB_FETCH_MAX_BYTES:
                            break
                    break
            else:
                return "web_fetch_tool_error: too_many_redirects", []
    except egress.EgressUnavailable:
        # DNS lookup failed at connect time (transient / genuinely unreachable),
        # not a policy decision -- report it as unreachable so the agent can tell
        # "couldn't reach it" from "forbidden".
        return "web_fetch_tool_error: url_not_accessible (dns lookup failed)", []
    except egress.EgressBlocked:
        # A redirect hop rejected by assert_public_url, or a rebind caught by the
        # pinned transport's own connect-time resolution -> a real policy block.
        observability.audit({"event": "egress_blocked", "tool": "web_fetch", "url": url})
        return "web_fetch_tool_error: url_not_allowed (private/internal host blocked)", []
    except Exception as e:
        return f"web_fetch_tool_error: url_not_accessible ({str(e)[:120]})", []
    html = body.decode("utf-8", "replace")
    final_url = cur if "cur" in locals() else url
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip()[:200]
    meta_text = _extract_html_meta(html) if "html" in ctype else ""
    text = _html_to_text(html)
    if _needs_js_render(html, text, ctype):
        with contextlib.suppress(Exception):
            rendered_dom = _render_js_dom_safe(final_url)
            if rendered_dom:
                rendered_text = _html_to_text(rendered_dom)
                if len(rendered_text) > len(text):
                    text = rendered_text
                if not title:
                    m2 = re.search(r"<title[^>]*>(.*?)</title>", rendered_dom, re.IGNORECASE | re.DOTALL)
                    if m2:
                        title = re.sub(r"\s+", " ", m2.group(1)).strip()[:200]
    if meta_text and meta_text not in text:
        text = f"{meta_text}\n\n{text}".strip() if text else meta_text
    text = text[:24000]
    out = f"Fetched {url}\nTitle: {title}\nRetrieved: {_iso_now()}\n\n{text}"
    dom = _domain(url)
    src = [{"title": title or dom, "url": url, "snippet": text[:200].strip(),
            "domain": dom,
            "favicon": (f"https://www.google.com/s2/favicons?domain={dom}&sz=64"
                        if dom else "")}]
    _FETCH_CACHE[url] = (_t.time(), out, src)
    return out, src


# --------------------------------------------------------------------------- #
#  code_execution — real, streaming, file-producing Python execution.
#
#  Runs in the PERSISTENT per-project workspace (SANDBOX_ROOT/<project>) so files the
#  script writes (a CSV, a chart PNG…) survive the call and can be surfaced to the user
#  and browsed in the Code tab. Two engines behind the `code_execution` setting:
#    * "docker" — an isolated container (network off, memory/CPU/pids capped). Preferred.
#    * "local"  — a jailed subprocess on this device (cwd = workspace, scrubbed env,
#                 POSIX resource limits, timeout). Used when Docker is absent so the
#                 feature works out of the box; less isolation than a container.
#  "auto" picks docker-if-present else local; "off" disables it. Output streams line by
#  line via an on_output(stream, text) callback so the UI can show the run live. Every
#  run is still gated by the HITL approval prompt on interactive turns.
# --------------------------------------------------------------------------- #
_EXEC_TIMEOUT_SEC = 60
_EXEC_OUTPUT_CAP = 24_000        # max chars of combined stdout+stderr kept/streamed
_EXEC_FILE_TEXT_CAP = 400_000    # max bytes of a produced text file inlined as an artifact
_EXEC_MAX_FILES = 20
# Produced text files we can show inline as an artifact -> artifact kind. Anything else
# (images, xlsx, pdf, zip…) is surfaced as a download only.
_TEXT_FILE_KIND = {
    ".csv": "csv", ".tsv": "csv", ".json": "code", ".md": "markdown", ".markdown": "markdown",
    ".txt": "text", ".log": "text", ".py": "code", ".js": "code", ".ts": "code",
    ".html": "html", ".svg": "svg", ".xml": "code", ".yaml": "code", ".yml": "code",
    ".sql": "code", ".sh": "code",
}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _code_execution_mode() -> str:
    from . import settings
    m = (settings.get_settings().get("code_execution") or "docker").strip().lower()
    return m if m in config.CODE_EXECUTION_MODES else "docker"


def safe_project(project: str | None) -> str:
    """Reduce a project id to a single safe path segment (slug chars only). Blocks the
    ``project=../../etc`` traversal that would otherwise let a workspace root escape
    SANDBOX_ROOT (the code tree/file/download routes all resolve paths under it)."""
    slug = re.sub(r"[^A-Za-z0-9_-]", "", project or "")
    return slug or config.GENERAL_ID


def _sync_project_knowledge(project: str | None, root: Path) -> None:
    """Mirror the project's uploaded knowledge files into the exec workspace under
    knowledge/ so code can work on the ACTUAL uploads ("modify this CSV") — RAG
    passages can answer questions about a file but cannot transform it. Copies are
    stat-compared (no-op when nothing changed, refreshed on re-upload); the mirror
    is created BEFORE the produced-files snapshot, so pristine uploads are never
    reported back as outputs, and the originals in projects/<id>/knowledge stay
    untouched whatever the code does to its copies."""
    if not project:
        return
    # Real files to copy into the sandbox — the canonical dir for the local backend,
    # a per-node cache (populated from the bucket) for the S3 backend.
    src = knowledge.project_knowledge_dir(project)
    if not src.is_dir():
        return
    dst = root / "knowledge"
    _ensure_dir(dst)
    for f in src.iterdir():
        if not f.is_file():
            continue
        target = dst / f.name
        try:
            st = f.stat()
            dt = target.stat() if target.exists() else None
            if dt is None or dt.st_size != st.st_size or dt.st_mtime < st.st_mtime:
                shutil.copy2(f, target)
        except OSError:
            continue  # an unreadable file must not break code execution


def _exec_workdir(project: str | None) -> Path:
    root = SANDBOX_ROOT / safe_project(project)
    _ensure_dir(root)
    _sync_project_knowledge(project, root)
    return root


def _within(root: Path, p: Path) -> bool:
    """Whether ``p`` really resolves to somewhere inside ``root`` (blocks a symlink the
    sandboxed code plants to a host file being read/surfaced)."""
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _snapshot(root: Path) -> dict:
    """Map every REAL file under ``root`` to (mtime_ns, size) so a post-run diff finds the
    files a script created or modified. Symlinks are skipped (a sandboxed script must not
    exfiltrate a host file by symlinking it in) and the private ``.exec`` scratch dir is
    ignored."""
    snap: dict = {}
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if ".exec" in rel.parts or p.is_symlink() or not p.is_file():
            continue
        if not _within(root, p):
            continue
        try:
            st = p.stat()
            snap[p] = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
    return snap


def _classify_produced(p: Path, root: Path) -> dict:
    ext = p.suffix.lower()
    text_kind = _TEXT_FILE_KIND.get(ext)
    is_image = ext in _IMAGE_EXTS
    info = {"path": p.relative_to(root).as_posix(), "size": p.stat().st_size,
            "kind": text_kind or ("image" if is_image else "binary")}
    if text_kind and info["size"] <= _EXEC_FILE_TEXT_CAP:
        try:
            info["text"] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return info


def _produced_files(before: dict, root: Path) -> list[dict]:
    """Files that are new or changed since ``before`` (sorted, capped)."""
    out: list[dict] = []
    for p in sorted(_snapshot(root), key=lambda x: x.as_posix()):
        try:
            st = p.stat()
        except OSError:
            continue
        if before.get(p) != (st.st_mtime_ns, st.st_size):
            try:
                out.append(_classify_produced(p, root))
            except OSError:
                continue
        if len(out) >= _EXEC_MAX_FILES:
            break
    return out


def _scrubbed_env(workdir: Path) -> dict:
    """A minimal, secret-free environment for a local run: keep only PATH/locale/temp,
    drop every API key and PYTHON* override, and point HOME at the workspace."""
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "LANG", "LC_ALL", "TZ")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["HOME"] = str(workdir)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["MPLBACKEND"] = "Agg"  # headless matplotlib (charts render to files, not a window)
    return env


def _posix_limits():  # pragma: no cover - runs only in the child process before exec
    """Best-effort resource limits for a local child (POSIX). Each cap is applied
    independently so one unsupported limit doesn't abort the run."""
    import os as _os
    import resource
    _os.setsid()  # own process group, so a timeout can kill the whole tree
    for res, soft in ((resource.RLIMIT_CPU, _EXEC_TIMEOUT_SEC + 5),
                      (resource.RLIMIT_FSIZE, 256 * 1024 * 1024),
                      (resource.RLIMIT_AS, 4 * 1024 * 1024 * 1024),  # cap memory so a run can't OOM the host
                      (resource.RLIMIT_CORE, 0)):
        try:
            resource.setrlimit(res, (soft, soft))
        except Exception:
            pass


def _isolation_popen_extra(local: bool) -> dict:
    """Popen kwargs that put the child in its OWN session/process group so a timeout can
    kill just the run's tree — never the backend's. Local also installs resource limits
    via preexec_fn (which calls setsid); Docker uses start_new_session for the CLI child."""
    import sys
    if sys.platform == "win32":
        import subprocess
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"preexec_fn": _posix_limits} if local else {"start_new_session": True}


def _kill_proc(proc, own_group: bool):
    """Kill a timed-out run. Only killpg the child's process GROUP when we started it in
    its own session (``own_group``) — otherwise the child shares the backend's group and
    killpg would SIGKILL the server itself. Falls back to killing just the process."""
    import signal
    import sys
    if own_group and sys.platform != "win32":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _stream_subprocess(cmd, cwd, env, on_output, timeout, stdin_data=None,
                       popen_extra=None):
    """Run ``cmd`` streaming stdout/stderr line-by-line to ``on_output(stream, text)``.
    Returns (return_code, stdout, stderr, timed_out). Output is capped at
    ``_EXEC_OUTPUT_CAP`` combined chars. The child is always started in its own session
    (``popen_extra``) so a timeout kill can't reach the backend."""
    import subprocess
    import threading
    # errors="replace": the child may print bytes that aren't valid in the host locale;
    # decode leniently so the reader threads never die mid-stream.
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env, text=True, bufsize=1, encoding="utf-8", errors="replace",
        stdin=(subprocess.PIPE if stdin_data is not None else None),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **(popen_extra or {}))
    own_group = bool(popen_extra) and ("preexec_fn" in popen_extra or "start_new_session" in popen_extra)
    captured: dict = {"stdout": [], "stderr": []}
    total = {"n": 0}
    lock = threading.Lock()

    def _reader(name, pipe):
        try:
            for line in iter(pipe.readline, ""):
                with lock:
                    remaining = _EXEC_OUTPUT_CAP - total["n"]
                    if remaining <= 0:
                        continue  # keep draining (so the child doesn't block) but discard
                    piece = line[:remaining]  # cap mid-line so one huge print can't overflow
                    total["n"] += len(piece)
                    captured[name].append(piece)
                    cb = on_output
                if cb:
                    try:
                        cb(name, piece)
                    except Exception:
                        pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    threads = [threading.Thread(target=_reader, args=(n, p), daemon=True)
               for n, p in (("stdout", proc.stdout), ("stderr", proc.stderr))]
    for t in threads:
        t.start()
    if stdin_data is not None:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except Exception:
            pass
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_proc(proc, own_group)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    for t in threads:
        t.join(timeout=2)
    out = "".join(captured["stdout"])
    err = "".join(captured["stderr"])
    if total["n"] >= _EXEC_OUTPUT_CAP:
        err += "\n…[output truncated]…"
    return (proc.returncode if proc.returncode is not None else -1), out, err, timed_out


# P1-10: which image the docker engine runs. CODE_EXEC_IMAGE env wins; otherwise a
# locally built `ocd-sandbox:latest` (backend/sandbox/Dockerfile — pandas, matplotlib,
# openpyxl, python-docx, python-pptx, reportlab preinstalled, so "make me an xlsx"
# actually works offline) is preferred when present; else the stock slim image. The
# local-image probe runs once per process.
_SANDBOX_IMAGE_CACHE: dict = {"name": None}


def _sandbox_image() -> str:
    env = os.getenv("CODE_EXEC_IMAGE", "").strip()
    if env:
        return env
    if _SANDBOX_IMAGE_CACHE["name"] is None:
        import subprocess
        try:
            r = subprocess.run(["docker", "image", "inspect", "ocd-sandbox:latest"],
                               capture_output=True, timeout=10)
            _SANDBOX_IMAGE_CACHE["name"] = ("ocd-sandbox:latest" if r.returncode == 0
                                            else "python:3.11-slim")
        except Exception:  # noqa: BLE001 - no docker CLI etc.; the run will error anyway
            _SANDBOX_IMAGE_CACHE["name"] = "python:3.11-slim"
    return _SANDBOX_IMAGE_CACHE["name"]


def _run_docker(code: str, workdir: Path, on_output) -> tuple:
    cmd = ["docker", "run", "--rm", "-i", "--network", "none", "--memory", "512m",
           "--pids-limit", "128", "--cpus", "1", "-v", f"{workdir}:/w:rw", "-w", "/w",
           _sandbox_image(), "python", "-I", "-u", "-"]
    # Own session for the `docker run` CLI child so a timeout kill can't reach the backend.
    return _stream_subprocess(cmd, workdir, None, on_output, _EXEC_TIMEOUT_SEC,
                              stdin_data=code or "",
                              popen_extra=_isolation_popen_extra(local=False))


def _run_local(code: str, workdir: Path, on_output) -> tuple:
    import sys
    import tempfile
    scratch = workdir / ".exec"
    _ensure_dir(scratch)
    fd, script = tempfile.mkstemp(suffix=".py", dir=str(scratch))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(code or "")
        # -I isolated (ignore env/user site), -B no .pyc, -u unbuffered for live streaming.
        cmd = [sys.executable, "-I", "-B", "-u", script]
        return _stream_subprocess(cmd, workdir, _scrubbed_env(workdir), on_output,
                                  _EXEC_TIMEOUT_SEC,
                                  popen_extra=_isolation_popen_extra(local=True))
    finally:
        try:
            os.unlink(script)
        except OSError:
            pass


def execute_code(code: str, project: str | None = None, on_output=None) -> dict:
    """Execute Python for the `code_execution` tool. Runs in the project workspace so
    produced files persist. Returns a structured result:
    ``{ok, return_code, engine, stdout, stderr, timed_out, files:[{path,size,kind,text?}]}``.
    ``on_output(stream, text)`` streams output live. Never raises."""
    mode = _code_execution_mode()
    if mode == "off":
        return {"ok": False, "return_code": 126, "engine": "off", "stdout": "",
                "stderr": "Code execution is turned off in Settings.",
                "files": [], "timed_out": False}
    import shutil
    has_docker = bool(shutil.which("docker"))
    if mode in ("docker", "auto") and has_docker:
        engine = "docker"
    elif mode in ("local", "auto"):
        # Host execution is a separate capability from the UI mode: selecting local/auto
        # cannot bypass the containment default. OCD_NO_HOST_EXEC remains a legacy hard
        # deny even when the positive opt-in is present.
        hard_disabled = os.getenv(
            "OCD_NO_HOST_EXEC", "").strip().lower() in ("1", "true", "yes")
        if not config.HOST_EXECUTION_ENABLED or hard_disabled:
            return {"ok": False, "return_code": 126, "engine": "host-disabled", "stdout": "",
                    "stderr": ("Host code execution is disabled. Install Docker for "
                               "sandboxed execution, or explicitly set OCD_ALLOW_HOST_EXEC=1 "
                               "only in a trusted local environment."),
                    "files": [], "timed_out": False}
        engine = "local"
    else:  # mode == "docker" and no docker available
        return {"ok": False, "return_code": 126, "engine": "docker-missing", "stdout": "",
                "stderr": ("Docker is required for 'docker' execution mode but was not found. "
                           "Install Docker Desktop, or set code execution to 'auto'/'local' "
                           "in Settings."),
                "files": [], "timed_out": False}
    root = _exec_workdir(project)
    before = _snapshot(root)
    runner = _run_docker if engine == "docker" else _run_local
    try:
        rc, out, err, timed = runner(code, root, on_output)
    except FileNotFoundError as e:
        return {"ok": False, "return_code": 127, "engine": engine, "stdout": "",
                "stderr": f"Execution engine unavailable: {str(e)[:200]}",
                "files": [], "timed_out": False}
    except Exception as e:  # noqa: BLE001 - surface any launch failure as a clean result
        return {"ok": False, "return_code": 1, "engine": engine, "stdout": "",
                "stderr": str(e)[:300], "files": [], "timed_out": False}
    files = _produced_files(before, root)
    return {"ok": (rc == 0 and not timed), "return_code": rc, "engine": engine,
            "stdout": out, "stderr": err, "files": files, "timed_out": timed}


def format_execution_result(res: dict) -> str:
    """Render an execute_code result as the text the model reads back (return code,
    captured output, and the list of files produced so it can reference them)."""
    if res["engine"] in ("off", "docker-missing"):
        return res["stderr"]
    lines = [f"return_code: {res['return_code']} (engine: {res['engine']})"]
    if res.get("timed_out"):
        lines.append(f"TIMED OUT after {_EXEC_TIMEOUT_SEC}s.")
    lines.append("--- stdout ---\n" + _cap(res.get("stdout", ""), 16000))
    if res.get("stderr"):
        lines.append("--- stderr ---\n" + _cap(res.get("stderr", ""), 8000))
    if res.get("files"):
        listing = "\n".join(f"- {f['path']} ({f['kind']}, {f['size']} bytes)"
                            for f in res["files"])
        lines.append("--- files produced (saved in the workspace, shown to the user) ---\n"
                     + listing)
    return "\n".join(lines)


def run_python(code: str) -> str:
    """Back-compat string wrapper around execute_code: runs in the general workspace and
    returns the formatted return_code/stdout/stderr text (no streaming, no file list)."""
    return format_execution_result(execute_code(code, None))


_SECRET_ENV_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|_KEY$|API[_-]?KEY|OCD_API"
    r"|_URL$|_URI$|_DSN$|_CONNECTION|AWS_|AZURE_|GCP_|GOOGLE_APPLICATION)", re.I)


def _sanitized_child_env() -> dict:
    """The backend env minus secret-shaped variable NAMES (OCD_API_TOKEN, *_KEY,
    *_TOKEN, *_SECRET, provider keys) — so a workspace script can't read them."""
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV_RE.search(k)}


# ---- bash (default OFF, allowlisted + cwd-jailed) ---- #
def run_bash(command: str, restart: bool = False, *,
             root: Path | None = None, allow: set | None = None,
             timeout: int | None = None) -> str:
    import shlex
    import subprocess
    active_root = Path(root) if root is not None else SANDBOX_ROOT
    active_allow = allow if allow is not None else _BASH_ALLOW
    active_timeout = timeout if timeout is not None else 30
    if root is not None:
        if not active_root.is_dir():
            return f"Rejected: workspace root is not a directory: {active_root}"
    else:
        _ensure_dir(active_root)   # SANDBOX_ROOT is create-on-demand (scratch dir)
    if restart:
        return "Bash session restarted."
    command = (command or "").strip()
    if not command:
        return "Rejected: empty command."
    if any(tok in command for tok in ("&&", "||", "|", ";", "&", ">", "<", "`",
                                      "$(", "${", "..", "\n")):
        return ("Rejected: pipes, redirects, chaining, and path traversal are not "
                "allowed. Run one simple allowlisted command.")
    try:
        parts = shlex.split(command)
    except Exception:
        return "Rejected: could not parse command."
    if not parts or parts[0] not in active_allow:
        return (f"Rejected: '{parts[0] if parts else ''}' is not allowlisted. Allowed: "
                + ", ".join(sorted(active_allow)))
    # Interpreters must run a workspace FILE — never inline code the model wrote
    # (-c/-e/-p/--eval/--print/stdin) and never a bare REPL. Per-interpreter, position-
    # aware scan (handles attached -cCODE, =-joined --eval=CODE, and a front like
    # `uv run python -c`) without misreading a downstream tool's own -c (python -m
    # pytest -c cfg). Unreachable in non-workspace mode (interpreters aren't in
    # _BASH_ALLOW), so it's safe to apply unconditionally.
    if _interpreter_runs_inline(parts):
        return ("Rejected: an interpreter must run a workspace file, not inline code "
                "(-c/-e/-p/--eval/--print/stdin) or an interactive REPL. Run e.g. "
                "`python script.py`.")
    # No argument may point outside the active root (blocks `cat /etc/passwd` etc.).
    escaping = next((a for a in parts[1:] if _bash_arg_escapes_jail(a, active_root)), None)
    if escaping is not None:
        return ("Rejected: argument outside the workspace is not allowed "
                f"('{escaping}'). Only paths inside the working directory are permitted.")
    try:
        proc = subprocess.run(parts, cwd=str(active_root), capture_output=True,
                              text=True, timeout=active_timeout, shell=False,
                              env=_sanitized_child_env() if root is not None else None)
        out = (proc.stdout or "") + (proc.stderr or "")
        return _scrub_secrets(_cap(out, 16000)) or "(no output)"
    except subprocess.TimeoutExpired:
        return f"Timed out after {active_timeout}s."
    except FileNotFoundError:
        return f"Rejected: '{parts[0]}' is not available on this system."
    except Exception as e:
        return f"Error: {str(e)[:200]}"


# ---- shared path jail for text_editor / memory ---- #
def _jail_path(root: Path, path: str) -> Path | None:
    _ensure_dir(root)
    raw = (path or "").strip().replace("\\", "/").lstrip("/")
    for prefix in ("memories/", "workspace/"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    if raw in ("memories", "workspace"):
        raw = ""
    try:
        target = (root / raw).resolve()
        target.relative_to(root.resolve())
        return target
    except Exception:
        return None


# ---- text_editor (str_replace_based_edit_tool; default OFF, workspace-jailed) ---- #
def text_editor(args: dict, root: Path) -> str:
    cmd = args.get("command", "")
    target = _jail_path(root, args.get("path", ""))
    if target is None:
        return "Error: path is outside the workspace."
    if cmd == "view":
        if target.is_dir():
            items = sorted((p.name + ("/" if p.is_dir() else ""))
                           for p in target.iterdir())
            return (f"Directory {args.get('path')}:\n" + "\n".join(items)
                    if items else "(empty directory)")
        if not target.exists():
            return "Error: File not found"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start, end = 1, len(lines)
        vr = args.get("view_range")
        if isinstance(vr, list) and len(vr) == 2:
            start = max(1, int(vr[0]))
            end = len(lines) if vr[1] in (-1, None) else int(vr[1])
        body = "\n".join(f"{i}: {lines[i-1]}"
                         for i in range(start, min(end, len(lines)) + 1))
        return body[:24000] or "(empty file)"
    if cmd == "create":
        _ensure_dir(target.parent)
        target.write_text(args.get("file_text", "") or "", encoding="utf-8")
        return f"File created successfully at: {args.get('path')}"
    if cmd == "str_replace":
        if not target.exists():
            return "Error: File not found"
        content = target.read_text(encoding="utf-8", errors="replace")
        old = args.get("old_str", "") or ""
        n = content.count(old) if old else 0
        if n == 0:
            return "Error: No match found for replacement."
        if n > 1:
            return f"Error: Found {n} matches for old_str; it must be unique."
        target.write_text(content.replace(old, args.get("new_str", "") or "", 1),
                          encoding="utf-8")
        return "Successfully replaced text at exactly one location."
    if cmd == "insert":
        if not target.exists():
            return "Error: File not found"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        idx = max(0, min(int(args.get("insert_line", 0) or 0), len(lines)))
        ins = args.get("insert_text", args.get("new_str", "")) or ""
        lines[idx:idx] = ins.splitlines() or [ins]
        target.write_text("\n".join(lines), encoding="utf-8")
        return f"The file {args.get('path')} has been edited."
    return f"Error: unknown command '{cmd}'."


# ---- memory (persistent /memories; default OFF, path-jailed) ---- #
def memory_tool(args: dict, root: Path) -> str:
    cmd = args.get("command", "")
    _ensure_dir(root)
    miss = "The path {} does not exist. Please provide a valid path."
    if cmd == "rename":
        src = _jail_path(root, args.get("old_path", ""))
        dst = _jail_path(root, args.get("new_path", ""))
        if src is None or dst is None or not src.exists():
            return miss.format(args.get("old_path"))
        _ensure_dir(dst.parent)
        src.rename(dst)
        return f"Successfully renamed {args.get('old_path')} to {args.get('new_path')}"
    target = _jail_path(root, args.get("path", ""))
    if target is None:
        return "Error: path is outside /memories."
    if cmd == "view":
        path = (args.get("path") or "/memories")
        if target.is_dir() or path.rstrip("/") in ("", "/memories"):
            base = target if target.exists() and target.is_dir() else root
            rows = [f"{p.stat().st_size}\t/memories/{p.relative_to(root).as_posix()}"
                    for p in sorted(base.rglob("*")) if p.is_file()]
            listing = "\n".join(rows) if rows else "(no memory files yet)"
            return (f"Here're the files and directories up to 2 levels deep in "
                    f"{path}:\n{listing}")
        if not target.exists():
            return miss.format(args.get("path"))
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        body = "\n".join(f"{i:>6}\t{lines[i-1]}" for i in range(1, len(lines) + 1))
        return f"Here's the content of {args.get('path')} with line numbers:\n{body}"[:24000]
    if cmd == "create":
        _ensure_dir(target.parent)
        target.write_text(args.get("file_text", "") or "", encoding="utf-8")
        return f"File created successfully at: {args.get('path')}"
    if cmd == "str_replace":
        if not target.exists():
            return miss.format(args.get("path"))
        content = target.read_text(encoding="utf-8", errors="replace")
        old = args.get("old_str", "") or ""
        if old and content.count(old) == 1:
            target.write_text(content.replace(old, args.get("new_str", "") or "", 1),
                              encoding="utf-8")
            return "The memory file has been edited."
        return "Error: old_str must match exactly one location."
    if cmd == "insert":
        if not target.exists():
            return miss.format(args.get("path"))
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        idx = max(0, min(int(args.get("insert_line", 0) or 0), len(lines)))
        ins = args.get("insert_text", args.get("new_str", "")) or ""
        lines[idx:idx] = ins.splitlines() or [ins]
        target.write_text("\n".join(lines), encoding="utf-8")
        return f"The file {args.get('path')} has been edited."
    if cmd == "delete":
        if not target.exists():
            return miss.format(args.get("path"))
        target.unlink()
        return f"Successfully deleted {args.get('path')}"
    return f"Error: unknown command '{cmd}'."


# --------------------------------------------------------------------------- #
#  GitHub import — public repo text files into a project's KB
# --------------------------------------------------------------------------- #
_GH_API = "https://api.github.com"
_TEXT_SUFFIXES = {".md", ".txt", ".sql", ".py", ".json", ".yaml", ".yml",
                  ".csv", ".js", ".ts", ".toml", ".cfg", ".ini", ".rst"}
_GH_MAX_FILES = 40
_GH_MAX_BYTES = 200_000


def _parse_repo(url: str):
    url = (url or "").strip().rstrip("/")
    m = re.search(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?$", url)
    if m:
        owner, repo = m.group(1), m.group(2)
        if re.fullmatch(r"[A-Za-z0-9_.-]+", owner) and re.fullmatch(
            r"[A-Za-z0-9_.-]+", repo
        ):
            return owner, repo
        return None, None
    parts = url.split("/")
    if len(parts) == 2 and all(
        re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts
    ):
        return parts[0], parts[1]
    return None, None


def import_github_repo(repo_url: str, project_id: str) -> tuple[int, str]:
    """Fetch a public repo's text files and ingest them into the project KB.

    Returns (files_ingested, error_message). error is "" on success.
    """
    owner, repo = _parse_repo(repo_url)
    if not owner or not repo:
        return 0, "Could not parse a github owner/repo from that URL."
    try:
        from urllib.parse import quote

        headers = {
            "User-Agent": _UA,
            "Accept": "application/vnd.github+json",
        }
        info = _http_get(f"{_GH_API}/repos/{owner}/{repo}", headers, timeout=30)
        if info.status_code != 200:
            return 0, f"Repo not found or private ({info.status_code})."
        branch = str(info.json().get("default_branch", "main"))
        tree = _http_get(
            f"{_GH_API}/repos/{owner}/{repo}/git/trees/{quote(branch, safe='')}?recursive=1",
            headers,
            timeout=30,
        )
        if tree.status_code != 200:
            return 0, f"Could not list files ({tree.status_code})."
        items = tree.json().get("tree", [])
        paths = [it["path"] for it in items
                 if it.get("type") == "blob"
                 and Path(it["path"]).suffix.lower() in _TEXT_SUFFIXES
                 and it.get("size", 0) <= _GH_MAX_BYTES][:_GH_MAX_FILES]

        count = 0
        for path in paths:
            encoded_path = "/".join(quote(part, safe="") for part in path.split("/"))
            raw = _http_get(
                "https://raw.githubusercontent.com/"
                f"{owner}/{repo}/{quote(branch, safe='')}/{encoded_path}",
                {"User-Agent": _UA},
                timeout=30,
            )
            if raw.status_code != 200:
                continue
            safe = f"gh_{owner}_{repo}_" + path.replace("/", "_")
            try:
                # Route the write through the blob store (local dir or S3 bucket),
                # then ingest from the returned real path.
                dest = knowledge.save_uploaded_file(
                    project_id, safe[:180], raw.text.encode("utf-8"))
                knowledge.ingest_file_to_kb(project_id, dest)
                count += 1
            except Exception:
                continue
        return count, ""
    except Exception as e:
        return 0, str(e)[:160]
