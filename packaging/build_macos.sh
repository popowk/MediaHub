#!/bin/bash
set -euo pipefail
PAYLOAD="$1"
OUTPUT="$2"
ARCHIVE="$3"
HERE="$(cd "$(dirname "$0")" && pwd)"
APPDIR="$(mktemp -d)"
trap 'rm -rf "$APPDIR"' EXIT
APP="$APPDIR/MediaHub.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/payload"
ditto "$PAYLOAD" "$APP/Contents/Resources/payload"
cp "$ARCHIVE" "$APP/Contents/Resources/mediahub-source.zip"
python3 -c 'from PIL import Image; import sys; im=Image.open(sys.argv[1]).convert("RGBA"); im.resize((1024,1024),Image.Resampling.LANCZOS).save(sys.argv[2],format="ICNS")' "$PAYLOAD/mediahub/app.ico" "$APP/Contents/Resources/MediaHub.icns"
cp "$HERE/macos-launch.sh" "$APP/Contents/MacOS/MediaHub"
chmod +x "$APP/Contents/MacOS/MediaHub" "$APP/Contents/Resources/payload/setup.command"
VERSION="$(python3 -c 'import json,re,sys; tag=json.load(open(sys.argv[1]))["tag"]; print(re.fullmatch(r"v(\d+\.\d+\.\d+)(?:-dev(?:\.[0-9a-f]{12})?)?",tag).group(1))' "$PAYLOAD/release-info.json")"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.mediahub.local</string>
<key>CFBundleName</key><string>MediaHub</string>
<key>CFBundleExecutable</key><string>MediaHub</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleIconFile</key><string>MediaHub.icns</string>
<key>LSUIElement</key><true/>
<key>CFBundleShortVersionString</key><string>$VERSION</string>
<key>CFBundleVersion</key><string>$VERSION</string>
</dict></plist>
PLIST
plutil -lint "$APP/Contents/Info.plist"
[[ "$( /usr/libexec/PlistBuddy -c 'Print :LSUIElement' "$APP/Contents/Info.plist")" == true ]]
codesign --force --sign - "$APP"
hdiutil create -volname MediaHub -srcfolder "$APPDIR" -format UDZO -ov "$OUTPUT"
hdiutil verify "$OUTPUT"
