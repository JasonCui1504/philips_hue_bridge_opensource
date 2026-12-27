# Lamp remote for the original Hue Bridge

A home-screen web app for one white Philips Hue bulb on a first-generation
(round, 2012) Hue Bridge. A small Python server on a Mac serves the page and
relays a fixed set of commands to the bridge. There is no cloud and nothing to
`pip install`.

## Install (macOS)

```bash
./install.sh
```

It asks for the bridge's IP address and API username, saves them in
`config.json` (ignored by git), starts the server at every login, tests each
feature on the lamp, and prints the address to open on the iPhone. In Safari,
tap Share, then Add to Home Screen.

Run it again after changing `config.json` or updating the code. Use
`--no-test` to leave the lamp alone, or `--uninstall` to remove everything.

## Good to know

- **The Mac must be awake and logged in.** The exception is a running sleep
  timer: the bridge itself switches the lamp off at the end.
- **Sleep timer:** the lamp dims over 10, 20 or 30 minutes, and a timer stored
  on the bridge then turns it off. Using the power, brightness or fade controls
  cancels it.
- **Fade in** goes from the lowest level up to the last brightness you chose.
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
