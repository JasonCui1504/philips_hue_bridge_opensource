#!/usr/bin/env python3
"""Lamp remote: serves a small web page and relays a fixed set of commands
to a first-generation Hue Bridge (v1 API). Standard library only, Python 3.9+.
"""
import http.client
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

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

FADE_SECONDS = 30
SLEEP_MINUTES = (10, 20, 30)
SCHEDULE_NAME = "Lamp remote sleep"
MAX_BODY = 1024
# Spelled out because is_private wrongly accepts 0.0.0.0/0 on older Pythons.
LOCAL_RANGES = [ipaddress.IPv4Network(n) for n in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                 "169.254.0.0/16", "127.0.0.0/8")]

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=sys.stderr, flush=True)


class ConfigError(Exception):
    pass


class AppError(Exception):
    """An error with a message that is safe and useful to show on the phone."""

    def __init__(self, message, status=502, code="bridge_error"):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------------------------------------------------------- config

def load_config(path=CONFIG_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise ConfigError("%s not found. Copy config.example.json and fill it in." % path)
    except ValueError as e:
        raise ConfigError("%s is not valid JSON: %s" % (path, e))
    if not isinstance(raw, dict):
        raise ConfigError("%s must contain a JSON object" % path)

    try:
        ip = ipaddress.IPv4Address(raw.get("bridge_ip", ""))
    except ValueError:
        raise ConfigError("bridge_ip must be an IPv4 address")
    if not any(ip in local for local in LOCAL_RANGES):
        raise ConfigError("bridge_ip must be a private (local network) address")
    username = raw.get("username", "")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9-]{5,64}", username):
        raise ConfigError("username is missing or malformed")
    try:
        light_id = int(raw.get("light_id", 1))
        port = int(raw.get("port", 8180))
        bridge_port = int(raw.get("bridge_port", 80))
        # Only addresses in this range are served. Defaults to the bridge's /24.
        network = ipaddress.IPv4Network(raw.get("network", "%s/24" % ip), strict=False)
    except (TypeError, ValueError) as e:
        raise ConfigError("invalid config value: %s" % e)
    if light_id < 1 or not 1024 <= port <= 65535:
        raise ConfigError("light_id must be 1 or more, and port 1024-65535")
    if ip not in network or not any(network.subnet_of(local) for local in LOCAL_RANGES):
        raise ConfigError("network must be a private range that contains the bridge")
    return {"bridge_ip": str(ip), "bridge_port": bridge_port, "username": username,
            "light_id": light_id, "port": port, "network": network}


# ---------------------------------------------------------------- bridge

class Bridge:
    """Minimal v1 API client. Never puts the username in an error or a log."""

    def __init__(self, ip, username, port=80, timeout=4):
        self.ip, self.port, self.timeout = ip, port, timeout
        self.username = username

    def call(self, method, path, body=None):
        # http.client, unlike urllib, ignores system proxy settings.
        conn = http.client.HTTPConnection(self.ip, self.port, timeout=self.timeout)
        try:
            payload = None if body is None else json.dumps(body)
            headers = {"Content-Type": "application/json"} if payload else {}
            conn.request(method, "/api/%s%s" % (self.username, path), payload, headers)
            response = conn.getresponse()
            data = response.read()
        except (OSError, http.client.HTTPException) as e:
            log("bridge unreachable: %s" % (e or type(e).__name__))
            raise AppError(
                "Can't reach the Hue Bridge. Check that it has power and is "
                "plugged into the router.", code="bridge_unreachable")
        finally:
            conn.close()
        try:
            reply = json.loads(data)
        except ValueError:
            raise AppError("The device at the bridge address didn't answer like a Hue Bridge.")
        if isinstance(reply, list):
            for item in reply:
                if isinstance(item, dict) and "error" in item:
                    self._raise(item["error"])
        return reply

    @staticmethod
    def _raise(error):
        kind, text = error.get("type"), error.get("description", "unknown error")
        if kind == 1:
            raise AppError("The bridge rejected the API username. Check config.json.",
                           code="unauthorized")
        if kind == 3:
            raise AppError("The bridge can't find that item (%s)." % text, code="not_found")
        raise AppError("The bridge refused the command: %s." % text)


