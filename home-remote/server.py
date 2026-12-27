#!/usr/bin/env python3
"""Home remote: serves the page and relays a fixed set of commands to a Hue
Bridge and a Wemo plug on the local network. Standard library only, Python 3.9+.
"""
import ipaddress
import json
import os
import re
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import AppError, Store, log
from hue import ALL, SLEEP_MINUTES, Bridge, Hue
from wemo import PORTS, Plug, Wemo

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 2048
CLOCK_CHECK_SECONDS = 600
LOCAL_RANGES = [ipaddress.IPv4Network(n) for n in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")]
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}


# ---------------------------------------------------------------- config

class ConfigError(Exception):
    pass


def load_config(path=os.path.join(HERE, "config.json")):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        bridge = ipaddress.IPv4Address(raw["hue"]["bridge_ip"])
        plug = ipaddress.IPv4Address(raw["wemo"]["ip"])
        username = raw["hue"]["username"]
        port = int(raw.get("port", 8190))
        # Only addresses in this range are served or scanned.
        network = ipaddress.IPv4Network(raw.get("network", "%s/24" % bridge), strict=False)
        config = {"bridge_ip": str(bridge), "username": username, "plug_ip": str(plug),
                  "port": port, "network": network,
                  "bridge_port": int(raw["hue"].get("port", 80)),
                  "plug_ports": [int(p) for p in raw["wemo"].get("ports", PORTS)]}
    except FileNotFoundError:
        raise ConfigError("%s not found. Copy config.example.json and fill it in." % path)
    except KeyError as e:
        raise ConfigError("config.json is missing %s" % e)
    except (TypeError, ValueError, AttributeError) as e:
        raise ConfigError("config.json has an invalid value: %s" % e)
    if not any(network.subnet_of(local) for local in LOCAL_RANGES) or network.prefixlen < 22:
        raise ConfigError("the network must be a local one, /22 or smaller")
    if bridge not in network or plug not in network:
        raise ConfigError("the bridge and the plug must both be in %s" % network)
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9-]{5,64}", username):
        raise ConfigError("the Hue username is malformed")
    if not 1024 <= port <= 65535:
        raise ConfigError("port must be 1024-65535")
    return config


# ---------------------------------------------------------------- commands

def need(body, name, valid):
    value = body.get(name)
    if not valid(value):
        raise AppError("Invalid value for %s." % name, 400, "bad_request")
    return value


def flag(value):
    return isinstance(value, bool)


def whole(low, high):
    return lambda v: isinstance(v, int) and not isinstance(v, bool) and low <= v <= high


def clock(value):
    return isinstance(value, str) and re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", value)


def one_of(*values):
    return lambda v: isinstance(v, (str, int)) and not isinstance(v, bool) and v in values


def weekdays(value):
    return (isinstance(value, list) and 1 <= len(value) <= 7
            and all(whole(0, 6)(d) for d in value) and len(set(value)) == len(value))


def bulb(body):
    return need(body, "target", lambda v: isinstance(v, str)
                and (v == ALL or re.fullmatch(r"[0-9]{1,4}", v)))


