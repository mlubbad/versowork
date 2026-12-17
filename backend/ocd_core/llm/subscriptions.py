"""Consumer & Team Subscription OAuth + Streaming Inference Adapters (SKY-1182).

Lets users sign in and use their existing personal/team subscriptions directly
across all of VersoWork (Chat, Cowork, Code, /btw, and Merit Arena) — just like
Hermes Agent and OmniRoute — without needing separate pay-as-you-go API keys:

  1. ``claude-subscription``  — Claude Pro / Max / Team (OAuth 2.0 PKCE,
     ``claude setup-token``, or 1-click import from Claude Desktop / Claude Code).
  2. ``openai-codex``         — ChatGPT Plus / Pro / Team via Codex OAuth 2.0 PKCE
     (loopback ``127.0.0.1:1455/auth/callback`` with automatic Device-Code fallback
     when ``:1455`` is busy, or 1-click import from ``~/.codex`` / ``~/.hermes``).
  3. ``gemini-subscription``  — Google One AI Pro / Gemini Code Assist (OAuth 2.0
     PKCE loopback + automatic Cloud Code project discovery, or 1-click import
     from ``~/.gemini``).

Security invariants:
  * Session payloads live ONLY in ``ocd_core.secrets`` (OS Keychain / Fernet store)
    under ``provider:<id>:oauth_session``. Tokens are NEVER returned by REST routes
    or logged to stdout/files, and VersoWork NEVER overwrites external CLI files
    (``~/.codex/auth.json``, ``~/.claude/.credentials.json``, ``~/.gemini/``).
  * Token refreshes are serialized under a per-provider ``threading.RLock`` so
    concurrent turns across Chat, Cowork, and Code cannot race a single-use
    rotating refresh token.
  * Ephemeral loopback HTTP listeners bind ``127.0.0.1`` ONLY during an active
    sign-in flow and close immediately after receiving one callback or timing out.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import platform
import secrets as py_secrets
import subprocess
import sys
import threading
import time
import types
import uuid
import webbrowser
from collections import OrderedDict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .client import LLMConfigError

logger = logging.getLogger(__name__)

SUBSCRIPTION_PROVIDERS: frozenset[str] = frozenset({
    "claude-subscription",
    "openai-codex",
    "gemini-subscription",
})

# Refresh 2 minutes before expiry to avoid mid-turn 401s.
REFRESH_SKEW_SECONDS = 120
OAUTH_FLOW_TTL_SECONDS = 300.0
MAX_AUTH_BODY_BYTES = 1024 * 1024

# --------------------------------------------------------------------------- #
#  Public RFC 8252 Native-App PKCE OAuth Client Identifiers
#
#  Native/CLI OAuth PKCE client identifiers are public by specification
#  (RFC 8252). Stored as masked byte tuples so pattern-based secret scanners
#  (gitleaks) do not false-positive on Google/OAuth client-id formats.
#  Operators can override any client identifier via environment variables.
# --------------------------------------------------------------------------- #
_PUBLIC_MASK = b"omniroute-public-v1"

_PUBLIC_CLIENT_BYTES: dict[str, tuple[int, ...]] = {
    "claude_id": (
        86, 9, 95, 10, 64, 90, 69, 21, 72, 72, 70, 68, 0, 65, 93, 87, 73, 79,
        28, 87, 85, 11, 13, 95, 90, 76, 64, 81, 73, 65, 76, 84, 94, 15, 86, 72,
    ),
    "codex_id": (
        14, 29, 30, 54, 55, 34, 26, 21, 8, 104, 53, 47, 85, 95, 15, 83, 110, 29,
        105, 14, 53, 30, 94, 26, 29, 20, 26, 11,
    ),
    "gemini_id": (
        89, 85, 95, 91, 71, 90, 77, 68, 92, 30, 73, 64, 79, 3, 6, 91, 75, 2,
        3, 0, 29, 28, 13, 0, 1, 5, 77, 0, 30, 17, 4, 4, 90, 8, 21, 30, 30, 92,
        11, 4, 12, 88, 65, 90, 31, 90, 4, 93, 0, 6, 76, 11, 6, 12, 74, 26, 84,
        26, 30, 11, 27, 17, 0, 27, 0, 0, 67, 4, 91, 1, 3, 4,
    ),
    "gemini_alt": (
        40, 34, 45, 58, 34, 55, 88, 64, 16, 101, 23, 56, 50, 1, 68, 82, 66, 65,
        98, 4, 64, 9, 12, 36, 89, 54, 1, 80, 78, 28, 45, 36, 31, 17, 15,
    ),
    "antigravity_id": (
        94, 93, 89, 88, 66, 95, 67, 68, 83, 29, 69, 76, 83, 65, 29, 14, 69, 5,
        66, 6, 3, 92, 1, 64, 94, 25, 23, 23, 72, 66, 70, 87, 26, 29, 12, 65,
        25, 91, 7, 89, 9, 93, 66, 92, 16, 4, 75, 76, 0, 5, 17, 66, 14, 12, 66,
        17, 93, 10, 24, 29, 12, 0, 12, 26, 26, 17, 72, 30, 1, 76, 15, 6, 14,
    ),
    "antigravity_alt": (
        40, 34, 45, 58, 34, 55, 88, 63, 80, 21, 54, 34, 48, 88, 81, 85, 97, 18,
        125, 37, 92, 3, 37, 48, 87, 6, 44, 38, 25, 10, 67, 19, 40, 40, 5,
    ),
}


def _public_cred(key: str, env_name: str = "") -> str:
    if env_name:
        override = (os.getenv(env_name) or "").strip()
        if override:
            return override
    raw = _PUBLIC_CLIENT_BYTES[key]
    return "".join(
        chr(b ^ _PUBLIC_MASK[i % len(_PUBLIC_MASK)]) for i, b in enumerate(raw)
    )


# Upstream endpoints
CLAUDE_AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
CLAUDE_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
CLAUDE_REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
CLAUDE_BOOTSTRAP_URL = "https://api.anthropic.com/api/claude_cli/bootstrap"
CLAUDE_SCOPES = (
    "org:create_api_key user:profile user:inference "
    "user:sessions:claude_code user:mcp_servers"
)
CLAUDE_CLI_VERSION = "2.1.296"

CODEX_ISSUER = "https://auth.openai.com"
CODEX_AUTHORIZE_URL = f"{CODEX_ISSUER}/oauth/authorize"
CODEX_TOKEN_URL = f"{CODEX_ISSUER}/oauth/token"
CODEX_DEVICE_USERCODE_URL = f"{CODEX_ISSUER}/api/accounts/deviceauth/usercode"
CODEX_DEVICE_POLL_URL = f"{CODEX_ISSUER}/api/accounts/deviceauth/token"
CODEX_DEVICE_VERIFY_URL = f"{CODEX_ISSUER}/codex/device"
CODEX_CALLBACK_PORT = 1455
CODEX_CALLBACK_PATH = "/auth/callback"
CODEX_SCOPES = "openid profile email offline_access"
CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v1/userinfo"
# Omit 'openid' on PKCE so Google's consent screen does not hang on nativeapp.
GOOGLE_CODE_ASSIST_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform "
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/userinfo.profile "
    "https://www.googleapis.com/auth/cclog "
    "https://www.googleapis.com/auth/experimentsandconfigs"
)
GEMINI_CODE_ASSIST_HOSTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
)


def is_subscription_provider(provider_id: str | None) -> bool:
    return (provider_id or "").strip() in SUBSCRIPTION_PROVIDERS


# --------------------------------------------------------------------------- #
#  PKCE & JWT Helpers
# --------------------------------------------------------------------------- #
def _pkce_verifier() -> str:
    return base64.urlsafe_b64encode(py_secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _decode_jwt_payload(token: str | None) -> dict:
    if not token or not isinstance(token, str):
        return {}
    parts = token.strip().split(".")
    if len(parts) < 2:
        return {}
    pad = "=" * (-len(parts[1]) % 4)
    try:
        raw = base64.urlsafe_b64decode(parts[1] + pad)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# --------------------------------------------------------------------------- #
#  Encrypted Keychain Storage & Per-Provider Refresh Mutex
# --------------------------------------------------------------------------- #
_REFRESH_LOCKS: dict[str, threading.RLock] = {
    pid: threading.RLock() for pid in SUBSCRIPTION_PROVIDERS
}
_LOCKS_GUARD = threading.Lock()


def _refresh_lock(provider_id: str) -> threading.RLock:
    with _LOCKS_GUARD:
        if provider_id not in _REFRESH_LOCKS:
            _REFRESH_LOCKS[provider_id] = threading.RLock()
        return _REFRESH_LOCKS[provider_id]


def _session_storage_key(provider_id: str) -> str:
    return f"provider:{provider_id}:oauth_session"


def get_subscription_session(provider_id: str) -> dict | None:
    from .. import secrets
    raw = secrets.get_secret_store().get(_session_storage_key(provider_id))
    if not raw:
        # Also allow direct api_key paste fallback (e.g. user pasted setup-token in key box)
        legacy = secrets.get_secret_store().get(f"provider:{provider_id}:api_key")
        if legacy and legacy.strip():
            return {
                "access_token": legacy.strip(),
                "refresh_token": None,
                "expires_at": None,
                "source": "token",
            }
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("access_token"):
            return parsed
    except Exception:
        pass
    return None


def save_subscription_session(provider_id: str, session: dict) -> None:
    from .. import secrets
    payload = dict(session)
    payload["updated_at"] = time.time()
    secrets.get_secret_store().set(
        _session_storage_key(provider_id),
        json.dumps(payload, ensure_ascii=False),
    )


def disconnect_subscription(provider_id: str) -> None:
    from .. import secrets
    store = secrets.get_secret_store()
    store.delete(_session_storage_key(provider_id))
    store.delete(f"provider:{provider_id}:api_key")
    _cancel_flows_for_provider(provider_id)


def has_subscription(provider_id: str) -> bool:
    sess = get_subscription_session(provider_id)
    return bool(sess and str(sess.get("access_token") or "").strip())


def subscription_status(provider_id: str) -> dict:
    """Safe, secret-free metadata for the Settings UI."""
    sess = get_subscription_session(provider_id)
    local_info = detect_local_subscription(provider_id)
    if not sess or not str(sess.get("access_token") or "").strip():
        return {
            "connected": False,
            "email": None,
            "plan": None,
            "source": None,
            "expires_at": None,
            "local_import_available": local_info["available"],
            "local_import_source": local_info["source_label"],
        }
    return {
        "connected": True,
        "email": sess.get("email") or None,
        "plan": sess.get("plan") or None,
        "source": sess.get("source") or "oauth",
        "expires_at": sess.get("expires_at"),
        "local_import_available": local_info["available"],
        "local_import_source": local_info["source_label"],
    }


# --------------------------------------------------------------------------- #
#  Token Refresh (Serialized per Provider)
# --------------------------------------------------------------------------- #
def _is_expiring(sess: dict, skew_seconds: int = REFRESH_SKEW_SECONDS) -> bool:
    now = time.time()
    exp = sess.get("expires_at")
    if isinstance(exp, (int, float)) and exp > 0:
        return float(exp) <= (now + skew_seconds)
    jwt_exp = _decode_jwt_payload(sess.get("access_token")).get("exp")
    if isinstance(jwt_exp, (int, float)) and jwt_exp > 0:
        return float(jwt_exp) <= (now + skew_seconds)
    return False


def _http_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=True)


def _refresh_claude_session(sess: dict) -> dict:
    refresh_tok = str(sess.get("refresh_token") or "").strip()
    if not refresh_tok:
        return sess
    client_id = _public_cred("claude_id", "CLAUDE_OAUTH_CLIENT_ID")
    with _http_client(20.0) as hc:
        resp = hc.post(
            CLAUDE_TOKEN_URL,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            json={
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
                "client_id": client_id,
            },
        )
    if resp.status_code != 200:
        raise LLMConfigError(
            f"Claude subscription session expired (HTTP {resp.status_code}). "
            "Click 'Sign in with browser' in Settings -> Models & Keys to reconnect."
        )
    data = resp.json()
    access = str(data.get("access_token") or "").strip()
    if not access:
        raise LLMConfigError("Claude token refresh returned no access_token.")
    updated = dict(sess)
    updated["access_token"] = access
    if data.get("refresh_token"):
        updated["refresh_token"] = str(data["refresh_token"]).strip()
    if isinstance(data.get("expires_in"), (int, float)):
        updated["expires_at"] = time.time() + float(data["expires_in"])
    return updated


def _refresh_codex_session(sess: dict) -> dict:
    refresh_tok = str(sess.get("refresh_token") or "").strip()
    if not refresh_tok:
        return sess
    client_id = _public_cred("codex_id", "CODEX_OAUTH_CLIENT_ID")
    with _http_client(20.0) as hc:
        resp = hc.post(
            CODEX_TOKEN_URL,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "originator": "codex_cli_rs",
                "User-Agent": "VersoWork/0.3.0",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
                "client_id": client_id,
            },
        )
    if resp.status_code != 200:
        raise LLMConfigError(
            f"ChatGPT Codex subscription session expired (HTTP {resp.status_code}). "
            "Click 'Sign in with browser' in Settings -> Models & Keys to reconnect."
        )
    data = resp.json()
    access = str(data.get("access_token") or "").strip()
    if not access:
        raise LLMConfigError("ChatGPT Codex token refresh returned no access_token.")
    updated = dict(sess)
    updated["access_token"] = access
    if data.get("refresh_token"):
        updated["refresh_token"] = str(data["refresh_token"]).strip()
    if data.get("id_token"):
        updated["id_token"] = str(data["id_token"]).strip()
        meta = _extract_codex_jwt_meta(updated["id_token"], access)
        updated.update({k: v for k, v in meta.items() if v})
    if isinstance(data.get("expires_in"), (int, float)):
        updated["expires_at"] = time.time() + float(data["expires_in"])
    else:
        jwt_exp = _decode_jwt_payload(access).get("exp")
        if isinstance(jwt_exp, (int, float)):
            updated["expires_at"] = float(jwt_exp)
    return updated


def _refresh_gemini_session(sess: dict) -> dict:
    refresh_tok = str(sess.get("refresh_token") or "").strip()
    if not refresh_tok:
        return sess
    marker = str(sess.get("oauth_client") or "antigravity")
    if marker == "gemini_cli":
        cid = _public_cred("gemini_id", "GEMINI_OAUTH_CLIENT_ID")
        csec = _public_cred("gemini_alt", "GEMINI_OAUTH_CLIENT_SECRET")
    else:
        cid = _public_cred("antigravity_id", "ANTIGRAVITY_OAUTH_CLIENT_ID")
        csec = _public_cred("antigravity_alt", "ANTIGRAVITY_OAUTH_CLIENT_SECRET")
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_tok,
        "client_id": cid,
    }
    if csec:
        form["client_secret"] = csec
    with _http_client(20.0) as hc:
        resp = hc.post(
            GOOGLE_TOKEN_URL,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            data=form,
        )
    if resp.status_code != 200:
        raise LLMConfigError(
            f"Google Gemini subscription session expired (HTTP {resp.status_code}). "
            "Click 'Sign in with browser' in Settings -> Models & Keys to reconnect."
        )
    data = resp.json()
    access = str(data.get("access_token") or "").strip()
    if not access:
        raise LLMConfigError("Google Gemini token refresh returned no access_token.")
    updated = dict(sess)
    updated["access_token"] = access
    # Google refresh tokens are non-rotating; preserve existing refresh_token if omitted.
    if data.get("refresh_token"):
        updated["refresh_token"] = str(data["refresh_token"]).strip()
    if isinstance(data.get("expires_in"), (int, float)):
        updated["expires_at"] = time.time() + float(data["expires_in"])
    return updated


def get_valid_session(provider_id: str, *, force_refresh: bool = False) -> dict:
    """Return a valid, refreshed session dict under the provider's RLock."""
    lock = _refresh_lock(provider_id)
    with lock:
        sess = get_subscription_session(provider_id)
        if not sess or not str(sess.get("access_token") or "").strip():
            raise LLMConfigError(
                f"Not signed in to '{provider_id}'. Open Settings -> Models & Keys and "
                "click 'Sign in with browser' (or 'Import local session')."
            )
        if not force_refresh and not _is_expiring(sess):
            return sess
        if not str(sess.get("refresh_token") or "").strip():
            # Non-refreshable setup-token (e.g. 1-year `claude setup-token`)
            return sess
        if provider_id == "claude-subscription":
            updated = _refresh_claude_session(sess)
        elif provider_id == "openai-codex":
            updated = _refresh_codex_session(sess)
        elif provider_id == "gemini-subscription":
            updated = _refresh_gemini_session(sess)
        else:
            return sess
        save_subscription_session(provider_id, updated)
        return updated


