# Home remote

An iPhone home-screen web app with two separate tabs: **Hue** for white bulbs on a
first-generation Hue Bridge, and **Wemo** for an old Wemo Mini plug. A small server
on a Mac serves the page and talks to the devices on the local network. It uses only
the Python 3 standard library and plain HTML, CSS and JavaScript, with no cloud.

## Install (macOS)

[INSTALL.txt](INSTALL.txt) has every step, for the Mac and the iPhone.

Double-click `Install.command`, or run `./install.sh`. The first time, macOS blocks
it: open System Settings > Privacy & Security and click Open Anyway.

The installer finds a suitable `python3` and uses its full path, looks for
the bridge and the plug, creates a Hue username when you press the bridge's button, starts the server at login, and offers to test the
real devices. It ends with the address to open on the iPhone. Run it again after an
update; your settings and schedules are kept. `./install.sh --uninstall` removes it.

Install it on one Mac per home: two would overwrite each other's Wemo schedules.

`config.json` holds the addresses and username, and `state.json` the schedules. Git
ignores both.

## When the Mac is asleep, off or away from home

| Stops | Keeps working |
|---|---|
| The whole app, in both tabs | Hue weekly schedules: the bridge runs them |
| Wemo timers, auto-off and away mode | Wemo weekly schedules: the plug runs them |
| | Hue 30-second fades already started |
| | Wall switches, the button on the plug, and other apps |

A Wemo action that is more than a minute late is skipped, never run late, and listed
under **Skipped**. That includes auto-off, so the plug then stays on. Don't rely on
auto-off for anything that is unsafe when left on, such as a heater or an iron.

## How it behaves

- **Hue weekly schedules** are stored on the bridge. The bridge refuses them without a
  time zone and never runs them without the time, and an old one no longer gets the
  time from the internet. So the app sets both from the Mac when they are missing or
  wrong, and rechecks every 10 minutes while the Mac is awake at home. After a power
  cut the bridge probably runs no schedules until the Mac is back.
- **Auto-off** counts from the moment the plug comes on, however it was turned on.
- **Away mode** switches the plug on and off at random within the times you set, every
  evening until you stop it. Weekly schedules and timers keep running alongside it.
- **Wemo weekly schedules** are stored on the plug. It has no clock of its own, so the
  app sets it when you save a schedule and then every hour while the Mac is awake at
  home. After a power cut the plug probably runs no schedules until the Mac is back,
  and after a daylight saving change they may be an hour off until then.
- **Finding the plug:** if it stops answering, the server tries its four ports, then
  scans the home network for the same plug by its ID. It never switches to another.

## Security

The server listens only on the Mac's home-network address and drops clients from
elsewhere. It accepts a fixed list of commands and refuses requests from other
websites. There is no password, so anyone on your Wi-Fi can use the page. Never
forward a router port to it.

## WalkingPad connection test

Double-click `Test WalkingPad.command` to check that the Mac can reach a KingSmith
WalkingPad over Bluetooth. It finds the pad, connects and prints its status. It refuses
every other command, so it can't move the belt. It needs Python 3.10 or later, and keeps
its packages in `.venv` and the pad's identifier in `walk.json`, both ignored by git.

## Tests

```bash
python3 -m unittest discover tests
```

These use simulated devices. `live_test.py` checks the real ones, and asks first. It
waits for a real schedule to switch a bulb and the plug, so it takes about 4 minutes.
