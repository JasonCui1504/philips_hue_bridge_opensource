#!/usr/bin/env python3
"""Ask for the bridge's address and API username, and write config.json.

Can find the bridge on the network, and can create a username when someone
presses the bridge's button. Run by install.sh when there is no config.json.
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import time

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
BUTTON_SECONDS = 60


def find_bridges(seconds=4, address=("239.255.255.250", 1900)):
    """Hue Bridges that answer a local SSDP search, as a list of addresses."""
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
    reply = call(ip, "GET", "/api/%s/lights" % username, port=port)
    return isinstance(reply, dict)


def create_username(ip, port=80, seconds=BUTTON_SECONDS):
    """Wait for the bridge's button, then return a new username, or None."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        reply = call(ip, "POST", "/api", {"devicetype": "lamp-remote#mac"}, port)[0]
        if "success" in reply:
            return reply["success"]["username"]
        if reply["error"].get("type") != 101:       # 101: button not pressed yet
            raise ValueError(reply["error"].get("description", "unknown error"))
        time.sleep(1)
    return None


def main():
    print("Looking for a Hue Bridge on your network...")
    found = find_bridges()
    default = found[0] if len(found) == 1 else ""
    if found:
        print("Found: " + ", ".join(found))
    else:
        print("None found by itself. The Hue app or your router shows the bridge's IP address.")
    while True:
        ip = input("Bridge IP address%s: " % (" [%s]" % default if default else "")).strip()
        ip = ip or default
        try:
            if ipaddress.IPv4Address(ip).is_private:
                break
        except ValueError:
            pass
        print("That isn't a local IP address. It looks like 192.168.x.x.")

    while True:
        username = input("Bridge API username (press Return to create one): ").strip()
        try:
            if not username:
                print("Press the round button on the bridge now. Waiting up to a minute...")
                username = create_username(ip)
                if not username:
                    print("The button wasn't pressed in time.")
                    continue
                print("Username created.")
            elif not re.fullmatch(r"[A-Za-z0-9-]{5,64}", username) or not accepts(ip, username):
                print("The bridge rejected that username. Check it, or create a new one.")
                continue
            break
        except (OSError, ValueError, KeyError, IndexError, TypeError,
                http.client.HTTPException) as e:
            print("Can't talk to a Hue Bridge at that address (%s)." % (e or type(e).__name__))
            return 1

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"bridge_ip": ip, "username": username, "port": 8180}, f, indent=2)
    os.chmod(CONFIG_PATH, 0o600)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(1)