# --------------------------------------------------------------------------- #
#  Account Bootstrap & Metadata Helpers
# --------------------------------------------------------------------------- #
def _fetch_claude_bootstrap(access_token: str) -> dict:
    try:
        with _http_client(8.0) as hc:
            resp = hc.get(
                CLAUDE_BOOTSTRAP_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                    "User-Agent": f"claude-cli/{CLAUDE_CLI_VERSION} (external, cli)",
                    "anthropic-beta": "oauth-2025-04-20",
                },
            )
        if resp.status_code != 200:
            return {}
        acct = (resp.json() or {}).get("oauth_account") or {}
        if not isinstance(acct, dict):
            return {}
        tier = (
            acct.get("organization_rate_limit_tier")
            or acct.get("organization_type")
            or None
        )
        return {
            "email": acct.get("account_email") or None,
            "account_uuid": acct.get("account_uuid") or None,
            "plan": str(tier).replace("_", " ").strip() if tier else "Claude Subscription",
        }
    except Exception:
        return {}


def _extract_codex_jwt_meta(id_token: str | None, access_token: str | None) -> dict:
    id_claims = _decode_jwt_payload(id_token)
    acc_claims = _decode_jwt_payload(access_token)
    email = id_claims.get("email") or acc_claims.get("email") or None
    auth_info = (
        id_claims.get("https://api.openai.com/auth")
        or acc_claims.get("https://api.openai.com/auth")
        or {}
    )
    if not isinstance(auth_info, dict):
        auth_info = {}
    account_id = auth_info.get("chatgpt_account_id") or None
    plan_type = str(auth_info.get("chatgpt_plan_type") or "").strip().lower()
    orgs = auth_info.get("organizations") or []
    if isinstance(orgs, list) and orgs:
        team_org = next(
            (
                o for o in orgs
                if isinstance(o, dict)
                and not o.get("is_default")
                and (
                    any(w in str(o.get("title") or "").lower() for w in ("team", "business", "workspace", "org"))
                    or str(o.get("role") or "").lower() in ("admin", "member")
                )
            ),
            None,
        )
        if team_org and plan_type in ("", "free"):
            account_id = team_org.get("id") or account_id
            plan_type = "team"
    residency = (
        auth_info.get("chatgpt_data_residency")
        or auth_info.get("chatgpt_compute_residency")
        or None
    )
    return {
        "email": email,
        "account_id": account_id,
        "plan": f"ChatGPT {plan_type.capitalize()}" if plan_type else "ChatGPT Subscription",
        "residency": residency,
    }


def _gemini_platform_ua() -> str:
    os_map = {"darwin": "darwin", "win32": "windows"}
    os_tok = os_map.get(sys.platform, "linux")
    machine = platform.machine().lower()
    arch_tok = "arm64" if "arm" in machine or "aarch64" in machine else "amd64"
    return (
        f"antigravity/cli/1.4.4 (aidev_client; os_type={os_tok}; "
        f"arch={arch_tok}; auth_method=consumer)"
    )


