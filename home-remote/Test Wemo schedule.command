#!/bin/bash
# Double-click in Finder to test whether the Wemo plug runs a schedule by itself.
# Installs nothing. See wemo_rule_test.py.
cd "$(dirname "$0")" || exit 1
export PYTHONDONTWRITEBYTECODE=1
PYTHON=""
if xcode-select -p >/dev/null 2>&1; then
  PYTHON=/usr/bin/python3
else
  PYTHON="$(command -v python3 || true)"
  if [ "$PYTHON" = /usr/bin/python3 ]; then PYTHON=""; fi
fi
if [ -z "$PYTHON" ] || ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  echo "Python 3.9 or later is missing. Run Install.command first: it helps you get it."
else
  caffeinate -i "$PYTHON" wemo_rule_test.py       # caffeinate keeps the Mac awake meanwhile
fi
echo
read -r -p "Press Return to close."
