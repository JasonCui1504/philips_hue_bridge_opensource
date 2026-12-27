#!/bin/bash
# Double-click in Finder to install. Asks which of the two apps to set up.
cd "$(dirname "$0")" || exit 1
echo "Which app do you want to set up?"
echo
echo "  1  Hue and Wemo: lights and a plug"
echo "  2  Hue only: just the lights"
echo
while true; do
  read -r -p "Type 1 or 2 and press Return: " CHOICE || exit 1
  case "$CHOICE" in
    1) /bin/bash home-remote/install.sh; break ;;
    2) /bin/bash ./install.sh; break ;;
  esac
done
echo
read -r -p "Press Return to close."
