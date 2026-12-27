#!/usr/bin/env python3
"""Find the Hue Bridge and the Wemo plug, and write config.json.

Creates the Hue username when someone presses the bridge's button. It only looks at
the plug and changes nothing on it. Run by install.sh when there is no config.json.
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time

import wemo
from common import Store

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
BUTTON_SECONDS = 60


def find_bridges(seconds=4, address=("239.255.255.250", 1900)):
    """Hue Bridges that answer a search of the local network, as addresses."""
    message = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
               'MAN: "ssdp:discover"\r\nMX: 2\r\nST: upnp:rootdevice\r\n\r\n').encode()
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.sendto(message, address)
            s.sendto(message, address)
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                s.settimeout(max(0.1, end - time.monotonic()))
                data, sender = s.recvfrom(2048)
                if re.search(rb"IpBridge|hue-bridgeid", data, re.I) and sender[0] not in found:
                    found.append(sender[0])
        except OSError:         # includes the timeout that ends the search
            pass
    return found


def find_plugs(hosts, ports=wemo.PORTS):
    """Wemo devices at these addresses, as {address: name}."""
    with tempfile.TemporaryDirectory() as folder:       # nothing is remembered yet
        plug = wemo.Plug("", None, Store(os.path.join(folder, "state.json")), ports)
        return {d["ip"]: d["name"] or "Wemo" for d in plug._look(hosts, 1)}


def call(ip, method, path, body=None, port=80):
    conn = http.client.HTTPConnection(ip, port, timeout=5)
    try:
        conn.request(method, path, None if body is None else json.dumps(body),
                     {"Content-Type": "application/json"})
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def accepts(ip, username, port=80):
    """Whether the bridge lets this username read the lights."""
    return isinstance(call(ip, "GET", "/api/%s/lights" % username, port=port), dict)


def create_username(ip, port=80, seconds=BUTTON_SECONDS):
    """Wait for the bridge's button, then return a new username, or None."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        reply = call(ip, "POST", "/api", {"devicetype": "home-remote#mac"}, port)[0]
        if "success" in reply:
            return reply["success"]["username"]
        if reply["error"].get("type") != 101:       # 101: button not pressed yet
            raise ValueError(reply["error"].get("description", "unknown error"))
        time.sleep(1)
    return None


def ask_address(label, found):
    default = found[0] if len(found) == 1 else ""
    while True:
        ip = input("%s IP address%s: " % (
            label, " (press Return for %s)" % default if default else "")).strip() or default
        try:
            if ipaddress.IPv4Address(ip).is_private:
                return ip
        except ValueError:
            pass
        print("That isn't a home network address. It looks like 192.168.1.23.")


def ask_username(ip, port=80):
    while True:
        username = input("Hue username (press Return to create one): ").strip()
        if not username:
            print("Press the round button on the Hue Bridge now. Waiting up to a minute...",
                  flush=True)
            username = create_username(ip, port)
            if username:
                print("Connected to the bridge.")
                return username
            print("The button wasn't pressed in time. Try again.")
        elif re.fullmatch(r"[A-Za-z0-9-]{5,64}", username) and accepts(ip, username, port):
            return username
        else:
            print("The bridge didn't accept that. Press Return to create a new one instead.")


def main():
    print("\nLooking for your Hue Bridge...", flush=True)
    bridges = find_bridges()
    print("Found: " + ", ".join(bridges) if bridges else
          "Didn't find it. Your router's list of connected devices shows its address.")
    bridge = ask_address("Hue Bridge", bridges)
    try:
        username = ask_username(bridge)
    except (OSError, ValueError, KeyError, IndexError, TypeError,
            http.client.HTTPException) as e:
        print("Can't talk to a Hue Bridge at %s (%s)." % (bridge, e or type(e).__name__))
        print("Check that this Mac is on the same network, then run this again. If macOS asked")
        print("whether to allow finding devices on your local network, choose Allow.")
        return 1

    print("\nLooking for your Wemo plug...", flush=True)
    network = ipaddress.IPv4Network("%s/24" % bridge, strict=False)
    plugs = find_plugs([str(host) for host in network.hosts()])
    for ip, name in plugs.items():
        print("Found: %s at %s" % (name, ip))
    if not plugs:
        print("Didn't find it. Check that it's plugged in and on the same Wi-Fi.")
    plug = ask_address("Wemo", list(plugs))

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"hue": {"bridge_ip": bridge, "username": username},
                   "wemo": {"ip": plug}, "port": 8190}, f, indent=2)
    os.chmod(CONFIG_PATH, 0o600)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(1)