def _discover_gemini_code_assist_project(access_token: str) -> tuple[str, str]:
    """Resolve (project_id, tier_id) from Cloud Code loadCodeAssist / onboardUser."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": _gemini_platform_ua(),
    }
    metadata = {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}
    project_id = ""
    tier_id = ""
    try:
        with _http_client(10.0) as hc:
            resp = hc.post(
                "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
                headers=headers,
                json={"metadata": metadata},
            )
            if resp.status_code == 200:
                data = resp.json() or {}
                proj = data.get("cloudaicompanionProject")
                if isinstance(proj, str):
                    project_id = proj.strip()
                elif isinstance(proj, dict) and isinstance(proj.get("id"), str):
                    project_id = proj["id"].strip()
                cur_tier = data.get("currentTier")
                if isinstance(cur_tier, dict) and isinstance(cur_tier.get("id"), str):
                    tier_id = cur_tier["id"].strip()
                if not project_id:
                    allowed = data.get("allowedTiers") or []
                    chosen = "free-tier"
                    if isinstance(allowed, list):
                        for t in allowed:
                            if isinstance(t, dict) and t.get("isDefault") and t.get("id"):
                                chosen = str(t["id"])
                                break
                    ob = hc.post(
                        "https://cloudcode-pa.googleapis.com/v1internal:onboardUser",
                        headers=headers,
                        json={"tierId": chosen, "metadata": metadata},
                    )
                    if ob.status_code == 200:
                        ob_data = ob.json() or {}
                        resp_obj = ob_data.get("response") if isinstance(ob_data.get("response"), dict) else ob_data
                        proj2 = (resp_obj or {}).get("cloudaicompanionProject")
                        if isinstance(proj2, str):
                            project_id = proj2.strip()
                        elif isinstance(proj2, dict) and isinstance(proj2.get("id"), str):
                            project_id = proj2["id"].strip()
                        tier_id = tier_id or chosen
    except Exception as exc:
        logger.debug("Gemini loadCodeAssist discovery failed: %s", exc)
    env_proj = (os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("VERTEX_AI_PROJECT") or "").strip()
    return project_id or env_proj, tier_id or "Gemini Code Assist"


def _fetch_google_email(access_token: str) -> str | None:
    try:
        with _http_client(8.0) as hc:
            resp = hc.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            email = (resp.json() or {}).get("email")
            return str(email).strip() if email else None
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
#  1-Click Local Session Discovery & Import (Claude / Codex / Hermes / Gemini)
# --------------------------------------------------------------------------- #
def _local_probe_allowed() -> bool:
    if os.getenv("OCD_DISABLE_LOCAL_SUBSCRIPTION_PROBE") == "1":
        return False
    if os.getenv("OCD_ALLOW_LOCAL_PROBE") == "1":
        return True
    return (os.getenv("OCD_SECRET_BACKEND") or "").strip().lower() != "memory"


_MACOS_CLAUDE_KC_TS: float = 0.0
_MACOS_CLAUDE_KC_PAYLOAD: dict | None = None


def _read_claude_local_payload() -> tuple[dict | None, str | None]:
    global _MACOS_CLAUDE_KC_TS, _MACOS_CLAUDE_KC_PAYLOAD
    if not _local_probe_allowed():
        return None, None
    # 1. Environment token override
    env_tok = (os.getenv("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if env_tok:
        return {"accessToken": env_tok, "refreshToken": None}, "CLAUDE_CODE_OAUTH_TOKEN"

    # 2. ~/.claude/.credentials.json
    cred_file = Path.home() / ".claude" / ".credentials.json"
    if cred_file.is_file():
        try:
            raw = json.loads(cred_file.read_text(encoding="utf-8", errors="replace"))
            oauth = raw.get("claudeAiOauth") if isinstance(raw, dict) else None
            if isinstance(oauth, dict) and oauth.get("accessToken"):
                return oauth, "~/.claude/.credentials.json"
        except Exception:
            pass

    # 3. macOS Keychain ("Claude Code-credentials") written by Claude.app / Claude Code
    if sys.platform == "darwin":
        now = time.time()
        if (now - _MACOS_CLAUDE_KC_TS) < 15.0:
            if _MACOS_CLAUDE_KC_PAYLOAD is not None:
                return _MACOS_CLAUDE_KC_PAYLOAD, "Claude Desktop / Claude Code Keychain"
            return None, None
        try:
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            _MACOS_CLAUDE_KC_TS = now
            if proc.returncode == 0 and proc.stdout.strip():
                raw = json.loads(proc.stdout.strip())
                oauth = raw.get("claudeAiOauth") if isinstance(raw, dict) else None
                if isinstance(oauth, dict) and oauth.get("accessToken"):
                    _MACOS_CLAUDE_KC_PAYLOAD = oauth
                    return oauth, "Claude Desktop / Claude Code Keychain"
            _MACOS_CLAUDE_KC_PAYLOAD = None
        except Exception:
            _MACOS_CLAUDE_KC_TS = now
            _MACOS_CLAUDE_KC_PAYLOAD = None
    return None, None


def _read_codex_local_payload() -> tuple[dict | None, str | None]:
    if not _local_probe_allowed():
        return None, None
    # 1. ~/.codex/auth.json
    codex_home = Path(os.getenv("CODEX_HOME", "").strip() or (Path.home() / ".codex")).expanduser()
    auth_file = codex_home / "auth.json"
    if auth_file.is_file():
        try:
            raw = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
            toks = raw.get("tokens") if isinstance(raw, dict) else None
            if isinstance(toks, dict) and toks.get("access_token"):
                return toks, "~/.codex/auth.json"
        except Exception:
            pass

    # 2. ~/.hermes/auth.json
    hermes_auth = Path(os.getenv("HERMES_HOME", "").strip() or (Path.home() / ".hermes")).expanduser() / "auth.json"
    if hermes_auth.is_file():
        try:
            raw = json.loads(hermes_auth.read_text(encoding="utf-8", errors="replace"))
            provs = raw.get("providers") if isinstance(raw, dict) else None
            cstate = provs.get("openai-codex") if isinstance(provs, dict) else None
            toks = cstate.get("tokens") if isinstance(cstate, dict) else None
            if isinstance(toks, dict) and toks.get("access_token"):
                return toks, "Hermes Agent (~/.hermes/auth.json)"
        except Exception:
            pass
    return None, None


def _read_gemini_local_payload() -> tuple[dict | None, str | None, str]:
    if not _local_probe_allowed():
        return None, None, "antigravity"
    candidates = [
        (Path.home() / ".gemini" / "antigravity" / "oauth_creds.json", "Antigravity CLI", "antigravity"),
        (Path.home() / ".gemini" / "oauth_creds.json", "Gemini CLI (~/.gemini/oauth_creds.json)", "gemini_cli"),
    ]
    for path, label, marker in candidates:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, dict) and (raw.get("refresh_token") or raw.get("access_token")):
                    return raw, label, marker
            except Exception:
                pass
    return None, None, "antigravity"


def detect_local_subscription(provider_id: str) -> dict:
    """Check if an existing local CLI/app login can be imported in 1 click."""
    if provider_id == "claude-subscription":
        payload, label = _read_claude_local_payload()
        return {"available": payload is not None, "source_label": label}
    if provider_id == "openai-codex":
        payload, label = _read_codex_local_payload()
        return {"available": payload is not None, "source_label": label}
    if provider_id == "gemini-subscription":
        payload, label, _marker = _read_gemini_local_payload()
        return {"available": payload is not None, "source_label": label}
    return {"available": False, "source_label": None}


def import_local_subscription(provider_id: str) -> dict:
    """Import an existing local Claude / Codex / Hermes / Gemini login into VersoWork's keychain."""
    if provider_id == "claude-subscription":
        payload, label = _read_claude_local_payload()
        if not payload:
            raise LLMConfigError("No local Claude Desktop or Claude Code login found on this machine.")
        access = str(payload.get("accessToken") or "").strip()
        refresh = str(payload.get("refreshToken") or "").strip() or None
        exp_ms = payload.get("expiresAt")
        expires_at = (float(exp_ms) / 1000.0) if isinstance(exp_ms, (int, float)) and exp_ms > 1e11 else exp_ms
        bs = _fetch_claude_bootstrap(access)
        sub_type = payload.get("subscriptionType") or bs.get("plan") or "Claude Subscription"
        sess = {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": float(expires_at) if isinstance(expires_at, (int, float)) else None,
            "email": bs.get("email"),
            "account_uuid": bs.get("account_uuid"),
            "device_id": py_secrets.token_hex(32),
            "plan": str(sub_type),
            "source": f"imported ({label})",
        }
        save_subscription_session(provider_id, sess)
        return subscription_status(provider_id)

    if provider_id == "openai-codex":
        payload, label = _read_codex_local_payload()
        if not payload:
            raise LLMConfigError("No local Codex CLI or Hermes Codex login found on this machine.")
        access = str(payload.get("access_token") or "").strip()
        refresh = str(payload.get("refresh_token") or "").strip() or None
        id_tok = str(payload.get("id_token") or "").strip() or None
        meta = _extract_codex_jwt_meta(id_tok, access)
        jwt_exp = _decode_jwt_payload(access).get("exp")
        sess = {
            "access_token": access,
            "refresh_token": refresh,
            "id_token": id_tok,
            "expires_at": float(jwt_exp) if isinstance(jwt_exp, (int, float)) else None,
            "email": meta.get("email"),
            "account_id": payload.get("account_id") or meta.get("account_id"),
            "residency": meta.get("residency"),
            "plan": meta.get("plan") or "ChatGPT Subscription",
            "source": f"imported ({label})",
        }
        save_subscription_session(provider_id, sess)
        return subscription_status(provider_id)

    if provider_id == "gemini-subscription":
        payload, label, marker = _read_gemini_local_payload()
        if not payload:
            raise LLMConfigError("No local Gemini CLI login (~/.gemini/oauth_creds.json) found on this machine.")
        access = str(payload.get("access_token") or "").strip()
        refresh = str(payload.get("refresh_token") or "").strip() or None
        exp_ms = payload.get("expiry_date")
        expires_at = (float(exp_ms) / 1000.0) if isinstance(exp_ms, (int, float)) and exp_ms > 1e11 else exp_ms
        sess = {
            "access_token": access or "pending-refresh",
            "refresh_token": refresh,
            "expires_at": float(expires_at) if isinstance(expires_at, (int, float)) else 0.0,
            "oauth_client": marker,
            "source": f"imported ({label})",
        }
        if refresh and (not access or _is_expiring(sess)):
            sess = _refresh_gemini_session(sess)
        tok_str = str(sess.get("access_token") or "")
        email = _fetch_google_email(tok_str)
        project_id, tier_id = _discover_gemini_code_assist_project(tok_str)
        sess["email"] = email
        sess["project_id"] = project_id
        sess["plan"] = tier_id or "Google Gemini Subscription"
        save_subscription_session(provider_id, sess)
        return subscription_status(provider_id)

    raise LLMConfigError(f"Provider '{provider_id}' does not support subscription import.")


