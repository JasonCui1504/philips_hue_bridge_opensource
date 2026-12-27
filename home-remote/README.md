# Home remote

An iPhone home-screen web app with two separate tabs: **Hue** for white bulbs on a
first-generation Hue Bridge, and **Wemo** for an old Wemo Mini plug. A small server
on a Mac serves the page and talks to the devices on the local network. It uses only
the Python 3 standard library and plain HTML, CSS and JavaScript, with no cloud.

## Install (macOS)

Double-click `Install.command`, or run `./install.sh`. The first time, macOS blocks
it: open System Settings > Privacy & Security and click Open Anyway.

The installer finds a suitable `python3` and uses its full path, asks for the device
addresses and the Hue username, starts the server at login, and offers to test the
real devices. It ends with the address to open on the iPhone. Run it again after an
update; your settings and schedules are kept. `./install.sh --uninstall` removes it.

`config.json` holds the addresses and username, and `state.json` the schedules. Git
ignores both.

## When the Mac is asleep, off or away from home

| Stops | Keeps working |
|---|---|
| The whole app, in both tabs | Hue weekly schedules: the bridge runs them |
| Wemo timers, weekly schedules, auto-off and away mode | Hue 30-second fades already started |
| | Hue sleep timers already started |
| | Wall switches, the button on the plug, and other apps |

A Wemo action that is more than a minute late is skipped, never run late, and listed
under **Skipped**. That includes auto-off, so the plug then stays on. Don't rely on
auto-off for anything that is unsafe when left on, such as a heater or an iron.

## How it behaves

- **Hue sleep timer:** the bulb dims over the period, then a schedule on the bridge
  turns it off. Each bulb has its own. Power, brightness or a fade cancels it.
- **Hue weekly schedules** are stored on the bridge. If its clock is wrong, the app
  moves the stored times to match, and rechecks every 10 minutes while the Mac is
  awake at home. If the bridge loses its time in a power cut while the Mac is away,
  the schedules can run at the wrong time until the Mac is back.
- **Auto-off** counts from the moment the plug comes on, however it was turned on.
- **Away mode** switches the plug on and off at random within the times you set, every
  evening until you stop it. Weekly schedules and timers keep running alongside it.
- **A weekly schedule's "Skip once"** cancels only its next time.
- **Finding the plug:** if it stops answering, the server tries its four ports, then
  scans the home network for the same plug by its ID. It never switches to another.

## Can the plug run a schedule by itself?

`Test Wemo schedule.command` finds out. It first only looks, and asks before it sets
the plug's clock and stores a test rule on it. It keeps a backup in `~/Wemo rule backup`, watches for about
8 minutes, then puts the plug's own rules back. If it is cut off, run it again: it
puts them back first. The app itself never stores anything on the plug.

## Security

The server listens only on the Mac's home-network address and drops clients from
elsewhere. It accepts a fixed list of commands and refuses requests from other
websites. There is no password, so anyone on your Wi-Fi can use the page. Never
forward a router port to it.

## Tests

```bash
python3 -m unittest discover tests
```

These use simulated devices. `live_test.py` checks the real ones, and asks first.
