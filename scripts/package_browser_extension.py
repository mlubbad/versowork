#!/usr/bin/env python3
"""Deterministic packager for VersoWork Browser Companion (Chromium MV3 + Firefox MV3).

Produces store-ready ZIP bundles under dist/extensions/ excluding .git, CHROMEWEBSTORE.md,
and OS metadata files.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = REPO_ROOT / "browser-extension"
OUT_DIR = REPO_ROOT / "dist" / "extensions"

RUNTIME_FILES = [
    "icons/icon-16.png",
    "icons/icon-32.png",
    "icons/icon-48.png",
    "icons/icon-128.png",
    "service-worker.js",
    "content/agent-dom.js",
    "sidepanel/sidepanel.html",
    "sidepanel/sidepanel.css",
    "sidepanel/sidepanel.js",
]


def build_bundles() -> dict[str, Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    manifest_chr = json.loads((EXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    version = manifest_chr["version"]

    outputs: dict[str, Path] = {}
    for target, manifest_src in (
        ("chromium", EXT_DIR / "manifest.json"),
        ("firefox", EXT_DIR / "manifest.firefox.json"),
    ):
        zip_path = OUT_DIR / f"versowork-browser-extension-{target}-v{version}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(manifest_src, arcname="manifest.json")
            for rel in RUNTIME_FILES:
                src = EXT_DIR / rel
                if not src.is_file():
                    raise FileNotFoundError(f"Missing required extension asset: {src}")
                zf.write(src, arcname=rel)
        outputs[target] = zip_path
        print(f"Built {target}: {zip_path} ({zip_path.stat().st_size:,} bytes)")
    return outputs


if __name__ == "__main__":
    build_bundles()
