# Hue and Wemo remotes for the iPhone

Two home-screen web apps that a Mac at home serves. No cloud, no App Store, and
nothing to `pip install`.

| You have | Use | Steps |
|---|---|---|
| A round Hue Bridge **and** an old Wemo Mini plug | **Home remote**, in [`home-remote`](home-remote) | [Setup](home-remote/INSTALL.txt) |
| Only a round Hue Bridge | **Lamp remote**, in this folder | [Setup](INSTALL.txt) |

To download, click **Code > Download ZIP** above. Then open the folder
and double-click `Install.command`. It asks which app you want.

# Lamp remote: only Hue

A home-screen web app for two (or more) white Philips Hue bulbs on a first-generation
(round, 2012) Hue Bridge. A small Python server on a Mac serves the page and
relays a fixed set of commands to the bridge. There is no cloud and nothing to
`pip install`.

## Install (macOS)

Download the project as a zip from GitHub (Code > Download ZIP), unpack it and
double-click `Install.command`. [INSTALL.txt](INSTALL.txt) has the steps in full,
including macOS's warning about unsigned files. Or, from a clone:

```bash
./install.sh
```

It finds the bridge and asks for an API username (or creates one when you press
the bridge's button), saves them in
`config.json` (ignored by git), starts the server at every login, tests each
feature on the lamps, and prints the address to open on the iPhone. In Safari,
tap Share, then Add to Home Screen.

Run it again after changing `config.json` or updating the code. Use
`--no-test` to leave the lamps alone, or `--uninstall` to remove everything.

## Pairing the second bulb

If the bridge knows only one bulb, the app shows a **Search for bulb** card.
Switch the bulb on at the wall, near the bridge, and search. The new bulb
appears by itself, usually within a minute. If it doesn't, it may still belong
to another bridge: enter the 6-character serial number printed on it and search
again. Then rerun `./install.sh` to test both bulbs.

## Good to know

- **The Mac must be awake and logged in.** The exceptions are a running sleep
  timer or a daily schedule: the bridge runs those itself.
- **Sleep timer:** the lamp dims over 10, 20 or 30 minutes, and a timer stored
  on the bridge then turns it off. Each bulb gets its own timer, also when you
  start both. Using a bulb's power, brightness or fade controls cancels its timer.
- **Rename:** tap the pencil next to a bulb's name. The name is saved on the
  bridge, so other Hue apps show it too.
- **Every day:** pick an on time, an off time, the bulbs and a brightness. The
  bridge stores and runs the schedule, so the phone and the Mac can both be off.
  It keeps going until you change it or turn it off. The bulbs must stay switched
  on at the wall. If the bridge's own clock is wrong, the app shifts the stored
  times to match and rechecks every 10 minutes while the Mac is awake. If the bridge
  has no time zone, the app gives it the Mac's.
- **Fade in** goes from the lowest level up to the last brightness you chose.
- **Both** uses the bridge's group 0, which is every bulb paired with it. On and
  fade in return each bulb to its own last brightness.
- **Network:** the server listens only on the Mac's address in the bridge's
  /24 network and drops clients from anywhere else. Set `network` in
  `config.json` (for example `"10.0.0.0/16"`) if yours is larger. There is no
  password, so anyone on your Wi-Fi can use the page.
- **"Can't reach the Hue Bridge" although it's on:** allow Python under System
  Settings > Privacy & Security > Local Network.
- **Page doesn't load:** if the macOS firewall is on, allow incoming
  connections for Python. The log is `~/Library/Logs/LampRemote.log`.

## Tests

```bash
python3 -m unittest discover tests
```

These use a simulated bridge. `live_test.py` checks the real one.

## Making the package

This zips the last commit. It can't include `config.json`, because git ignores it.

```bash
git archive --format=zip --prefix=LampRemote/ -o LampRemote.zip HEAD
```