def serial(value):
    return value is None or (isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{6}", value))


def set_away(wemo, body):
    enabled = need(body, "enabled", flag)
    start, end = need(body, "start", clock), need(body, "end", clock)
    gap = (int(end[:2]) * 60 + int(end[3:]) - int(start[:2]) * 60 - int(start[3:])) % 1440
    if gap < 60:
        raise AppError("Away mode needs at least an hour between the two times.",
                       400, "bad_request")
    wemo.away(enabled, start, end)


HUE = {
    "power": lambda h, b: h.power(bulb(b), need(b, "on", flag)),
    "brightness": lambda h, b: h.brightness(bulb(b), need(b, "bri", whole(1, 254))),
    "fade": lambda h, b: h.fade(bulb(b), need(b, "direction", one_of("in", "out"))),
    "blink": lambda h, b: h.blink(bulb(b)),
    "sleep": lambda h, b: h.sleep(bulb(b), need(b, "minutes", one_of(*SLEEP_MINUTES))),
    "sleep/cancel": lambda h, b: h.cancel_sleep(bulb(b)),
    "weekly": lambda h, b: h.add_weekly(
        bulb(b), need(b, "days", weekdays), need(b, "time", clock), need(b, "on", flag),
        need(b, "bri", whole(1, 254))),
    "weekly/delete": lambda h, b: h.delete_weekly(need(b, "id", whole(1, 10**9))),
    "search": lambda h, b: h.search(need(b, "serial", serial)),
}
WEMO = {
    "power": lambda w, b: w.power(need(b, "on", flag)),
    "timer": lambda w, b: w.add_timer(need(b, "minutes", whole(1, 1440)), need(b, "on", flag)),
    "weekly": lambda w, b: w.add_weekly(need(b, "days", weekdays), need(b, "time", clock),
                                        need(b, "on", flag)),
    "weekly/enable": lambda w, b: w.enable_weekly(need(b, "id", whole(1, 10**9)),
                                                  need(b, "enabled", flag)),
    "weekly/delete": lambda w, b: w.delete_weekly(need(b, "id", whole(1, 10**9))),
    "cancel": lambda w, b: w.cancel(need(b, "kind", one_of("timer", "weekly", "auto", "away")),
                                    need(b, "id", whole(0, 10**9))),
    "auto-off": lambda w, b: w.auto_off(
        need(b, "minutes", lambda v: v is None or whole(1, 1440)(v))),
    "away": set_away,
    "skipped/clear": lambda w, b: w.clear_skipped(),
}


# ---------------------------------------------------------------- web

class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, network, hue, wemo):
        self.network = network
        self.sides = {"hue": (hue, HUE), "wemo": (wemo, WEMO)}
        super().__init__(address, Handler)

    def server_bind(self):
        # The inherited version does a reverse DNS lookup that can stall on a Mac.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def verify_request(self, request, client_address):
        return ipaddress.ip_address(client_address[0]) in self.network

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, OSError):      # phones drop connections all the time
            log("request failed: %r" % error)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "HomeRemote", ""
    timeout = 20

    def log_message(self, *args):
        pass

    def _send(self, status, content, kind, cache="no-store"):
        self.send_response(status)
        for name, value in (
                ("Content-Type", kind), ("Content-Length", str(len(content))),
                ("Cache-Control", cache), ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
                ("Content-Security-Policy",
                 "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")):
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _json(self, status, value):
        self._send(status, json.dumps(value).encode(), "application/json")

    def _check_sender(self):
        # Refusing other host names and origins keeps websites from using the app.
        host = self.headers.get("Host", "").lower()
        name = host.rsplit(":", 1)[0].rstrip(".")
        origin = self.headers.get("Origin")
        if (name != self.server.server_name and not name.endswith(".local")) or (
                origin is not None and origin.lower() != "http://" + host):
            raise AppError("Request refused.", 403, "forbidden")

    def _body(self):
        length = self.headers.get("Content-Length", "")
        if (self.headers.get_content_type() != "application/json"
                or not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > MAX_BODY):
            raise AppError("Invalid request.", 400, "bad_request")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise AppError("Invalid request.", 400, "bad_request")
        return body

    def _run(self, action):
        try:
            self._check_sender()
            action()
        except AppError as e:
            self.close_connection = True        # the body may be unread
            self._json(e.status, {"error": str(e), "code": e.code})
        except (KeyError, TypeError, AttributeError, IndexError, ValueError) as e:
            log("unexpected reply on %s: %r" % (self.path, e))
            self.close_connection = True
            self._json(502, {"error": "The device sent an unexpected reply.",
                             "code": "device_error"})

    def do_GET(self):
        self._run(self._get)

    do_HEAD = do_GET

    def do_POST(self):
        self._run(self._post)

    def _route(self):
        m = re.fullmatch(r"/api/(hue|wemo)/([a-z/-]+)", self.path)
        if not m:
            raise AppError("Not found.", 404, "not_found")
        return (*self.server.sides[m[1]], m[2])

    def _get(self):
        path = self.path.split("?", 1)[0]
        if path in STATIC:
            name, kind = STATIC[path]
            with open(os.path.join(HERE, "static", name), "rb") as f:
                return self._send(200, f.read(), kind, "no-cache")
        device, _, action = self._route()
        if action != "state":
            raise AppError("Not found.", 404, "not_found")
        self._json(200, device.status())

    def _post(self):
        device, commands, action = self._route()
        if action not in commands:
            raise AppError("Not found.", 404, "not_found")
        commands[action](device, self._body())
        self._json(200, device.status())


# ---------------------------------------------------------------- main

def lan_address(config):
    """This Mac's address on the home network, or None when it isn't there."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect((config["bridge_ip"], 9))     # sends nothing, picks an interface
            ip = s.getsockname()[0]
        except OSError:
            return None
    return ip if ipaddress.ip_address(ip) in config["network"] else None


def main():
    try:
        config = load_config()
    except ConfigError as e:
        log("config error: %s" % e)
        return 1
    store = Store(os.path.join(HERE, "state.json"))
    hue = Hue(Bridge(config["bridge_ip"], config["username"], config["bridge_port"]), store)
    plug = Plug(config["plug_ip"], config["network"], store, config["plug_ports"],
                at_home=lambda: lan_address(config) is not None)
    wemo = Wemo(plug, store)
    threading.Thread(target=wemo.run, daemon=True).start()

    # Listen only on the home network's address, and follow it when it changes.
    server = address = None
    next_check = 0
    while True:
        current = lan_address(config)
        if server and current != address:
            log("network changed, closing %s" % address)
            server.shutdown()
            server.server_close()
            server = None
        if current and not server:
            try:
                server = Server((current, config["port"]), config["network"], hue, wemo)
                address = current
                threading.Thread(target=server.serve_forever, daemon=True).start()
                log("listening on http://%s:%d/" % (address, config["port"]))
            except OSError as e:
                server = None
                log("can't listen on %s:%d: %s" % (current, config["port"], e))
        if server and time.time() >= next_check:
            next_check = time.time() + CLOCK_CHECK_SECONDS
            try:
                hue.sync_weekly()
            except AppError:
                pass            # tried again next time
            except (KeyError, TypeError, AttributeError, IndexError, ValueError) as e:
                log("unexpected reply from the bridge: %r" % e)
        time.sleep(5)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