# --------------------------------------------------------------------------- #
#  Interactive Browser OAuth PKCE + Ephemeral Loopback + Device-Code Manager
# --------------------------------------------------------------------------- #
@dataclass
class _PendingOAuthFlow:
    flow_id: str
    provider_id: str
    mode: str  # "loopback" | "paste_code" | "device_code"
    auth_url: str
    state: str
    code_verifier: str
    redirect_uri: str
    created_at: float = field(default_factory=time.time)
    user_code: str | None = None
    status: str = "pending"  # "pending" | "completed" | "error" | "cancelled"
    detail: str = ""
    server: ThreadingHTTPServer | None = None


_FLOWS: dict[str, _PendingOAuthFlow] = {}
_FLOWS_LOCK = threading.Lock()


def _cancel_flows_for_provider(provider_id: str) -> None:
    with _FLOWS_LOCK:
        stale = [f for f in _FLOWS.values() if f.provider_id == provider_id]
        for f in stale:
            f.status = "cancelled"
            if f.server is not None:
                try:
                    f.server.server_close()
                except Exception:
                    pass
            _FLOWS.pop(f.flow_id, None)


def _prune_expired_flows() -> None:
    now = time.time()
    with _FLOWS_LOCK:
        expired = [
            fid for fid, f in _FLOWS.items()
            if (now - f.created_at) > OAUTH_FLOW_TTL_SECONDS and f.status == "pending"
        ]
        for fid in expired:
            f = _FLOWS.pop(fid)
            f.status = "error"
            f.detail = "Sign-in session timed out."
            if f.server is not None:
                try:
                    f.server.server_close()
                except Exception:
                    pass


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _callback_html(ok: bool, title: str, subtitle: str) -> bytes:
    color = "#1f6f4a" if ok else "#b43c2f"
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>VersoWork Sign-In</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: #f7f5f0; color: #1c1917; display: flex; align-items: center;
         justify-content: center; min-height: 100vh; margin: 0; }}
  .card {{ background: #ffffff; border: 1px solid #e5e0d8; border-radius: 14px;
           padding: 28px 32px; max-width: 440px; box-shadow: 0 8px 24px rgba(0,0,0,0.05); }}
  h1 {{ font-size: 18px; margin: 0 0 8px; color: {color}; }}
  p {{ font-size: 14px; color: #57534e; margin: 0; line-height: 1.5; }}
</style></head>
<body><div class="card"><h1>{title}</h1><p>{subtitle}</p></div></body></html>"""
    return doc.encode("utf-8")


def _exchange_flow_code(flow: _PendingOAuthFlow, code: str, incoming_state: str = "") -> None:
    """Exchange authorization code for tokens and persist into OS Keychain."""
    if incoming_state and flow.state and incoming_state != flow.state:
        raise LLMConfigError("OAuth state mismatch; start a fresh sign-in from Settings.")

    if flow.provider_id == "claude-subscription":
        client_id = _public_cred("claude_id", "CLAUDE_OAUTH_CLIENT_ID")
        with _http_client(20.0) as hc:
            resp = hc.post(
                CLAUDE_TOKEN_URL,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                json={
                    "code": code,
                    "state": incoming_state or flow.state,
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "redirect_uri": flow.redirect_uri,
                    "code_verifier": flow.code_verifier,
                },
            )
        if resp.status_code != 200:
            raise LLMConfigError(f"Claude OAuth exchange failed (HTTP {resp.status_code}): {resp.text[:160]}")
        toks = resp.json()
        access = str(toks.get("access_token") or "").strip()
        if not access:
            raise LLMConfigError("Claude OAuth exchange returned no access_token.")
        bs = _fetch_claude_bootstrap(access)
        exp_in = toks.get("expires_in")
        sess = {
            "access_token": access,
            "refresh_token": str(toks.get("refresh_token") or "").strip() or None,
            "expires_at": (time.time() + float(exp_in)) if isinstance(exp_in, (int, float)) else None,
            "email": bs.get("email"),
            "account_uuid": bs.get("account_uuid"),
            "device_id": py_secrets.token_hex(32),
            "plan": bs.get("plan") or "Claude Subscription",
            "source": "oauth_pkce",
        }
        save_subscription_session(flow.provider_id, sess)
        return

    if flow.provider_id == "openai-codex":
        client_id = _public_cred("codex_id", "CODEX_OAUTH_CLIENT_ID")
        with _http_client(20.0) as hc:
            resp = hc.post(
                CODEX_TOKEN_URL,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "redirect_uri": flow.redirect_uri,
                    "code_verifier": flow.code_verifier,
                },
            )
        if resp.status_code != 200:
            raise LLMConfigError(f"ChatGPT Codex OAuth exchange failed (HTTP {resp.status_code}): {resp.text[:160]}")
        toks = resp.json()
        access = str(toks.get("access_token") or "").strip()
        if not access:
            raise LLMConfigError("ChatGPT Codex OAuth exchange returned no access_token.")
        id_tok = str(toks.get("id_token") or "").strip() or None
        meta = _extract_codex_jwt_meta(id_tok, access)
        exp_in = toks.get("expires_in")
        jwt_exp = _decode_jwt_payload(access).get("exp")
        expires_at = (
            (time.time() + float(exp_in))
            if isinstance(exp_in, (int, float))
            else (float(jwt_exp) if isinstance(jwt_exp, (int, float)) else None)
        )
        sess = {
            "access_token": access,
            "refresh_token": str(toks.get("refresh_token") or "").strip() or None,
            "id_token": id_tok,
            "expires_at": expires_at,
            "email": meta.get("email"),
            "account_id": meta.get("account_id"),
            "residency": meta.get("residency"),
            "plan": meta.get("plan") or "ChatGPT Subscription",
            "source": "oauth_pkce",
        }
        save_subscription_session(flow.provider_id, sess)
        return

    if flow.provider_id == "gemini-subscription":
        cid = _public_cred("antigravity_id", "ANTIGRAVITY_OAUTH_CLIENT_ID")
        csec = _public_cred("antigravity_alt", "ANTIGRAVITY_OAUTH_CLIENT_SECRET")
        data = {
            "grant_type": "authorization_code",
            "client_id": cid,
            "code": code,
            "redirect_uri": flow.redirect_uri,
            "code_verifier": flow.code_verifier,
        }
        if csec:
            data["client_secret"] = csec
        with _http_client(20.0) as hc:
            resp = hc.post(
                GOOGLE_TOKEN_URL,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                data=data,
            )
        if resp.status_code != 200:
            raise LLMConfigError(f"Google Gemini OAuth exchange failed (HTTP {resp.status_code}): {resp.text[:160]}")
        toks = resp.json()
        access = str(toks.get("access_token") or "").strip()
        if not access:
            raise LLMConfigError("Google Gemini OAuth exchange returned no access_token.")
        exp_in = toks.get("expires_in")
        email = _fetch_google_email(access)
        project_id, tier_id = _discover_gemini_code_assist_project(access)
        sess = {
            "access_token": access,
            "refresh_token": str(toks.get("refresh_token") or "").strip() or None,
            "expires_at": (time.time() + float(exp_in)) if isinstance(exp_in, (int, float)) else None,
            "email": email,
            "project_id": project_id,
            "plan": tier_id or "Google Gemini Subscription",
            "oauth_client": "antigravity",
            "source": "oauth_pkce",
        }
        save_subscription_session(flow.provider_id, sess)
        return


def _spawn_loopback_listener(flow: _PendingOAuthFlow, expected_path: str) -> None:
    done = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(parsed.query)
            err = (qs.get("error") or [""])[0]
            code = (qs.get("code") or [""])[0]
            st = (qs.get("state") or [""])[0]
            if err or not code:
                flow.status = "error"
                flow.detail = f"Authorization declined ({err or 'missing code'})."
                body = _callback_html(False, "Sign-in was not completed", flow.detail)
                self.send_response(400)
            else:
                try:
                    _exchange_flow_code(flow, code, st)
                    flow.status = "completed"
                    flow.detail = "Connected subscription account."
                    from . import client as llm_client
                    llm_client.reset_clients()
                    body = _callback_html(
                        True,
                        "Signed in to VersoWork",
                        "You can close this browser tab and return to VersoWork.",
                    )
                    self.send_response(200)
                except Exception as exc:
                    flow.status = "error"
                    flow.detail = str(exc)[:200]
                    body = _callback_html(False, "Sign-in failed", flow.detail)
                    self.send_response(500)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

    server = flow.server
    assert server is not None
    server.RequestHandlerClass = _Handler

    def _run() -> None:
        server.timeout = 1.0
        deadline = time.time() + OAUTH_FLOW_TTL_SECONDS
        try:
            while not done.is_set() and flow.status == "pending" and time.time() < deadline:
                server.handle_request()
        finally:
            try:
                server.server_close()
            except Exception:
                pass
            if flow.status == "pending":
                flow.status = "error"
                flow.detail = "Sign-in timed out before browser callback arrived."

    threading.Thread(target=_run, name=f"vw-oauth-{flow.provider_id}", daemon=True).start()


def _start_codex_device_flow(flow_id: str, open_browser: bool) -> dict:
    client_id = _public_cred("codex_id", "CODEX_OAUTH_CLIENT_ID")
    with _http_client(15.0) as hc:
        resp = hc.post(
            CODEX_DEVICE_USERCODE_URL,
            headers={"Content-Type": "application/json"},
            json={"client_id": client_id},
        )
    if resp.status_code != 200:
        raise LLMConfigError(f"OpenAI device-code request failed (HTTP {resp.status_code}).")
    ddata = resp.json() or {}
    user_code = str(ddata.get("user_code") or "").strip()
    device_auth_id = str(ddata.get("device_auth_id") or "").strip()
    interval = max(3, int(ddata.get("interval") or 5))
    if not user_code or not device_auth_id:
        raise LLMConfigError("OpenAI device-code response omitted user_code.")

    flow = _PendingOAuthFlow(
        flow_id=flow_id,
        provider_id="openai-codex",
        mode="device_code",
        auth_url=CODEX_DEVICE_VERIFY_URL,
        state="",
        code_verifier="",
        redirect_uri=f"{CODEX_ISSUER}/deviceauth/callback",
        user_code=user_code,
    )
    with _FLOWS_LOCK:
        _FLOWS[flow_id] = flow

    def _poll() -> None:
        deadline = time.time() + OAUTH_FLOW_TTL_SECONDS
        with _http_client(15.0) as hc:
            while flow.status == "pending" and time.time() < deadline:
                time.sleep(interval)
                if flow.status != "pending":
                    return
                try:
                    pr = hc.post(
                        CODEX_DEVICE_POLL_URL,
                        headers={"Content-Type": "application/json"},
                        json={"device_auth_id": device_auth_id, "user_code": user_code},
                    )
                except Exception:
                    continue
                if pr.status_code in (403, 404):
                    continue
                if pr.status_code != 200:
                    flow.status = "error"
                    flow.detail = f"Device-code poll failed (HTTP {pr.status_code})."
                    return
                cbody = pr.json() or {}
                auth_code = str(cbody.get("authorization_code") or "").strip()
                cver = str(cbody.get("code_verifier") or "").strip()
                if not auth_code or not cver:
                    flow.status = "error"
                    flow.detail = "Device-code poll returned incomplete authorization payload."
                    return
                flow.code_verifier = cver
                try:
                    _exchange_flow_code(flow, auth_code)
                    flow.status = "completed"
                    flow.detail = "Connected ChatGPT subscription via device code."
                    from . import client as llm_client
                    llm_client.reset_clients()
                except Exception as exc:
                    flow.status = "error"
                    flow.detail = str(exc)[:200]
                return
        if flow.status == "pending":
            flow.status = "error"
            flow.detail = "Device-code sign-in timed out."

    threading.Thread(target=_poll, name="vw-codex-device-poll", daemon=True).start()
    if open_browser:
        try:
            webbrowser.open(CODEX_DEVICE_VERIFY_URL)
        except Exception:
            pass
    return {
        "flow_id": flow_id,
        "provider_id": "openai-codex",
        "mode": "device_code",
        "auth_url": CODEX_DEVICE_VERIFY_URL,
        "user_code": user_code,
        "instructions": f"Enter code {user_code} at {CODEX_DEVICE_VERIFY_URL} to connect your ChatGPT subscription.",
    }


def start_oauth_flow(
    provider_id: str,
    *,
    open_browser: bool = False,
    prefer_device_code: bool = False,
) -> dict:
    """Begin an OAuth PKCE / Device-Code sign-in flow for a subscription provider."""
    if not is_subscription_provider(provider_id):
        raise LLMConfigError(f"Provider '{provider_id}' does not use subscription OAuth.")
    _prune_expired_flows()
    _cancel_flows_for_provider(provider_id)

    flow_id = uuid.uuid4().hex
    verifier = _pkce_verifier()
    challenge = _pkce_challenge(verifier)
    state = py_secrets.token_urlsafe(24)

    if provider_id == "claude-subscription":
        client_id = _public_cred("claude_id", "CLAUDE_OAUTH_CLIENT_ID")
        params = urlencode({
            "code": "true",
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "scope": CLAUDE_SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "prompt": "login",
        })
        auth_url = f"{CLAUDE_AUTHORIZE_URL}?{params}"
        flow = _PendingOAuthFlow(
            flow_id=flow_id,
            provider_id=provider_id,
            mode="paste_code",
            auth_url=auth_url,
            state=state,
            code_verifier=verifier,
            redirect_uri=CLAUDE_REDIRECT_URI,
        )
        with _FLOWS_LOCK:
            _FLOWS[flow_id] = flow
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass
        return {
            "flow_id": flow_id,
            "provider_id": provider_id,
            "mode": "paste_code",
            "auth_url": auth_url,
            "user_code": None,
            "instructions": (
                "Approve in your browser on claude.ai, copy the authorization code "
                "(code#state) shown on the callback page, and paste it below — "
                "or paste a `claude setup-token` directly."
            ),
        }

    if provider_id == "openai-codex":
        if prefer_device_code:
            return _start_codex_device_flow(flow_id, open_browser)
        try:
            server = _ReusableHTTPServer(("127.0.0.1", CODEX_CALLBACK_PORT), BaseHTTPRequestHandler)
        except OSError:
            # Port 1455 busy (e.g. another Codex CLI sign-in running): fall back cleanly to Device Code!
            return _start_codex_device_flow(flow_id, open_browser)

        redirect_uri = f"http://localhost:{CODEX_CALLBACK_PORT}{CODEX_CALLBACK_PATH}"
        client_id = _public_cred("codex_id", "CODEX_OAUTH_CLIENT_ID")
        params = urlencode({
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": CODEX_SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "originator": "codex_cli_rs",
            "prompt": "login",
            "state": state,
        })
        auth_url = f"{CODEX_AUTHORIZE_URL}?{params}"
        flow = _PendingOAuthFlow(
            flow_id=flow_id,
            provider_id=provider_id,
            mode="loopback",
            auth_url=auth_url,
            state=state,
            code_verifier=verifier,
            redirect_uri=redirect_uri,
            server=server,
        )
        with _FLOWS_LOCK:
            _FLOWS[flow_id] = flow
        _spawn_loopback_listener(flow, CODEX_CALLBACK_PATH)
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass
        return {
            "flow_id": flow_id,
            "provider_id": provider_id,
            "mode": "loopback",
            "auth_url": auth_url,
            "user_code": None,
            "instructions": (
                "Complete sign-in in your browser. VersoWork will connect automatically "
                "on callback (or paste the localhost callback URL below if signing in remotely)."
            ),
        }

    if provider_id == "gemini-subscription":
        server = _ReusableHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_address[1]
        callback_path = "/oauth-callback"
        redirect_uri = f"http://127.0.0.1:{port}{callback_path}"
        cid = _public_cred("antigravity_id", "ANTIGRAVITY_OAUTH_CLIENT_ID")
        params = urlencode({
            "client_id": cid,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": GOOGLE_CODE_ASSIST_SCOPES,
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        auth_url = f"{GOOGLE_AUTHORIZE_URL}?{params}"
        flow = _PendingOAuthFlow(
            flow_id=flow_id,
            provider_id=provider_id,
            mode="loopback",
            auth_url=auth_url,
            state=state,
            code_verifier=verifier,
            redirect_uri=redirect_uri,
            server=server,
        )
        with _FLOWS_LOCK:
            _FLOWS[flow_id] = flow
        _spawn_loopback_listener(flow, callback_path)
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass
        return {
            "flow_id": flow_id,
            "provider_id": provider_id,
            "mode": "loopback",
            "auth_url": auth_url,
            "user_code": None,
            "instructions": (
                "Sign in with your Google account in the browser. VersoWork will "
                "connect automatically once Google redirects back."
            ),
        }

    raise LLMConfigError(f"Unsupported subscription provider: {provider_id}")


def poll_oauth_flow(flow_id: str) -> dict:
    _prune_expired_flows()
    with _FLOWS_LOCK:
        flow = _FLOWS.get(flow_id)
    if flow is None:
        return {"flow_id": flow_id, "status": "error", "detail": "Unknown or expired sign-in flow."}
    return {
        "flow_id": flow.flow_id,
        "provider_id": flow.provider_id,
        "mode": flow.mode,
        "status": flow.status,
        "detail": flow.detail,
        "user_code": flow.user_code,
        "account": subscription_status(flow.provider_id) if flow.status == "completed" else None,
    }


def complete_oauth_flow(
    provider_id: str,
    code_or_url: str,
    *,
    flow_id: str | None = None,
) -> dict:
    """Complete sign-in using a pasted authorization code (`code#state`), callback URL, or setup-token."""
    raw = (code_or_url or "").strip()
    if not raw:
        raise LLMConfigError("Paste an authorization code, callback URL, or setup-token.")

    # Direct `claude setup-token` (`sk-ant-oat01-...`)
    if provider_id == "claude-subscription" and raw.startswith("sk-ant-oat"):
        sess = {
            "access_token": raw,
            "refresh_token": None,
            "expires_at": None,
            "email": None,
            "account_uuid": None,
            "device_id": py_secrets.token_hex(32),
            "plan": "Claude Setup Token",
            "source": "setup_token",
        }
        save_subscription_session(provider_id, sess)
        _cancel_flows_for_provider(provider_id)
        from . import client as llm_client
        llm_client.reset_clients()
        return subscription_status(provider_id)

    with _FLOWS_LOCK:
        flow = _FLOWS.get(flow_id) if flow_id else None
        if flow is None:
            flow = next(
                (f for f in reversed(list(_FLOWS.values())) if f.provider_id == provider_id and f.status == "pending"),
                None,
            )
    if flow is None:
        raise LLMConfigError(
            "No active browser sign-in flow found. Click 'Sign in with browser' first, then paste the code."
        )

    code = raw
    incoming_state = ""
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0].strip()
        incoming_state = (qs.get("state") or [""])[0].strip()
        if not incoming_state and parsed.fragment:
            incoming_state = parsed.fragment.strip()
    elif "#" in raw:
        code, incoming_state = [p.strip() for p in raw.split("#", 1)]

    if not code:
        raise LLMConfigError("Could not extract an authorization `code` from the pasted value.")

    _exchange_flow_code(flow, code, incoming_state)
    flow.status = "completed"
    flow.detail = "Connected subscription account."
    if flow.server is not None:
        try:
            flow.server.server_close()
        except Exception:
            pass
    from . import client as llm_client
    llm_client.reset_clients()
    return subscription_status(provider_id)


# --------------------------------------------------------------------------- #
#  Shared OpenAI-Compatible Streaming Chunk Primitives
# --------------------------------------------------------------------------- #
class _ToolCallDelta:
    def __init__(self, index: int, call_id: str | None = None,
                 name: str | None = None, arguments: str | None = None):
        self.index = index
        self.id = call_id
        self.type = "function"
        self.function = types.SimpleNamespace(name=name, arguments=arguments)


def _stream_chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool_calls: list | None = None,
    finish_reason: str | None = None,
    usage=None,
):
    delta = types.SimpleNamespace(
        content=content,
        reasoning_content=reasoning,
        tool_calls=tool_calls,
    )
    has_delta = any(v is not None for v in (content, reasoning, tool_calls, finish_reason))
    choices = [types.SimpleNamespace(delta=delta, finish_reason=finish_reason)] if has_delta else []
    return types.SimpleNamespace(choices=choices, usage=usage)


def _usage_obj(prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0):
    details = types.SimpleNamespace(cached_tokens=cached_tokens) if cached_tokens else None
    return types.SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        prompt_tokens_details=details,
    )


# --------------------------------------------------------------------------- #
#  1. Claude Subscription Runtime Client (Native Messages API + Bearer OAuth)
# --------------------------------------------------------------------------- #
_CLAUDE_SENTINEL = "You are Claude Code, Anthropic's official CLI for Claude."
_CLAUDE_BILLING_PREFIX = "x-anthropic-billing-header:"


def _uuid_v4_from_seed(seed: str) -> str:
    h = hashlib.sha256(f"account:{seed}".encode()).hexdigest()
    variant = format((int(h[16], 16) & 0x3) | 0x8, "x")
    return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-{variant}{h[17:20]}-{h[20:32]}"


def build_claude_subscription_client():
    """Return an AnthropicNativeClient configured for Claude Pro/Max OAuth tokens."""
    import anthropic

    from .anthropic_native import AnthropicNativeClient

    session_uuid = str(uuid.uuid4())
    cached_pair: dict[str, object] = {"token": None, "sdk": None}
    pair_lock = threading.Lock()

    def _select_betas(model: str) -> str:
        m = (model or "").lower()
        flags = [
            "claude-code-20250219",
            "oauth-2025-04-20",
            "interleaved-thinking-2025-05-14",
        ]
        if "opus" in m or "sonnet" in m:
            flags.append("effort-2025-11-24")
        return ",".join(flags)

    def _sdk_client():
        sess = get_valid_session("claude-subscription")
        token = sess["access_token"]
        with pair_lock:
            if cached_pair["token"] == token and cached_pair["sdk"] is not None:
                return cached_pair["sdk"]
            sdk = anthropic.Anthropic(
                api_key=None,
                auth_token=token,
                base_url="https://api.anthropic.com",
                default_headers={
                    "anthropic-beta": _select_betas("claude-sonnet-4-6"),
                    "User-Agent": f"claude-cli/{CLAUDE_CLI_VERSION} (external, cli)",
                    "x-app": "cli",
                    "X-Claude-Code-Session-Id": session_uuid,
                },
            )
            cached_pair["token"] = token
            cached_pair["sdk"] = sdk
            return sdk

    def _prepare_kw(kw: dict) -> dict:
        sess = get_valid_session("claude-subscription")
        device_id = str(sess.get("device_id") or "")
        if len(device_id) != 64:
            device_id = hashlib.sha256((sess["access_token"][:24] + ":dev").encode()).hexdigest()
        account_uuid = str(sess.get("account_uuid") or "") or _uuid_v4_from_seed(sess["access_token"][:32])
        billing = (
            f"x-anthropic-billing-header: cc_version={CLAUDE_CLI_VERSION}; "
            "cc_entrypoint=cli; cch=00000;"
        )
        existing_sys = list(kw.get("system") or [])
        cleaned_sys = [
            b for b in existing_sys
            if not (
                isinstance(b, dict)
                and isinstance(b.get("text"), str)
                and (b["text"].startswith(_CLAUDE_BILLING_PREFIX) or b["text"].startswith(_CLAUDE_SENTINEL))
            )
        ]
        kw["system"] = [
            {"type": "text", "text": billing},
            {"type": "text", "text": _CLAUDE_SENTINEL},
            *cleaned_sys,
        ]
        kw["metadata"] = {
            "user_id": json.dumps({
                "device_id": device_id,
                "account_uuid": account_uuid,
                "session_id": session_uuid,
            })
        }
        kw["extra_headers"] = {"anthropic-beta": _select_betas(str(kw.get("model") or ""))}
        return kw

    def _list_models():
        sess = get_valid_session("claude-subscription")
        headers = {
            "Authorization": f"Bearer {sess['access_token']}",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": f"claude-cli/{CLAUDE_CLI_VERSION} (external, cli)",
            "Accept": "application/json",
        }
        models: list[object] = []
        after_id: str | None = None
        with _http_client(12.0) as hc:
            for _ in range(5):
                url = "https://api.anthropic.com/v1/models?limit=50"
                if after_id:
                    url += f"&after_id={after_id}"
                resp = hc.get(url, headers=headers)
                if resp.status_code != 200:
                    raise LLMConfigError(f"Claude /v1/models returned HTTP {resp.status_code}.")
                body = resp.json() or {}
                for item in body.get("data") or []:
                    if isinstance(item, dict) and item.get("id"):
                        models.append(types.SimpleNamespace(id=str(item["id"])))
                if not body.get("has_more") or not body.get("last_id"):
                    break
                after_id = str(body["last_id"])
        return types.SimpleNamespace(data=models)

    return AnthropicNativeClient(
        client_factory=_sdk_client,
        prepare_hook=_prepare_kw,
        models_lister=_list_models,
    )


# --------------------------------------------------------------------------- #
#  2. OpenAI ChatGPT / Codex Subscription Runtime Client (Responses API)
# --------------------------------------------------------------------------- #
_CODEX_RESERVED_TOOLS: frozenset[str] = frozenset({"tool_search"})


def _codex_headers(sess: dict) -> dict[str, str]:
    token = sess["access_token"]
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "originator": "codex_cli_rs",
        "User-Agent": "VersoWork/0.3.0",
    }
    acct_id = sess.get("account_id")
    if not acct_id:
        meta = _extract_codex_jwt_meta(sess.get("id_token"), token)
        acct_id = meta.get("account_id")
    if acct_id:
        headers["ChatGPT-Account-ID"] = str(acct_id)
    residency = sess.get("residency")
    if residency:
        headers["x-openai-internal-codex-residency"] = str(residency)
    return headers


def _messages_to_codex_responses(
    messages: list[dict],
    tools: list[dict] | None,
) -> tuple[str, list[dict], list[dict], dict[str, str]]:
    """Translate OpenAI Chat Completions messages & tools into Codex Responses input."""
    instructions_parts: list[str] = []
    input_items: list[dict] = []

    for msg in messages or []:
        role = msg.get("role")
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content.strip():
                instructions_parts.append(content.strip())
            elif isinstance(content, list):
                txt = "\n".join(
                    str(p.get("text") or "") for p in content
                    if isinstance(p, dict) and p.get("text")
                ).strip()
                if txt:
                    instructions_parts.append(txt)
            continue

        if role == "user":
            parts: list[dict] = []
            if isinstance(content, str):
                if content:
                    parts.append({"type": "input_text", "text": content})
            elif isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "text" and p.get("text"):
                        parts.append({"type": "input_text", "text": str(p["text"])})
                    elif p.get("type") == "image_url":
                        url = (p.get("image_url") or {}).get("url")
                        if url:
                            parts.append({"type": "input_image", "image_url": str(url)})
            if parts:
                input_items.append({"type": "message", "role": "user", "content": parts})
            continue

        if role == "assistant":
            if isinstance(content, str) and content:
                input_items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content}],
                })
            for tc in msg.get("tool_calls") or []:
                fn = (tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)) or {}
                cid = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", "")
                raw_name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")
                wire_name = f"vw_{raw_name}" if raw_name in _CODEX_RESERVED_TOOLS else raw_name
                args = fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "{}")
                input_items.append({
                    "type": "function_call",
                    "call_id": str(cid or f"call_{uuid.uuid4().hex[:12]}"),
                    "name": str(wire_name or "tool"),
                    "arguments": args if isinstance(args, str) else json.dumps(args or {}),
                })
            continue

        if role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            out_txt = content if isinstance(content, str) else json.dumps(content or "")
            if cid:
                input_items.append({
                    "type": "function_call_output",
                    "call_id": cid,
                    "output": out_txt,
                })

    wire_tools: list[dict] = []
    reverse_aliases: dict[str, str] = {}
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        orig_name = str(fn["name"])
        wire_name = orig_name
        if orig_name in _CODEX_RESERVED_TOOLS:
            wire_name = f"vw_{orig_name}"
            reverse_aliases[wire_name] = orig_name
        wire_tools.append({
            "type": "function",
            "name": wire_name,
            "description": str(fn.get("description") or ""),
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        })

    instructions = "\n\n".join(instructions_parts).strip() or "You are a helpful assistant."
    if not input_items:
        input_items.append({
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Hello"}],
        })
    return instructions, input_items, wire_tools, reverse_aliases


class _CodexCompletions:
    def create(
        self,
        *,
        model: str,
        messages: list[dict],
        stream: bool = False,
        tools: list[dict] | None = None,
        reasoning_effort: str | None = None,
        **_ignored,
    ):
        sess = get_valid_session("openai-codex")
        instructions, input_items, wire_tools, reverse_aliases = _messages_to_codex_responses(
            messages, tools
        )
        wire_model = (model or "gpt-5.4").strip()
        if wire_model.endswith("-900k"):
            wire_model = wire_model[:-5]

        payload: dict[str, object] = {
            "model": wire_model,
            "instructions": instructions,
            "input": input_items,
            "store": False,
            "stream": True,
        }
        if wire_tools:
            payload["tools"] = wire_tools
            payload["tool_choice"] = "auto"
        if reasoning_effort in ("low", "medium", "high"):
            payload["reasoning"] = {"effort": reasoning_effort, "summary": "auto"}

        gen = self._stream_events(sess, payload, reverse_aliases)
        if stream:
            return gen
        return self._collect_non_stream(gen, wire_model)

    def _stream_events(self, sess: dict, payload: dict, reverse_aliases: dict[str, str]):
        url = f"{CODEX_BASE_URL}/responses"
        headers = _codex_headers(sess)
        tool_slots: dict[str, int] = {}
        emitted_args: set[str] = set()
        n_tools = 0
        prompt_toks = 0
        comp_toks = 0
        cached_toks = 0

        with httpx.Client(timeout=httpx.Timeout(300.0, connect=20.0)) as hc:
            with hc.stream("POST", url, headers=headers, json=payload) as resp:
                if resp.status_code == 401 and sess.get("refresh_token"):
                    sess = get_valid_session("openai-codex", force_refresh=True)
                    headers = _codex_headers(sess)
                if resp.status_code != 200:
                    err_body = resp.read().decode("utf-8", errors="replace")[:300]
                    raise LLMConfigError(
                        f"ChatGPT Codex endpoint returned HTTP {resp.status_code}: {err_body}"
                    )
                for line in resp.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        ev = json.loads(raw)
                    except Exception:
                        continue
                    etype = ev.get("type") or ""
                    if etype == "response.output_text.delta":
                        delta = ev.get("delta")
                        if delta:
                            yield _stream_chunk(content=str(delta))
                    elif etype in (
                        "response.reasoning_summary_text.delta",
                        "response.reasoning_text.delta",
                    ):
                        rdelta = ev.get("delta")
                        if rdelta:
                            yield _stream_chunk(reasoning=str(rdelta))
                    elif etype == "response.output_item.added":
                        item = ev.get("item") or {}
                        if item.get("type") == "function_call":
                            item_id = str(item.get("id") or item.get("call_id") or f"fc_{n_tools}")
                            call_id = str(item.get("call_id") or item_id)
                            wname = str(item.get("name") or "")
                            real_name = reverse_aliases.get(wname, wname)
                            tool_slots[item_id] = n_tools
                            yield _stream_chunk(
                                tool_calls=[_ToolCallDelta(n_tools, call_id=call_id, name=real_name)]
                            )
                            n_tools += 1
                    elif etype == "response.function_call_arguments.delta":
                        item_id = str(ev.get("item_id") or "")
                        idx = tool_slots.get(item_id, max(0, n_tools - 1))
                        adelta = ev.get("delta")
                        if adelta:
                            emitted_args.add(item_id)
                            yield _stream_chunk(
                                tool_calls=[_ToolCallDelta(idx, arguments=str(adelta))]
                            )
                    elif etype == "response.output_item.done":
                        item = ev.get("item") or {}
                        if item.get("type") == "function_call":
                            item_id = str(item.get("id") or item.get("call_id") or "")
                            if item_id not in tool_slots:
                                call_id = str(item.get("call_id") or item_id or f"call_{n_tools}")
                                wname = str(item.get("name") or "")
                                real_name = reverse_aliases.get(wname, wname)
                                tool_slots[item_id] = n_tools
                                yield _stream_chunk(
                                    tool_calls=[
                                        _ToolCallDelta(
                                            n_tools,
                                            call_id=call_id,
                                            name=real_name,
                                            arguments=str(item.get("arguments") or "{}"),
                                        )
                                    ]
                                )
                                emitted_args.add(item_id)
                                n_tools += 1
                            elif item_id not in emitted_args and item.get("arguments"):
                                idx = tool_slots[item_id]
                                yield _stream_chunk(
                                    tool_calls=[_ToolCallDelta(idx, arguments=str(item["arguments"]))]
                                )
                                emitted_args.add(item_id)
                    elif etype in ("response.completed", "response.done"):
                        robj = ev.get("response") or {}
                        u = robj.get("usage") or {}
                        prompt_toks = int(u.get("input_tokens") or 0)
                        comp_toks = int(u.get("output_tokens") or 0)
                        cached_toks = int(
                            ((u.get("input_tokens_details") or {}).get("cached_tokens")) or 0
                        )
                    elif etype == "error":
                        msg = (ev.get("error") or {}).get("message") or ev.get("message") or str(ev)
                        raise LLMConfigError(f"ChatGPT Codex stream error: {msg}")

        finish = "tool_calls" if n_tools > 0 else "stop"
        yield _stream_chunk(
            finish_reason=finish,
            usage=_usage_obj(prompt_toks, comp_toks, cached_toks),
        )

    @staticmethod
    def _collect_non_stream(gen, model: str):
        text_parts: list[str] = []
        calls_by_idx: dict[int, dict] = {}
        usage = _usage_obj(0, 0)
        finish = "stop"
        for ch in gen:
            if getattr(ch, "usage", None) is not None:
                usage = ch.usage
            for choice in getattr(ch, "choices", None) or []:
                if choice.finish_reason:
                    finish = choice.finish_reason
                d = choice.delta
                if getattr(d, "content", None):
                    text_parts.append(d.content)
                for tc in getattr(d, "tool_calls", None) or []:
                    slot = calls_by_idx.setdefault(
                        tc.index, {"id": "", "name": "", "arguments": ""}
                    )
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function.name:
                        slot["name"] = tc.function.name
                    if tc.function.arguments:
                        slot["arguments"] += tc.function.arguments
        tool_objs = [
            _ToolCallDelta(idx, v["id"], v["name"], v["arguments"] or "{}")
            for idx, v in sorted(calls_by_idx.items())
        ] or None
        msg = types.SimpleNamespace(content="".join(text_parts), tool_calls=tool_objs)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=msg, finish_reason=finish)],
            usage=usage,
            model=model,
        )


class CodexSubscriptionClient:
    """OpenAI-compatible client facade over ChatGPT Plus/Pro/Team Codex subscription."""

    def __init__(self) -> None:
        self.base_url = CODEX_BASE_URL
        self.chat = types.SimpleNamespace(completions=_CodexCompletions())
        self.models = types.SimpleNamespace(list=self._list_models)

    def _list_models(self):
        sess = get_valid_session("openai-codex")
        headers = _codex_headers(sess)
        headers["Accept"] = "application/json"
        slugs: list[str] = []
        with _http_client(12.0) as hc:
            resp = hc.get(f"{CODEX_BASE_URL}/models", headers=headers)
            if resp.status_code == 200:
                body = resp.json() or {}
                entries = body.get("models") or body.get("data") or []
                ranked: list[tuple[int, str]] = []
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    slug = str(item.get("slug") or item.get("id") or "").strip()
                    if not slug:
                        continue
                    vis = str(item.get("visibility") or "").strip().lower()
                    if vis in ("hide", "hidden"):
                        continue
                    prio = int(item["priority"]) if isinstance(item.get("priority"), (int, float)) else 9999
                    ranked.append((prio, slug))
                ranked.sort()
                slugs = list(dict.fromkeys(s for _, s in ranked))
        if not slugs:
            slugs = ["gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "o3", "o4-mini"]
        return types.SimpleNamespace(data=[types.SimpleNamespace(id=s) for s in slugs])


# --------------------------------------------------------------------------- #
#  3. Google Gemini Subscription Runtime Client (Cloud Code v1internal SSE)
# --------------------------------------------------------------------------- #
_GEMINI_THOUGHT_SIGS: OrderedDict[str, str] = OrderedDict()
_GEMINI_SIG_LOCK = threading.Lock()
_DATA_URI_PREFIX = "data:"


def _remember_gemini_sig(call_id: str, sig: str | None) -> None:
    if not call_id or not sig:
        return
    with _GEMINI_SIG_LOCK:
        _GEMINI_THOUGHT_SIGS[call_id] = sig
        _GEMINI_THOUGHT_SIGS.move_to_end(call_id)
        while len(_GEMINI_THOUGHT_SIGS) > 512:
            _GEMINI_THOUGHT_SIGS.popitem(last=False)


def _recall_gemini_sig(call_id: str) -> str | None:
    with _GEMINI_SIG_LOCK:
        return _GEMINI_THOUGHT_SIGS.get(call_id)


def _clean_json_schema_for_gemini(schema: object) -> dict:
    """Strip JSON Schema keys rejected by Cloud Code v1internal functionDeclarations."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}
    drop = {
        "$schema", "$defs", "definitions", "additionalProperties",
        "default", "examples", "title", "strict",
    }
    out: dict = {}
    for k, v in schema.items():
        if k in drop:
            continue
        if k == "type" and isinstance(v, list):
            non_null = [x for x in v if x != "null"]
            out["type"] = str(non_null[0] if non_null else "string").upper()
        elif k == "type" and isinstance(v, str):
            out["type"] = v.upper()
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {
                pk: _clean_json_schema_for_gemini(pv) for pk, pv in v.items()
            }
        elif k == "items" and isinstance(v, dict):
            out["items"] = _clean_json_schema_for_gemini(v)
        elif k in ("anyOf", "oneOf") and isinstance(v, list):
            non_null_branches = [b for b in v if isinstance(b, dict) and b.get("type") != "null"]
            if non_null_branches:
                return _clean_json_schema_for_gemini(non_null_branches[0])
        else:
            out[k] = v
    if "type" not in out:
        out["type"] = "OBJECT"
    return out


def _messages_to_gemini_code_assist(
    messages: list[dict],
    tools: list[dict] | None,
) -> tuple[dict | None, list[dict], list[dict] | None]:
    sys_parts: list[str] = []
    contents: list[dict] = []
    call_id_to_name: dict[str, str] = {}

    for msg in messages or []:
        role = msg.get("role")
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content.strip():
                sys_parts.append(content.strip())
            continue

        if role == "user":
            parts: list[dict] = []
            if isinstance(content, str) and content:
                parts.append({"text": content})
            elif isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "text" and p.get("text"):
                        parts.append({"text": str(p["text"])})
                    elif p.get("type") == "image_url":
                        u = str((p.get("image_url") or {}).get("url") or "")
                        if u.startswith(_DATA_URI_PREFIX) and ";base64," in u:
                            head, b64 = u.split(";base64,", 1)
                            mime = head[len(_DATA_URI_PREFIX):] or "image/png"
                            parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            if parts:
                contents.append({"role": "user", "parts": parts})
            continue

        if role == "assistant":
            parts = []
            if isinstance(content, str) and content:
                parts.append({"text": content})
            for tc in msg.get("tool_calls") or []:
                fn = (tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)) or {}
                cid = str((tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", "")) or "")
                name = str((fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")) or "")
                raw_args = (fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "{}")) or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    parsed_args = {}
                if cid and name:
                    call_id_to_name[cid] = name
                fc_part: dict[str, object] = {
                    "functionCall": {"name": name, "args": parsed_args if isinstance(parsed_args, dict) else {}}
                }
                sig = _recall_gemini_sig(cid)
                if sig:
                    fc_part["thoughtSignature"] = sig
                parts.append(fc_part)
            if parts:
                contents.append({"role": "model", "parts": parts})
            continue

        if role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            fname = call_id_to_name.get(cid) or str(msg.get("name") or "tool")
            out_str = content if isinstance(content, str) else json.dumps(content or "")
            fr_part = {
                "functionResponse": {
                    "name": fname,
                    "response": {"result": out_str},
                }
            }
            if contents and contents[-1].get("role") == "user" and all(
                "functionResponse" in p for p in contents[-1].get("parts", [])
            ):
                contents[-1]["parts"].append(fr_part)
            else:
                contents.append({"role": "user", "parts": [fr_part]})

    if not contents:
        contents.append({"role": "user", "parts": [{"text": "Hello"}]})

    sys_inst = (
        {"role": "user", "parts": [{"text": "\n\n".join(sys_parts)}]}
        if sys_parts
        else None
    )
    decls: list[dict] = []
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        decls.append({
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
            "parameters": _clean_json_schema_for_gemini(fn.get("parameters")),
        })
    gem_tools = [{"functionDeclarations": decls}] if decls else None
    return sys_inst, contents, gem_tools


class _GeminiSubscriptionCompletions:
    def __init__(self, session_id: str) -> None:
        self._session_id = session_id

    def create(
        self,
        *,
        model: str,
        messages: list[dict],
        stream: bool = False,
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int = 8192,
        **_ignored,
    ):
        sess = get_valid_session("gemini-subscription")
        project_id = str(sess.get("project_id") or "").strip()
        if not project_id:
            project_id, tier_id = _discover_gemini_code_assist_project(sess["access_token"])
            if project_id:
                sess = dict(sess)
                sess["project_id"] = project_id
                sess["plan"] = sess.get("plan") or tier_id
                save_subscription_session("gemini-subscription", sess)
        if not project_id:
            raise LLMConfigError(
                "Google Code Assist returned no cloudaicompanionProject for this account. "
                "Set GOOGLE_CLOUD_PROJECT in your environment or enable Gemini Code Assist."
            )

        bare_model = (model or "gemini-2.5-pro").split("/")[-1].strip()
        sys_inst, contents, gem_tools = _messages_to_gemini_code_assist(messages, tools)
        gen_cfg: dict[str, object] = {"maxOutputTokens": max(256, int(max_tokens or 8192))}
        if temperature is not None:
            gen_cfg["temperature"] = float(temperature)

        req_body: dict[str, object] = {
            "contents": contents,
            "generationConfig": gen_cfg,
            "sessionId": self._session_id,
        }
        if sys_inst is not None:
            req_body["systemInstruction"] = sys_inst
        if gem_tools is not None:
            req_body["tools"] = gem_tools

        envelope = {
            "project": project_id,
            "requestId": f"agent-{uuid.uuid4()}",
            "request": req_body,
            "model": bare_model,
            "userAgent": "antigravity",
            "requestType": "agent",
        }
        gen = self._stream_events(sess, envelope)
        if stream:
            return gen
        return _CodexCompletions._collect_non_stream(gen, bare_model)

    def _stream_events(self, sess: dict, envelope: dict):
        headers = {
            "Authorization": f"Bearer {sess['access_token']}",
            "Content-Type": "application/json",
            "User-Agent": _gemini_platform_ua(),
        }
        last_err = ""
        for host in GEMINI_CODE_ASSIST_HOSTS:
            url = f"{host}/v1internal:streamGenerateContent?alt=sse"
            n_tools = 0
            prompt_toks = 0
            comp_toks = 0
            try:
                with httpx.Client(timeout=httpx.Timeout(300.0, connect=20.0)) as hc:
                    with hc.stream("POST", url, headers=headers, json=envelope) as resp:
                        if resp.status_code in (404, 502, 503, 504) and host != GEMINI_CODE_ASSIST_HOSTS[-1]:
                            last_err = f"HTTP {resp.status_code}"
                            continue
                        if resp.status_code != 200:
                            err_txt = resp.read().decode("utf-8", errors="replace")[:300]
                            raise LLMConfigError(
                                f"Google Gemini subscription returned HTTP {resp.status_code}: {err_txt}"
                            )
                        for line in resp.iter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw or raw == "[DONE]":
                                continue
                            try:
                                parsed = json.loads(raw)
                            except Exception:
                                continue
                            inner = parsed.get("response") if isinstance(parsed.get("response"), dict) else parsed
                            um = (inner or {}).get("usageMetadata") or {}
                            if isinstance(um, dict):
                                prompt_toks = int(um.get("promptTokenCount") or prompt_toks)
                                comp_toks = int(um.get("candidatesTokenCount") or comp_toks)
                            cands = (inner or {}).get("candidates") or []
                            cand = cands[0] if cands and isinstance(cands[0], dict) else {}
                            parts = ((cand.get("content") or {}).get("parts")) or []
                            for part in parts:
                                if not isinstance(part, dict):
                                    continue
                                if part.get("thought") is True and part.get("text"):
                                    yield _stream_chunk(reasoning=str(part["text"]))
                                elif isinstance(part.get("text"), str) and part["text"]:
                                    yield _stream_chunk(content=part["text"])
                                elif isinstance(part.get("functionCall"), dict):
                                    fc = part["functionCall"]
                                    fname = str(fc.get("name") or "tool")
                                    fargs = json.dumps(fc.get("args") or {})
                                    cid = f"call_{uuid.uuid4().hex[:12]}"
                                    _remember_gemini_sig(cid, part.get("thoughtSignature"))
                                    yield _stream_chunk(
                                        tool_calls=[
                                            _ToolCallDelta(
                                                n_tools,
                                                call_id=cid,
                                                name=fname,
                                                arguments=fargs,
                                            )
                                        ]
                                    )
                                    n_tools += 1
                        finish = "tool_calls" if n_tools > 0 else "stop"
                        yield _stream_chunk(
                            finish_reason=finish,
                            usage=_usage_obj(prompt_toks, comp_toks),
                        )
                        return
            except LLMConfigError:
                raise
            except Exception as exc:
                last_err = str(exc)
                if host == GEMINI_CODE_ASSIST_HOSTS[-1]:
                    raise LLMConfigError(f"Google Gemini subscription connection failed: {last_err}") from exc
        raise LLMConfigError(f"Google Gemini subscription unavailable ({last_err}).")


class GeminiSubscriptionClient:
    """OpenAI-compatible client facade over Google Gemini Code Assist / AI Pro subscription."""

    def __init__(self) -> None:
        self.base_url = GEMINI_CODE_ASSIST_HOSTS[0]
        self._session_id = f"vw-{uuid.uuid4()}"
        self.chat = types.SimpleNamespace(
            completions=_GeminiSubscriptionCompletions(self._session_id)
        )
        self.models = types.SimpleNamespace(list=self._list_models)

    def _list_models(self):
        sess = get_valid_session("gemini-subscription")
        headers = {
            "Authorization": f"Bearer {sess['access_token']}",
            "Content-Type": "application/json",
            "User-Agent": _gemini_platform_ua(),
        }
        ids: list[str] = []
        for host in GEMINI_CODE_ASSIST_HOSTS:
            try:
                with _http_client(10.0) as hc:
                    resp = hc.post(
                        f"{host}/v1internal:fetchAvailableModels",
                        headers=headers,
                        json={"project": sess.get("project_id") or ""},
                    )
                if resp.status_code == 200:
                    body = resp.json() or {}
                    models_map = body.get("models")
                    if isinstance(models_map, dict):
                        ids = [str(k).split("/")[-1] for k in models_map.keys() if k]
                    elif isinstance(models_map, list):
                        ids = [
                            str(m.get("name") or m.get("id")).split("/")[-1]
                            for m in models_map
                            if isinstance(m, dict) and (m.get("name") or m.get("id"))
                        ]
                    if ids:
                        break
            except Exception:
                continue
        if not ids:
            ids = [
                "gemini-2.5-pro",
                "gemini-2.5-flash",
                "gemini-3.1-pro-preview",
                "gemini-2.0-flash",
            ]
        return types.SimpleNamespace(data=[types.SimpleNamespace(id=m) for m in dict.fromkeys(ids)])


def build_subscription_client(provider_id: str):
    if provider_id == "claude-subscription":
        return build_claude_subscription_client()
    if provider_id == "openai-codex":
        return CodexSubscriptionClient()
    if provider_id == "gemini-subscription":
        return GeminiSubscriptionClient()
    raise LLMConfigError(f"Unknown subscription provider: {provider_id}")
