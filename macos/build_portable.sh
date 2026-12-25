#!/usr/bin/env bash
set -euo pipefail

# Build a self-contained macOS distribution zip (GPU Pulse.app with bundled backend).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DIST_DIR="$PROJECT_DIR/dist"
STAGE_DIR="$DIST_DIR/GPU-Pulse-macOS"
ARCH="$(uname -m)"
ZIP_PATH="$DIST_DIR/GPU-Pulse-macOS-${ARCH}.zip"

rm -rf "$STAGE_DIR" "$ZIP_PATH"
mkdir -p "$STAGE_DIR"

# Build GPU Pulse.app into staging folder
"$SCRIPT_DIR/build_app.sh" "$STAGE_DIR"

# Embed the zero-dependency Python backend directly inside GPU Pulse.app/Contents/Resources/app
EMBED_DIR="$STAGE_DIR/GPU Pulse.app/Contents/Resources/app"
mkdir -p "$EMBED_DIR"
cp -R "$PROJECT_DIR/server" "$EMBED_DIR/"
cp -R "$PROJECT_DIR/agent" "$EMBED_DIR/"
cp -R "$PROJECT_DIR/web" "$EMBED_DIR/"
cp "$PROJECT_DIR/gpu-pulse" "$EMBED_DIR/"
cp "$PROJECT_DIR/start.sh" "$EMBED_DIR/"
cp "$PROJECT_DIR/config.example.json" "$EMBED_DIR/"
chmod +x "$EMBED_DIR/gpu-pulse" "$EMBED_DIR/start.sh"

# Remove pycache if any
find "$EMBED_DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

# Point GPUPulseProjectDir inside the portable bundle to relative bundled resources
/usr/libexec/PlistBuddy -c "Set :GPUPulseProjectDir @BUNDLED@" "$STAGE_DIR/GPU Pulse.app/Contents/Info.plist"
codesign --force --deep --sign - "$STAGE_DIR/GPU Pulse.app" >/dev/null 2>&1 || true

cp "$PROJECT_DIR/README.md" "$STAGE_DIR/README.md"
(cd "$STAGE_DIR" && zip -qry "$ZIP_PATH" "GPU Pulse.app" "README.md")
echo "Built portable macOS archive: $ZIP_PATH"
