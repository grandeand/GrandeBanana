#!/bin/sh
# Install the GrandeBanana server as a launchd agent of the logged-in user (macOS).
# Run it from a Terminal window on the machine itself, not over SSH: the server has to live in the GUI session.
#   ./install-launchd.sh            label local.grandebanana, state in ./state
#   LABEL=com.example.banana GRANDEBANANA_STATE=/path/to/state ./install-launchd.sh
set -eu
DIR="$(cd "$(dirname "$0")" && pwd -P)"
LABEL="${LABEL:-local.grandebanana}"
STATE="${GRANDEBANANA_STATE:-$DIR/state}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
[ -x "$DIR/.venv/bin/python" ] || { echo "No venv: python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2; exit 1; }
mkdir -p "$STATE" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DIR/.venv/bin/python</string>
    <string>$DIR/grandebanana.py</string>
    <string>serve</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>GRANDEBANANA_STATE</key><string>$STATE</string></dict>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$STATE/server.log</string>
  <key>StandardErrorPath</key><string>$STATE/server.log</string>
</dict>
</plist>
PLIST
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed $PLIST; check with: $DIR/grandebanana status"