class Lamp:
    """Lamp behaviour on top of the bridge.

    Two v1 quirks shape this class. While a transition runs, the bridge already
    reports its end state, so running fades are tracked here. And after a slow
    fade to off, the lamp comes back at minimum brightness, so the last chosen
    level is remembered here and sent with every "on".
    """

    def __init__(self, bridge, light_id, state_path=STATE_PATH):
        self.bridge = bridge
        self.path = "/lights/%d" % light_id
        self.light_id = light_id
        self.state_path = state_path
        self.lock = threading.RLock()
        self.fade = None         # (direction, end on the monotonic clock)
        self.timers = None       # our schedules on the bridge; None = not read yet
        self.level = self._load_level()

    # -- remembered brightness

    def _load_level(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return min(254, max(1, int(json.load(f)["level"])))
        except (OSError, ValueError, KeyError, TypeError):
            return 254

    def _set_level(self, level):
        if level == self.level:
            return
        self.level = level
        try:
            with open(self.state_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"level": level}, f)
            os.replace(self.state_path + ".tmp", self.state_path)
        except OSError as e:
            log("could not save brightness: %s" % e)

    # -- helpers

    def _put(self, **state):
        self.bridge.call("PUT", self.path + "/state", state)

    def _read_timers(self):
        """Our schedules, as {id: (end time, duration, starting brightness)}."""
        timers = {}
        for sid, item in self.bridge.call("GET", "/schedules").items():
            if item.get("name") != SCHEDULE_NAME:
                continue
            # The description holds what we need to show progress after a restart.
            m = re.fullmatch(r"light=(\d+) end=(\d+) secs=(\d+) from=(\d+)",
                             item.get("description", ""))
            if m and int(m[1]) == self.light_id:
                timers[sid] = (int(m[2]), max(1, int(m[3])), int(m[4]))
        self.timers = timers

    def _active_timer(self):
        now = time.time()
        live = [t for t in (self.timers or {}).values() if t[0] > now]
        return min(live) if live else None

    @staticmethod
    def _dimmed(timer):
        end, secs, start = timer
        left = min(1.0, max(0.0, (end - time.time()) / secs))
        return max(1, round(1 + (start - 1) * left))

    def _delete_timers(self, keep=None):
        if self.timers is None:
            self._read_timers()
        for sid in list(self.timers):
            if sid == keep:
                continue
            try:
                self.bridge.call("DELETE", "/schedules/" + sid)
            except AppError as e:
                if e.code != "not_found":   # already fired and removed itself
                    raise
            del self.timers[sid]

    def _running_fade(self, light):
        """The current fade, dropped once finished or overridden elsewhere."""
        if self.fade:
            direction, end = self.fade
            overridden = light["on"] == (direction == "out")
            if direction == "in" and light.get("bri") != self.level:
                overridden = True
            if overridden or time.monotonic() >= end:
                self.fade = None
        return self.fade

    # -- operations

    def status(self):
        with self.lock:
            info = self.bridge.call("GET", self.path)
            light = info["state"]
            self._read_timers()
            fade = self._running_fade(light)
            timer = self._active_timer() if light["on"] else None
            if light["on"] and not fade and not timer:
                # A finished sleep fade leaves bri=1 until the off command fires.
                if not self.timers:
                    self._set_level(min(254, max(1, light["bri"])))
            return {
                "name": info.get("name", "Lamp"),
                # Still glowing during a fade-out, though the bridge says "off".
                "on": light["on"] or bool(fade),
                "bri": self._dimmed(timer) if timer else self.level,
                "reachable": light.get("reachable", True),
                "fade": fade and {"direction": fade[0],
                                  "seconds_left": max(0, round(fade[1] - time.monotonic()))},
                "sleep": timer and {"minutes": timer[1] // 60,
                                    "seconds_left": max(0, round(timer[0] - time.time()))},
            }

    def power(self, on):
        with self.lock:
            self._delete_timers()
            if on:
                self._put(on=True, bri=self.level)
            else:
                self._put(on=False)
            self.fade = None

    def brightness(self, bri):
        with self.lock:
            self._delete_timers()
            self._put(on=True, bri=bri)
            self.fade = None
            self._set_level(bri)

    def fade_to(self, direction):
        with self.lock:
            light = self.bridge.call("GET", self.path)["state"]
            fade = self._running_fade(light)
            if self.timers is None:
                self._read_timers()
            part_way = bool(fade) or (light["on"] and self._active_timer() is not None)
            self._delete_timers()
            ticks = FADE_SECONDS * 10
            if direction == "out":
                self._put(on=False, transitiontime=ticks)
            else:
                if not part_way:
                    self._put(on=True, bri=1, transitiontime=0)
                    time.sleep(0.2)     # let the lamp settle before the ramp
                self._put(on=True, bri=self.level, transitiontime=ticks)
            self.fade = (direction, time.monotonic() + FADE_SECONDS)

    def blink(self):
        with self.lock:
            self._put(alert="select")

    def sleep(self, minutes):
        """Dim over the period; a timer on the bridge then switches the lamp off."""
        with self.lock:
            light = self.bridge.call("GET", self.path)["state"]
            fade = self._running_fade(light)
            if not light["on"] or (fade and fade[0] == "out"):
                raise AppError("Turn the lamp on before starting the sleep timer.",
                               status=409, code="lamp_off")
            self._read_timers()
            timer = self._active_timer()
            start = self._dimmed(timer) if timer else light["bri"]
            if not timer and not self.timers:
                self._set_level(light["bri"])
            secs = minutes * 60
            end = int(time.time()) + secs
            # Store the "off" first, so a failure can't leave a fade without one.
            reply = self.bridge.call("POST", "/schedules", {
                "name": SCHEDULE_NAME,
                "description": "light=%d end=%d secs=%d from=%d"
                               % (self.light_id, end, secs, start),
                "command": {
                    "address": "/api/%s%s/state" % (self.bridge.username, self.path),
                    "method": "PUT",
                    "body": {"on": False},
                },
                "localtime": "PT00:%02d:00" % minutes,
                "autodelete": True,
            })
            sid = str(reply[0]["success"]["id"])
            self.timers[sid] = (end, secs, start)
            try:
                self._put(bri=1, transitiontime=secs * 10)
            except AppError:
                try:
                    self.bridge.call("DELETE", "/schedules/" + sid)
                    del self.timers[sid]
                except AppError:
                    pass
                raise
            self.fade = None
            self._delete_timers(keep=sid)

    def cancel_sleep(self):
        """Remove the timer and hold the lamp at the level it has dimmed to."""
        with self.lock:
            light = self.bridge.call("GET", self.path)["state"]
            self._read_timers()
            timer = self._active_timer()
            self._delete_timers()
            if timer and light["on"]:
                self._put(bri=self._dimmed(timer))


