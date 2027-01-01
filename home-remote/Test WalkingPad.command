#!/bin/bash
# Double-click in Finder to check that the Mac can talk to the WalkingPad.
# It only reads the pad's status and never moves the belt. The Bluetooth packages go
# in .venv in this folder, apart from the installed app.
cd "$(dirname "$0")" || exit 1

finish() {
  echo
  read -r -p "Press Return to close."
  exit "$1"
}

# Apple's own python3 is too old for the Bluetooth package. Finder gives a short PATH,
# so the usual places are listed too.
PYTHON=""
for candidate in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
  # Without the developer tools, Apple's stub only opens a window.
  case "$(command -v "$candidate")" in
    "") continue ;;
    /usr/bin/python3) xcode-select -p >/dev/null 2>&1 || continue ;;
  esac
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PYTHON="$candidate"
    break
  fi
done
if [ -z "$PYTHON" ]; then
  echo "This needs Python 3.10 or later. Install it from https://www.python.org/downloads/"
  echo "and run this again."
  finish 1
fi

if ! cmp -s requirements-walk.txt .venv/requirements-walk.txt; then
  echo "Installing the Bluetooth packages. This takes a minute..."
  if ! { "$PYTHON" -m venv --clear .venv &&
         .venv/bin/python -m pip install --quiet --disable-pip-version-check \
           -r requirements-walk.txt &&
         cp requirements-walk.txt .venv/; }; then
    echo "The packages couldn't be installed. Check the internet connection and try again."
    finish 1
  fi
fi

PYTHONDONTWRITEBYTECODE=1 .venv/bin/python walk_test.py "$@"
finish $?
