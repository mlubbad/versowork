from __future__ import annotations

import time
from pathlib import Path

import pytest
from ocd_core import integrations, workspace_registry


def test_extract_html_meta_no_redos_on_large_spa_html() -> None:
    """Regression for SKY-1183: large Next.js/Docusaurus HTML with many <meta> tags and
    thousands of quotes in inline <script> previously hung _extract_html_meta() for >25m
    holding the CPython GIL inside sre_ucs2_match."""
    head = (
        "<html><head>"
        + "".join(f'<meta name="m{i}" content="val{i}">' for i in range(40))
        + '<meta content="Hermes Agent authoritative docs" name="description">'
        + '<meta property="og:description" content="Open-source autonomous agent runtime" />'
        + '<script type="application/ld+json">'
        + '{"@type":"TechArticle","articleBody":"Structured JSON-LD summary."}'
        + "</script>"
        + "</head>"
    )
    body = "<body><script>" + ('"key":"value",' * 30000) + "</script></body></html>"
    html_src = head + body
    assert len(html_src) > 400_000

    t0 = time.perf_counter()
    meta = integrations._extract_html_meta(html_src)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 150.0, f"_extract_html_meta took too long: {elapsed_ms:.1f}ms"
    assert "Hermes Agent authoritative docs" in meta
    assert "Open-source autonomous agent runtime" in meta
    assert "Structured JSON-LD summary." in meta


def test_serp_parsers_bounded_on_adversarial_markup() -> None:
    """_parse_ddg_html and _parse_bing_rss must finish in linear time even on malformed 300KB blobs."""
    bad_ddg = ('<a class="result__a" href="https://example.com">Title</a>' + ("x" * 20000)) * 15
    t0 = time.perf_counter()
    res_ddg = integrations._parse_ddg_html(bad_ddg, 5)
    assert (time.perf_counter() - t0) * 1000.0 < 150.0
    assert len(res_ddg) == 5

    bad_rss = (
        "<item><title>Doc</title><link>https://example.com/a</link>"
        + ("y" * 20000)
        + "<description>Fast summary</description></item>"
    ) * 10
    t1 = time.perf_counter()
    res_rss = integrations._parse_bing_rss(bad_rss, 5)
    assert (time.perf_counter() - t1) * 1000.0 < 150.0
    assert len(res_rss) == 1


def test_workspace_registry_resolves_github_url_to_existing_local_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for pasting https://github.com/<owner>/<repo> into CodeWorkspace opener."""
    store = tmp_path / "workspaces.json"
    fake_home = tmp_path / "home"
    local_repo = fake_home / "Projects" / "versowork-code"
    (local_repo / ".git").mkdir(parents=True)

    monkeypatch.setattr(workspace_registry, "_STORE", store)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    ws = workspace_registry.register("https://github.com/mlubbad/versowork")
    assert Path(ws["root"]) == local_repo.resolve()