# ---------------------------------------------------------------- web

def field(body, name, valid):
    value = body.get(name)
    if not valid(value):
        raise AppError("Invalid value for %s." % name, status=400, code="bad_request")
    return value


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


COMMANDS = {
    "/api/power": lambda lamp, b: lamp.power(
        field(b, "on", lambda v: isinstance(v, bool))),
    "/api/brightness": lambda lamp, b: lamp.brightness(
        field(b, "bri", lambda v: is_int(v) and 1 <= v <= 254)),
    "/api/fade": lambda lamp, b: lamp.fade_to(
        field(b, "direction", lambda v: v in ("in", "out"))),
    "/api/blink": lambda lamp, b: lamp.blink(),
    "/api/sleep": lambda lamp, b: lamp.sleep(
        field(b, "minutes", lambda v: is_int(v) and v in SLEEP_MINUTES)),
    "/api/sleep/cancel": lambda lamp, b: lamp.cancel_sleep(),
}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, lamp, network):
        self.lamp, self.network = lamp, network
        super().__init__(address, Handler)

    def server_bind(self):
        # HTTPServer's version does a reverse DNS lookup that can stall on macOS.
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
    server_version = "LampRemote"
    sys_version = ""
    timeout = 20

    def log_message(self, *args):
        pass

    def _send(self, status, content, content_type, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _json(self, status, value):
        self._send(status, json.dumps(value).encode(), "application/json")

    def _check_host(self):
        """Refuse names other than ours, which stops DNS rebinding by websites."""
        host = self.headers.get("Host", "").lower()
        name = host.rsplit(":", 1)[0].rstrip(".")
        if name != self.server.server_name and not name.endswith(".local"):
            raise AppError("Unknown host name.", status=403, code="forbidden")
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() != "http://" + host:
            raise AppError("Cross-site request refused.", status=403, code="forbidden")

    def _read_body(self):
        # A JSON content type can't be sent cross-site without a CORS preflight.
        if self.headers.get_content_type() != "application/json":
            raise AppError("Expected JSON.", status=415, code="bad_request")
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > MAX_BODY:
            raise AppError("Invalid request size.", status=400, code="bad_request")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise AppError("Invalid JSON.", status=400, code="bad_request")
        return body

    def _run(self, action):
        try:
            self._check_host()
            action()
        except AppError as e:
            self.close_connection = True    # the body may not have been read
            self._json(e.status, {"error": str(e), "code": e.code})
        except (KeyError, TypeError, AttributeError, IndexError) as e:
            log("unexpected bridge reply: %r" % e)
            self.close_connection = True
            self._json(502, {"error": "The bridge sent an unexpected reply.",
                             "code": "bridge_error"})

    def do_GET(self):
        self._run(self._get)

    do_HEAD = do_GET

    def _get(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/state":
            self._json(200, self.server.lamp.status())
        elif path in STATIC:
            name, content_type = STATIC[path]
            with open(os.path.join(HERE, "static", name), "rb") as f:
                self._send(200, f.read(), content_type, cache="no-cache")
        else:
            raise AppError("Not found.", status=404, code="not_found")

    def do_POST(self):
        self._run(self._post)

    def _post(self):
        command = COMMANDS.get(self.path)
        if not command:
            raise AppError("Not found.", status=404, code="not_found")
        command(self.server.lamp, self._read_body())
        self._json(200, self.server.lamp.status())


# ---------------------------------------------------------------- main

def lan_address(config):
    """This machine's address on the bridge's network, or None if not on it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            # Connecting a UDP socket sends nothing; it only picks the interface.
            s.connect((config["bridge_ip"], 9))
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
    lamp = Lamp(Bridge(config["bridge_ip"], config["username"], config["bridge_port"]),
                config["light_id"])
    # Bind only to the home-network address, and follow it when it changes.
    server = address = None
    waiting = False
    while True:
        current = lan_address(config)
        if current != address and server:
            log("network changed, closing %s" % address)
            server.shutdown()
            server.server_close()
            server = address = None
        if current and not server:
            try:
                server = Server((current, config["port"]), lamp, config["network"])
            except OSError as e:
                log("can't listen on %s:%d: %s" % (current, config["port"], e))
            else:
                address, waiting = current, False
                threading.Thread(target=server.serve_forever, daemon=True).start()
                log("listening on http://%s:%d/" % (address, config["port"]))
        elif not current and not waiting:
            waiting = True
            log("not on the bridge's network, waiting")
        time.sleep(5)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
