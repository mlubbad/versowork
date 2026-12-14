"""First-contact domain approval for the agent's ``web_fetch`` tool.

``web_fetch`` is the one agent tool whose destination is an arbitrary,
model-chosen URL, so it is the exfiltration path an injected prompt would use.
The agent loop gates the FIRST reach to a new hostname on user approval (reusing
the existing HITL ``approval_required`` / ``permissions.registry`` flow) and
remembers approvals PER PROJECT. Search / MCP / connectors go to fixed or
user-configured hosts, so they are deliberately NOT gated -- ``outbound_host``
returns ``None`` for them, which is the single place that defines the gated set.

Known limitation (tracked follow-up): approval covers the **initial** host only.
``web_fetch`` follows redirects, and a redirect to an unapproved host is still
re-checked for SSRF (``assert_public_url`` per hop) but NOT re-gated for domain
approval -- so an approved host carrying an open redirect can hand the request
to a host the user never approved. Closing this needs ``web_fetch`` to re-gate
each redirect hop against this registry (thread the project's approved set in
and refuse an unapproved cross-host hop). Until then, the gate is a first-hop
control, not a full egress allowlist.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

# Tools whose destination is agent-controlled and therefore domain-gated. Only
# web_fetch today; a set so adding one later is a one-line change.
_GATED_TOOLS = {"web_fetch"}

# Bucket for turns with no active project. The NUL prefix can't collide with a
# real project id (which is always a non-empty user/db string).
_NO_PROJECT = "\x00__no_project__"

_GOAL_URL_RE = re.compile(r"https?://[^\s<>'\"`)\]]+", re.IGNORECASE)


def _normalize_host(raw_url: str) -> str | None:
    url = (raw_url or "").strip().rstrip(".,;:!?")
    if not url:
        return None
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    return host.lower().rstrip(".")


def host_siblings(host: str) -> set[str]:
    """Pair apex <-> www.<apex> so approving ``www.kaggle.com`` also covers
    ``kaggle.com`` (and vice-versa) without over-approving arbitrary subdomains."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return set()
    out = {h}
    if h.startswith("www."):
        apex = h[4:]
        if "." in apex:
            out.add(apex)
    elif h.count(".") == 1:
        out.add(f"www.{h}")
    return out


def extract_goal_hosts(goal: str) -> set[str]:
    """Hostnames of explicit http(s):// URLs written directly in the user's goal."""
    hosts: set[str] = set()
    for match in _GOAL_URL_RE.findall(goal or ""):
        host = _normalize_host(match)
        if host:
            hosts |= host_siblings(host)
    return hosts


def outbound_host(tool_name: str, args: dict | None) -> str | None:
    """The hostname a gated tool call would contact, or ``None`` when this call
    isn't domain-gated (not a gated tool, or no parseable host in its args)."""
    if tool_name not in _GATED_TOOLS or not isinstance(args, dict):
        return None
    return _normalize_host(args.get("url") or "")


class EgressApprovalRegistry:
    """Which hostnames the user has approved, scoped per project.

    In-memory only (single-user desktop; mirrors ``permissions.registry``). Not
    persisted across restarts yet -- ``ApprovalRecord`` persistence is a later
    add. A ``None`` project key maps to one stable shared bucket, isolated from
    every concrete project id.
    """

    def __init__(self) -> None:
        self._approved: dict[str, set[str]] = {}

    @staticmethod
    def _key(project_key: str | None) -> str:
        return _NO_PROJECT if project_key is None else project_key

    def is_approved(self, project_key: str | None, host: str) -> bool:
        return host in self._approved.get(self._key(project_key), ())

    def approve(self, project_key: str | None, host: str) -> None:
        self._approved.setdefault(self._key(project_key), set()).update(host_siblings(host))

    def seed_goal_hosts(self, project_key: str | None, goal: str) -> set[str]:
        """Pre-approve hostnames of explicit http(s):// URLs typed by the user in `goal`."""
        hosts = extract_goal_hosts(goal)
        if hosts:
            self._approved.setdefault(self._key(project_key), set()).update(hosts)
        return hosts

    def approved_hosts(self, project_key: str | None) -> set[str]:
        """A snapshot copy of the project's approved hosts -- passed into
        web_fetch so it can re-gate redirect hops without touching this shared
        registry from the tool's worker thread."""
        return set(self._approved.get(self._key(project_key), ()))

    def reset(self) -> None:
        self._approved.clear()


registry = EgressApprovalRegistry()
