#!/bin/bash
# Installs Home remote for the current macOS user and starts it at login.
#   ./install.sh              install or update, then offer to test the devices
#   ./install.sh --uninstall  stop it and remove it, with its saved schedules
set -euo pipefail
cd "$(dirname "$0")"

LABEL="com.homeremote.server"
# macOS keeps login items out of Documents, Desktop and Downloads, so the server
# runs from a copy here. No admin rights are used and nothing else is changed.
APP="${HOME:?}/Library/Application Support/HomeRemote"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/HomeRemote.log"
DOMAIN="gui/$(id -u)"

if [ "$(uname)" != "Darwin" ]; then
  echo "This installer is for macOS." >&2
  exit 1
fi

stop_server() {
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || return 0
    sleep 1
  done
}

if [ "${1:-}" = "--uninstall" ]; then
  stop_server
  rm -f "$PLIST" "$LOG"
  rm -rf "${APP:?}"
  echo "Removed, including saved schedules. config.json in this folder was kept."
  exit 0
fi

# Which python3 is there? Apple's is only a stub until its developer tools are in.
PYTHON=""
CANDIDATES="$(command -v python3 || true)"
if xcode-select -p >/dev/null 2>&1; then
  CANDIDATES="/usr/bin/python3
$CANDIDATES"
fi
while IFS= read -r candidate; do
  if [ -z "$candidate" ]; then continue; fi
  if [ "$candidate" = /usr/bin/python3 ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
    PYTHON="$candidate"
    break
  fi
done <<< "$CANDIDATES"
if [ -z "$PYTHON" ]; then
  echo "Python 3.9 or later is missing. Accept the \"command line developer tools\"" >&2
  echo "window that opens, wait for it to finish, then run this again." >&2
  xcode-select --install 2>/dev/null || true
  exit 1
fi
echo "Using $PYTHON ($("$PYTHON" -V 2>&1))"

umask 077
if [ ! -f config.json ]; then
  if [ -f "$APP/config.json" ]; then
    cp "$APP/config.json" config.json
  else
    read -r -p "Hue Bridge IP address: " BRIDGE_IP
    read -r -p "Hue API username: " HUE_USERNAME
    read -r -p "Wemo IP address: " WEMO_IP
    "$PYTHON" - "$BRIDGE_IP" "$HUE_USERNAME" "$WEMO_IP" <<'PY'
import json, sys
bridge, username, plug = (value.strip() for value in sys.argv[1:])
with open("config.json", "w") as f:
    json.dump({"hue": {"bridge_ip": bridge, "username": username},
               "wemo": {"ip": plug}, "port": 8190}, f, indent=2)
PY
  fi
fi
chmod 600 config.json
export PYTHONDONTWRITEBYTECODE=1
PORT="$("$PYTHON" -c '
import sys, server
try:
    print(server.load_config()["port"])
except server.ConfigError as e:
    sys.exit("Config problem: %s. Fix or delete config.json and try again." % e)')"

stop_server
mkdir -p "$APP/static" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cp common.py hue.py wemo.py wemo_rules.py server.py live_test.py config.json "$APP/"
cp static/* "$APP/static/"

"$PYTHON" - "$PLIST" "$LABEL" "$PYTHON" "$APP" "$LOG" <<'PY'
import plistlib, sys
path, label, python, app, log = sys.argv[1:]
with open(path, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [python, app + "/server.py"],
        "WorkingDirectory": app,
        "EnvironmentVariables": {"PYTHONDONTWRITEBYTECODE": "1"},
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
PY
chmod 644 "$PLIST"
launchctl enable "$DOMAIN/$LABEL"
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed. It starts automatically at login."
echo

RESULT=0
"$PYTHON" "$APP/live_test.py" || RESULT=1
if [ "$RESULT" -ne 0 ]; then
  echo
  echo "If a device couldn't be reached, open System Settings > Privacy & Security >"
  echo "Local Network, allow Python, then run this again. Log: $LOG"
fi

ADDRESS="$(cd "$APP" && "$PYTHON" -c '
import server
print(server.lan_address(server.load_config()) or "")')"
echo
echo "On your iPhone, on the same Wi-Fi, open this in Safari:"
echo
echo "    http://$(scutil --get LocalHostName).local:$PORT/"
echo
if [ -n "$ADDRESS" ]; then
  echo "If that name doesn't load: http://$ADDRESS:$PORT/"
fi
echo "Then tap Share > Add to Home Screen."
exit "$RESULT"
