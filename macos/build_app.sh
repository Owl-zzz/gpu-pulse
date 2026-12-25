#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_NAME="GPU Pulse"
INSTALL_DIR="${1:-$HOME/Applications}"
APP_BUNDLE="$INSTALL_DIR/$APP_NAME.app"
BUILD_TMP="$PROJECT_DIR/run/build_app"

mkdir -p "$BUILD_TMP" "$INSTALL_DIR"
rm -rf "$APP_BUNDLE" "$BUILD_TMP/AppIcon.iconset"

mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

echo "[1/4] Generating app icon..."
ICON_PNG="$BUILD_TMP/icon_1024.png"
swift "$SCRIPT_DIR/make_icon.swift" "$ICON_PNG"

ICONSET="$BUILD_TMP/AppIcon.iconset"
mkdir -p "$ICONSET"
for sz in 16 32 128 256 512; do
  sips -z "$sz" "$sz" "$ICON_PNG" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
  sz2=$((sz * 2))
  sips -z "$sz2" "$sz2" "$ICON_PNG" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP_BUNDLE/Contents/Resources/AppIcon.icns"

echo "[2/4] Compiling native macOS Menu Bar app..."
swiftc -O \
  -framework AppKit \
  -framework Foundation \
  "$SCRIPT_DIR/GPUPulseApp.swift" \
  -o "$APP_BUNDLE/Contents/MacOS/GPUPulse"

echo "[3/4] Writing Info.plist..."
cat > "$APP_BUNDLE/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>GPUPulse</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.gpupulse.menubar</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>GPU Pulse</string>
  <key>CFBundleDisplayName</key>
  <string>GPU Pulse</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>GPUPulseProjectDir</key>
  <string>$PROJECT_DIR</string>
</dict>
</plist>
EOF

echo "[4/4] Ad-hoc codesigning bundle..."
codesign --force --deep --sign - "$APP_BUNDLE" >/dev/null 2>&1 || true

rm -rf "$BUILD_TMP"
echo "Built: $APP_BUNDLE"
