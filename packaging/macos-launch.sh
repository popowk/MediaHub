#!/bin/bash
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PAYLOAD="$HERE/../Resources/payload"
DEST="$HOME/Library/Application Support/MediaHub"
mkdir -p "$(dirname "$DEST")"
if [ ! -e "$DEST" ]; then
  TEMP="$(mktemp -d "$(dirname "$DEST")/.mediahub-install.XXXXXX")"
  trap 'rm -rf "$TEMP"' EXIT
  ditto "$PAYLOAD" "$TEMP"
  chmod +x "$TEMP/setup.command" "$TEMP/start.sh"
  mv -n "$TEMP" "$DEST"
fi
if [ ! -f "$DEST/setup.command" ]; then
  osascript -e 'display alert "MediaHub" message "Existing install is incomplete. Please inspect the application data folder before reinstalling."'
  exit 1
fi
chmod +x "$DEST/setup.command"
open -a Terminal "$DEST/setup.command"
