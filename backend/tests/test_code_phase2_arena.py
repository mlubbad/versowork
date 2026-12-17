"""Slice 3 tests (SKY-1178): 2-Contender Compare Solutions Arena in Isolated Worktrees,
Strict Merit-Only Ranking (0-edit & test-failing contenders never ranked/crowned),
and One-Click Adoption into Per-Hunk ProposalStore."""
from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

from app.main import app
from fastapi.testclient import TestClient
from ocd_core import config, llm
from ocd_core import workspace_registry as wr
from ocd_core.testing import LoopbackLLMServer, build_py_repo


def _isolate(monkeypatch, tmp_path: Path) -> Path:
    appdata = tmp_path / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "REPO_ROOT", appdata)
    monkeypatch.setattr(wr, "_STORE", appdata / "workspaces.json")
    return appdata


def test_arena_merit_ranking_prefers_passing_surgical_diff_and_stages_proposal(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "py_arena"
    build_py_repo(repo, init_git=True)
    orig_calc = (repo / "src" / "calc.py").read_text(encoding="utf-8")

    # Contender B: External CLI producing a bloated 12-line valid fix that passes tests
    bloated_cli = tmp_path / "bloated_cli.py"
    bloated_cli.write_text(
        f"#!{sys.executable}\n"
        "import pathlib\n"
        "p = pathlib.Path('src/calc.py')\n"
        "txt = p.read_text('utf-8')\n"
        "extra = '\\n# bloat1\\n# bloat2\\n# bloat3\\n# bloat4\\n# bloat5\\n# bloat6\\n# bloat7\\n# bloat8\\n'\n"
        "p.write_text(txt.replace('if rate < 0 or rate > 1:', 'if amount < 0:\\n        raise ValueError(\"neg\")\\n    if rate < 0 or rate > 1:') + extra, 'utf-8')\n"
        "print('BLOATED_FIX_DONE')\n",
        encoding="utf-8",
    )
    bloated_cli.chmod(bloated_cli.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv(
        "OCD_EXTERNAL_CLI_ADAPTERS",
        json.dumps({
            "bloated-cli": {
                "label": "Bloated CLI",
                "binary": str(bloated_cli),
                "argv_template": [str(bloated_cli), "{goal}"],
            }
        }),
    )

    with LoopbackLLMServer() as srv:
        monkeypatch.setenv("LLM_PROVIDER", "vllm")
        monkeypatch.setenv("LLM_BASE_URL", srv.base_url)
        llm.reset_clients()

        # Contender A: Loopback model proposing a clean 2-line surgical fix via propose_patch
        srv.queue_tool_call(
            "propose_patch",
            {
                "summary": "Surgical non-negative amount check",
                "edits": [
                    {
                        "op": "modify",
                        "path": "src/calc.py",
                        "old_text": "    if rate < 0 or rate > 1:",
                        "new_text": "    if amount < 0:\n        raise ValueError(\"amount must be >= 0\")\n    if rate < 0 or rate > 1:",
                    }
                ],
            },
        )
        srv.queue_text("Applied surgical 2-line validation.")

        client = TestClient(app)
        wid = client.post("/harness/workspaces", json={"root": str(repo)}).json()["id"]

        res = client.post(
            f"/harness/workspaces/{wid}/arena",
            json={
                "goal": "Reject negative discount amounts",
                "contenders": [
                    {"kind": "model", "label": "Surgical Loopback", "provider": "vllm", "model": "loopback-coder-v1"},
                    {"kind": "external_cli", "label": "Bloated CLI", "harness_id": "bloated-cli"},
                ],
                "wait": True,
            },
        )
        assert res.status_code == 200, res.text
        arena = res.json()
        assert arena["status"] == "completed"
        assert arena["verdict"] == "merit_winner_selected"
        assert arena["winner_id"] == "c1"

        c1 = next(c for c in arena["contenders"] if c["id"] == "c1")
        c2 = next(c for c in arena["contenders"] if c["id"] == "c2")
        assert c1["merit_qualified"] is True and c1["rank"] == 1
        assert c2["merit_qualified"] is True and c2["rank"] == 2
        assert c1["stats"]["total_delta_lines"] < c2["stats"]["total_delta_lines"]

        # Primary repository MUST still be untouched!
        assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == orig_calc
        assert client.get(f"/harness/workspaces/{wid}/worktrees").json()["worktrees"] == []

        # Adopt Winner c1 into ProposalStore for Per-Hunk review
        adopted = client.post(f"/harness/workspaces/{wid}/arena/{arena['id']}/adopt/c1")
        assert adopted.status_code == 200, adopted.text
        prop = adopted.json()["proposal"]
        assert prop["files"][0]["path"] == "src/calc.py"


def test_arena_disqualifies_failing_and_zero_edit_contenders_never_faking_a_winner(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    repo = tmp_path / "py_arena_fail"
    build_py_repo(repo, init_git=True)

    # CLI 1 breaks discount_price so existing tests FAIL
    breaking_cli = tmp_path / "breaking_cli.py"
    breaking_cli.write_text(
        f"#!{sys.executable}\n"
        "import pathlib\n"
        "p = pathlib.Path('src/calc.py')\n"
        "p.write_text(p.read_text('utf-8').replace('1.0 - rate', '999.0'), 'utf-8')\n",
        encoding="utf-8",
    )
    breaking_cli.chmod(breaking_cli.stat().st_mode | stat.S_IXUSR)

    # CLI 2 produces 0 edits
    noop_cli = tmp_path / "noop_cli.py"
    noop_cli.write_text(f"#!{sys.executable}\nprint('I did nothing')\n", encoding="utf-8")
    noop_cli.chmod(noop_cli.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv(
        "OCD_EXTERNAL_CLI_ADAPTERS",
        json.dumps({
            "breaking-cli": {"label": "Alpha Breaking", "binary": str(breaking_cli), "argv_template": [str(breaking_cli), "{goal}"]},
            "noop-cli": {"label": "Beta Noop", "binary": str(noop_cli), "argv_template": [str(noop_cli), "{goal}"]},
        }),
    )

    client = TestClient(app)
    wid = client.post("/harness/workspaces", json={"root": str(repo)}).json()["id"]
    arena = client.post(
        f"/harness/workspaces/{wid}/arena",
        json={
            "goal": "Fix discount bug",
            "contenders": [
                {"kind": "external_cli", "label": "Alpha Breaking", "harness_id": "breaking-cli"},
                {"kind": "external_cli", "label": "Beta Noop", "harness_id": "noop-cli"},
            ],
            "wait": True,
        },
    ).json()

    # Merit-Only Podium Rule: neither passed verification -> winner_id MUST be None!
    assert arena["winner_id"] is None
    assert arena["verdict"] == "awaiting_qualified_solution"
    for c in arena["contenders"]:
        assert c["merit_qualified"] is False
        assert c["rank"] is None
