#!/bin/bash
# Double-click in Finder to install. The same as running ./install.sh.
cd "$(dirname "$0")" || exit 1
/bin/bash ./install.sh
echo
read -r -p "Press Return to close."
