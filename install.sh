#!/bin/bash
# Installs the lamp remote for the current macOS user and starts it at login.
#   ./install.sh              install or update, then test on the real lamps
#   ./install.sh --no-test    the same, without touching the lamps
#   ./install.sh --uninstall  stop it and remove it
set -euo pipefail
cd "$(dirname "$0")"

LABEL="com.lampremote.server"
# macOS blocks login items from reading Documents, Desktop and Downloads, so the
# server runs from a copy here and this folder can live anywhere.
APP="$HOME/Library/Application Support/LampRemote"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/LampRemote.log"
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
  rm -rf "$APP"
  echo "Removed. config.json in this folder was kept."
  exit 0
fi

# Apple's python3 is only a stub until the Command Line Tools are installed.
if xcode-select -p >/dev/null 2>&1 && /usr/bin/python3 -c '' 2>/dev/null; then
  PYTHON=/usr/bin/python3
else
  PYTHON="$(command -v python3 || true)"
  if [ -z "$PYTHON" ] || [ "$PYTHON" = /usr/bin/python3 ]; then
    echo "Python 3 is missing. Accept the \"command line developer tools\" window that" >&2
    echo "opens, wait for it to finish, then run this installer again." >&2
    xcode-select --install 2>/dev/null || true
    exit 1
  fi
fi
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || {
  echo "Python 3.9 or later is needed." >&2
  exit 1
}

umask 077
if [ ! -f config.json ]; then
  if [ -f "$APP/config.json" ]; then
    cp "$APP/config.json" config.json     # updating from a fresh download
  else
    "$PYTHON" configure.py || { echo "Not installed." >&2; exit 1; }
  fi
fi
chmod 600 config.json
PORT="$("$PYTHON" -c '
import sys, server
try:
    print(server.load_config()["port"])
except server.ConfigError as e:
    sys.exit("Config problem: %s" % e)')"

stop_server
mkdir -p "$APP/static" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cp server.py live_test.py config.json "$APP/"
cp static/* "$APP/static/"

"$PYTHON" - "$PLIST" "$LABEL" "$PYTHON" "$APP" "$LOG" <<'PY'
import plistlib, sys
path, label, python, app, log = sys.argv[1:]
with open(path, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [python, app + "/server.py"],
        "WorkingDirectory": app,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
PY
chmod 644 "$PLIST"
launchctl enable "$DOMAIN/$LABEL"
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed. The server starts automatically at login."
echo

RESULT=0
if [ "${1:-}" != "--no-test" ]; then
  echo "Testing on the real lamps. They will change brightness for about 45 seconds."
  "$PYTHON" "$APP/live_test.py" || RESULT=1
  if [ "$RESULT" -ne 0 ]; then
    echo
    echo "If the bridge couldn't be reached, open System Settings > Privacy & Security >"
    echo "Local Network and allow Python, then run this again. Log: $LOG"
  fi
fi

ADDRESS="$("$PYTHON" -c '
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
