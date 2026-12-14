"""Global app settings (the Customize page) shared by both app surfaces.

Moved verbatim from legacy_frontend/core.py so the FastAPI backend and the
Reflex frontend read/write the same on-disk settings.json. Behavior parity is
the contract — do NOT change the logic. Constants come from ocd_core.config:
SETTINGS_FILE / DEFAULT_SETTINGS / EFFORT_LEVELS.
"""
from __future__ import annotations

import contextlib
import json

from . import config, jsonstore

# Enumerated settings and their allowed values. A value outside its enum — a corrupt
# file, a stale client, a hand-edit — must never persist or propagate: it silently
# falls into downstream else-branches (e.g. an unknown permission_mode would be
# treated as "not auto"). get/save clamp every one of these back to its default.
_ENUMS: dict[str, tuple] = {}


def _enums() -> dict[str, tuple]:
    if not _ENUMS:
        _ENUMS.update({
            "effort": tuple(config.EFFORT_LEVELS),
            "theme": config.THEME_CHOICES,
            "search_provider": config.SEARCH_PROVIDERS,
            "code_execution": config.CODE_EXECUTION_MODES,
            "permission_mode": config.PERMISSION_MODE_CHOICES,
            "opik_mode": config.OPIK_MODES,
            "browser_site_policy": config.BROWSER_SITE_POLICIES,
        })
    return _ENUMS


def _clamp_enums(s: dict) -> dict:
    for key, allowed in _enums().items():
        if s.get(key) not in allowed:
            s[key] = config.DEFAULT_SETTINGS[key]
    return s


def _migrate_retired_models(s: dict) -> dict:
    """Self-heal persisted settings referencing retired NVIDIA NIM EOL model ids
    (HTTP 410 Gone) so upgraded installations work out-of-the-box without manual edits."""
    from .llm.providers import RETIRED_NVIDIA_MODELS, get_provider

    nim_default = get_provider("nvidia").default_model or config.AGENT_MODEL
    prov = (s.get("provider") or "nvidia").strip()
    if prov == "nvidia" and s.get("model") in RETIRED_NVIDIA_MODELS and nim_default not in RETIRED_NVIDIA_MODELS:
        s["model"] = nim_default
    for list_key in ("visible_models", "custom_models"):
        mapping = s.get(list_key)
        if isinstance(mapping, dict) and isinstance(mapping.get("nvidia"), list):
            cleaned = [m for m in mapping["nvidia"] if m not in RETIRED_NVIDIA_MODELS]
            if cleaned != mapping["nvidia"]:
                s[list_key] = {**mapping, "nvidia": cleaned}
    return s


def _settings_path():
    """The settings file for the current workspace. Local-first / flag-off and the `local`
    workspace use the historical ``settings.json`` (byte-for-byte); a non-local tenant gets
    a sibling ``settings.<workspace>.json`` so tenants can't read each other's model/keys/
    automation config. Mirrors the NULL-row-belongs-to-`local` rule of SQL tenancy."""
    base = config.SETTINGS_FILE
    from . import tenancy
    ns = tenancy.namespace()
    if not ns:
        return base
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in ns)
    return base.with_name(f"{base.stem}.{safe}{base.suffix}")


def get_settings() -> dict:
    s = dict(config.DEFAULT_SETTINGS)
    path = _settings_path()
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # Backward-compat: older files stored "reasoning_level".
                if "effort" not in data and "reasoning_level" in data:
                    data["effort"] = data["reasoning_level"]
                s.update({k: v for k, v in data.items() if k in config.DEFAULT_SETTINGS})
    except Exception:
        pass
    return _migrate_retired_models(_clamp_enums(s))


def save_settings(values: dict) -> dict:
    s = get_settings()
    values = dict(values)
    if "profile" in values:
        from . import profile
        values["profile"] = profile.sanitize(values.get("profile"))
    s.update({k: v for k, v in values.items() if k in config.DEFAULT_SETTINGS})
    _migrate_retired_models(_clamp_enums(s))  # never persist an out-of-enum or retired EOL model
    # Atomic write (temp file + os.replace): a crash mid-write can never truncate
    # settings.json to invalid JSON, which get_settings() would silently reset to
    # defaults — wiping the user's model/provider/keys/automation config.
    with contextlib.suppress(Exception):
        jsonstore.save_json(_settings_path(), s)
    return s
