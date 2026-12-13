#!/usr/bin/env bash
# VersoWork macOS One-Line Verified Installer (Apple Silicon M1-M5 & Intel)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/mlubbad/versowork/main/scripts/install-macos.sh | bash
#
# Why this exists:
#   Open-source community builds signed ad-hoc (without a paid Apple Developer ID
#   notarization ticket) get flagged by Safari with `com.apple.quarantine`, which causes
#   macOS Gatekeeper on Apple Silicon to display '"VersoWork.app" is damaged'.
#   Fetching the release DMG via HTTPS + verifying its SHA-256 checksum + verifying
#   `codesign --verify --deep --strict` installs cleanly without browser quarantine.
set -euo pipefail

REPO="${VERSOWORK_REPO:-mlubbad/versowork}"
TAG="${VERSOWORK_VERSION:-latest}"
INSTALL_DIR="${VERSOWORK_INSTALL_DIR:-/Applications}"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "error: scripts/install-macos.sh only runs on macOS." >&2
  exit 1
fi

ARCH="$(uname -m)"
case "$ARCH" in
  arm64|aarch64) ASSET_ARCH="aarch64" ;;
  x86_64)        ASSET_ARCH="x64" ;;
  *)
    echo "error: unsupported macOS CPU architecture: $ARCH" >&2
    exit 1
    ;;
esac

API_URL="https://api.github.com/repos/${REPO}/releases/latest"
if [ "$TAG" != "latest" ]; then
  API_URL="https://api.github.com/repos/${REPO}/releases/tags/${TAG}"
fi

echo "==> Resolving VersoWork (${TAG}) for macOS (${ASSET_ARCH}) from ${REPO}..."
REL_JSON="$(curl -fsSL "$API_URL")"

PARSED="$(REL_JSON="$REL_JSON" python3 - "$ASSET_ARCH" <<'PY'
import json, os, sys

arch = sys.argv[1]
rel = json.loads(os.environ["REL_JSON"])
tag = rel.get("tag_name", "")
assets = rel.get("assets") or []
dmg = None
sums_url = ""
for a in assets:
    name = a.get("name", "")
    if name.endswith(f"_{arch}.dmg"):
        dmg = a
    elif name == "SHA256SUMS-macos.txt":
        sums_url = a.get("browser_download_url", "")

if not dmg and assets:
    for a in assets:
        if a.get("name", "").endswith(".dmg"):
            dmg = a
            break

if not dmg:
    sys.exit("error: no macOS .dmg asset found in release " + tag)

digest = (dmg.get("digest") or "")
sha = digest.split("sha256:", 1)[1] if digest.startswith("sha256:") else ""
print(f"{tag}\t{dmg['name']}\t{dmg['browser_download_url']}\t{sha}\t{sums_url}")
PY
)"

IFS=$'\t' read -r RESOLVED_TAG DMG_NAME DMG_URL EXPECTED_SHA SUMS_URL <<<"$PARSED"

WORK_DIR="$(mktemp -d -t versowork-install.XXXXXX)"
MNT_DIR="$WORK_DIR/mnt"
mkdir -p "$MNT_DIR"
cleanup() {
  hdiutil detach "$MNT_DIR" -quiet 2>/dev/null || true
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

echo "==> Downloading ${DMG_NAME} (${RESOLVED_TAG})..."
curl -fL --progress-bar "$DMG_URL" -o "$WORK_DIR/$DMG_NAME"

if [ -z "$EXPECTED_SHA" ] && [ -n "$SUMS_URL" ]; then
  EXPECTED_SHA="$(curl -fsSL "$SUMS_URL" | awk -v f="$DMG_NAME" '$2 == f {print $1}')"
fi

ACTUAL_SHA="$(shasum -a 256 "$WORK_DIR/$DMG_NAME" | awk '{print $1}')"
if [ -n "$EXPECTED_SHA" ]; then
  if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
    echo "error: SHA-256 mismatch for ${DMG_NAME}" >&2
    echo "  expected: $EXPECTED_SHA" >&2
    echo "  actual:   $ACTUAL_SHA" >&2
    exit 1
  fi
  echo "==> SHA-256 verified (${ACTUAL_SHA})"
else
  echo "==> Downloaded SHA-256: ${ACTUAL_SHA}"
fi

echo "==> Mounting ${DMG_NAME}..."
hdiutil attach "$WORK_DIR/$DMG_NAME" -nobrowse -readonly -quiet -mountpoint "$MNT_DIR"

if [ ! -d "$MNT_DIR/VersoWork.app" ]; then
  echo "error: VersoWork.app not found inside mounted DMG" >&2
  exit 1
fi

DEST="$INSTALL_DIR/VersoWork.app"
if pgrep -f "$DEST/Contents/MacOS/" >/dev/null 2>&1; then
  echo "==> Closing running VersoWork instance..."
  osascript -e 'tell application "VersoWork" to quit' 2>/dev/null || true
  sleep 1
  pkill -TERM -f "$DEST/Contents/MacOS/" 2>/dev/null || true
  sleep 1
fi

echo "==> Installing to ${DEST}..."
rm -rf "$DEST"
ditto "$MNT_DIR/VersoWork.app" "$DEST"
xattr -cr "$DEST" 2>/dev/null || true

# Ensure inner sidecars + bundle carry a valid deep ad-hoc seal if installing an older v0.2.0 DMG
if ! codesign --verify --deep --strict "$DEST" >/dev/null 2>&1; then
  echo "==> Repairing local ad-hoc bundle signature..."
  for bin in "$DEST/Contents/MacOS/"*; do
    [ -f "$bin" ] && codesign --force --sign - "$bin" >/dev/null 2>&1 || true
  done
  codesign --force --deep --sign - "$DEST"
fi

codesign --verify --deep --strict "$DEST"
echo "==> Bundle signature verified: $DEST"

if [ "${VERSOWORK_NO_OPEN:-0}" != "1" ]; then
  echo "==> Launching VersoWork..."
  open -a "$DEST"
fi

echo "==> Done! VersoWork ${RESOLVED_TAG} is installed at ${DEST}"
