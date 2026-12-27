#!/usr/bin/env python3
"""Lamp remote: serves a small web page and relays a fixed set of commands
to a first-generation Hue Bridge (v1 API). Standard library only, Python 3.9+.
"""
import calendar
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

ALL = "all"
FADE_SECONDS = 30
SEARCH_SECONDS = 60
SLEEP_MINUTES = (10, 20, 30)
SCHEDULE_NAME = "Lamp remote sleep"
DAILY_NAMES = {"on": "Lamp remote daily on", "off": "Lamp remote daily off"}
CLOCK_CHECK_SECONDS = 600
CLOCK_TOLERANCE = 2         # minutes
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
        port = int(raw.get("port", 8180))
        bridge_port = int(raw.get("bridge_port", 80))
        # Only addresses in this range are served. Defaults to the bridge's /24.
        network = ipaddress.IPv4Network(raw.get("network", "%s/24" % ip), strict=False)
    except (TypeError, ValueError) as e:
        raise ConfigError("invalid config value: %s" % e)
    if not 1024 <= port <= 65535:
        raise ConfigError("port must be 1024-65535")
    if ip not in network or not any(network.subnet_of(local) for local in LOCAL_RANGES):
        raise ConfigError("network must be a private range that contains the bridge")
    return {"bridge_ip": str(ip), "bridge_port": bridge_port, "username": username,
            "port": port, "network": network}


# ---------------------------------------------------------------- bridge

def mac_timezone():
    """This computer's time zone, such as America/New_York, or None."""
    m = re.search(r"zoneinfo/([A-Za-z0-9_+/-]+)$", os.path.realpath("/etc/localtime"))
    return m and m[1]


class Bridge:
    """Minimal v1 API client. Never puts the username in an error or a log."""

    pause = 0.5         # seconds between looks at the schedule list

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

    def settle(self, present=(), absent=()):
        """Wait until the bridge's list shows schedules just stored or deleted.

        An old bridge can lag. A sleep timer that outlives its deletion would switch
        the lamps off early, so deleting is repeated and must succeed.
        """
        for attempt in range(10):
            listed = self.call("GET", "/schedules")
            extra = [sid for sid in absent if sid in listed]
            if not extra and all(sid in listed for sid in present):
                return
            if attempt == 0:
                log("the bridge's schedule list is behind, waiting")
            time.sleep(self.pause)
            for sid in extra if attempt % 3 == 2 else ():
                try:
                    self.call("DELETE", "/schedules/" + sid)
                except AppError as e:
                    if e.code != "not_found":
                        raise
        if extra:
            raise AppError("The Hue Bridge didn't delete an old schedule. Try again.")

    @staticmethod
    def _raise(error):
        kind, text = error.get("type"), error.get("description", "unknown error")
        if kind == 1:
            raise AppError("The bridge rejected the API username. Check config.json.",
                           code="unauthorized")
        if kind == 3:
            raise AppError("The bridge can't find that item (%s)." % text, code="not_found")
        raise AppError("The bridge refused the command: %s." % text)


def light_path(target):
    return "/groups/0/action" if target == ALL else "/lights/%s/state" % target


def add_minutes(at, minutes):
    """HH:MM plus some minutes, wrapping at midnight."""
    total = (int(at[:2]) * 60 + int(at[3:]) + minutes) % 1440
    return "%02d:%02d" % divmod(total, 60)


def minutes_between(a, b):
    """From one HH:MM to another the short way round, -720 to 719."""
    gap = int(b[:2]) * 60 + int(b[3:]) - int(a[:2]) * 60 - int(a[3:])
    return (gap + 720) % 1440 - 720


def daily_schedule(username, name, target, at, body, shift=0):
    """A v1 schedule that repeats every day at a local time (HH:MM).

    The shift is how many minutes the bridge's clock is ahead of the real time.
    """
    return {
        "name": name,
        "description": "target=%s at=%s" % (target, at),
        "command": {"address": "/api/%s%s" % (username, light_path(target)),
                    "method": "PUT", "body": body},
        "localtime": "W127/T%s:00" % add_minutes(at, shift),    # 127 = all seven days
    }


class Lamps:
    """Behaviour of the bulbs, on top of the bridge.

    A target is a light ID ("1") or ALL, which uses the bridge's group 0.

    Two v1 quirks shape this class. While a transition runs, the bridge already
    reports its end state, so running fades are tracked here. And after a slow
    fade to off, a bulb comes back at minimum brightness, so each bulb's last
    chosen level is remembered here and sent with every "on".
    """

    def __init__(self, bridge, state_path=STATE_PATH):
        self.bridge = bridge
        self.state_path = state_path
        self.lock = threading.RLock()
        saved = self._load()
        self.levels = saved["levels"]
        self.daily = saved["daily"]     # last daily schedule, kept while turned off
        self.daily_on_bridge = {}       # {schedule ID: ("on" or "off", settings)}
        self.fades = {}          # light ID: (direction, end on the monotonic clock)
        self.known = None        # light IDs on the bridge; None = not read yet
        self.timers = None       # our schedules on the bridge; None = not read yet
        self.search_end = 0      # when a search for new bulbs finishes

    # -- remembered settings

    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                raw = json.load(f)
            return {"levels": {str(k): min(254, max(1, int(v)))
                               for k, v in raw["levels"].items()},
                    "daily": raw.get("daily")}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {"levels": {}, "daily": None}

    def _save(self):
        try:
            with open(self.state_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"levels": self.levels, "daily": self.daily}, f)
            os.replace(self.state_path + ".tmp", self.state_path)
        except OSError as e:
            log("could not save settings: %s" % e)

    def _level(self, lid):
        return self.levels.get(lid, 254)

    def _set_levels(self, changes):
        if all(self.levels.get(lid) == bri for lid, bri in changes.items()):
            return
        self.levels.update(changes)
        self._save()

    # -- reading the bridge

    def _read_lights(self):
        lights = self.bridge.call("GET", "/lights")
        for lid, light in lights.items():
            if "state" not in light:        # early firmware lists only the names
                lights[lid] = self.bridge.call("GET", "/lights/" + lid)
        self.known = sorted(lights, key=int)
        return lights

    def _schedules(self):
        schedules = self.bridge.call("GET", "/schedules")
        for sid in schedules:
            # Early firmware lists names only. Other apps' schedules don't matter here.
            if "command" not in schedules[sid] and schedules[sid].get("name", "").startswith(
                    "Lamp remote"):
                schedules[sid] = self.bridge.call("GET", "/schedules/" + sid)
        return schedules

    def _read_timers(self):
        """Our schedules, as {id: (light ID, end time, duration, starting level)}."""
        timers, daily = {}, {}
        for sid, item in self._schedules().items():
            for kind, name in DAILY_NAMES.items():
                if item.get("name") == name:
                    daily[sid] = (kind, item)
            if item.get("name") != SCHEDULE_NAME:
                continue
            # The description holds what we need to show progress after a restart.
            m = re.fullmatch(r"light=(\d+) end=(\d+) secs=(\d+) from=(\d+)",
                             item.get("description", ""))
            if m:
                timers[sid] = (m[1], int(m[2]), max(1, int(m[3])), int(m[4]))
        self.timers = timers
        self.daily_on_bridge = daily

    def _ids(self, target):
        if self.known is None or (target != ALL and target not in self.known):
            self._read_lights()
        if target == ALL:
            if not self.known:
                raise AppError("The bridge has no bulbs yet.", status=404, code="not_found")
            return list(self.known)
        if target not in self.known:
            raise AppError("The bridge doesn't know that bulb.", status=404, code="not_found")
        return [target]

    # -- helpers

    def _put(self, target, **state):
        self.bridge.call("PUT", light_path(target), state)

    def _put_levels(self, target, ids, **state):
        """Send each bulb to its own level, with one group command if they match."""
        if target == ALL and len({self._level(lid) for lid in ids}) == 1:
            self._put(ALL, on=True, bri=self._level(ids[0]), **state)
        else:
            for lid in ids:
                self._put(lid, on=True, bri=self._level(lid), **state)

    def _timer(self, lid):
        now = time.time()
        live = [t for t in (self.timers or {}).values() if t[0] == lid and t[1] > now]
        return max(live, key=lambda t: t[1] - t[2]) if live else None      # the newest

    @staticmethod
    def _dimmed(timer):
        _, end, secs, start = timer
        left = min(1.0, max(0.0, (end - time.time()) / secs))
        return max(1, round(1 + (start - 1) * left))

    def _delete_timers(self, ids, keep=()):
        if self.timers is None:
            self._read_timers()
        old = [s for s, t in self.timers.items() if t[0] in ids and s not in keep]
        for sid in old:
            try:
                self.bridge.call("DELETE", "/schedules/" + sid)
            except AppError as e:
                if e.code != "not_found":   # already fired and removed itself
                    raise
            del self.timers[sid]
        if old or keep:
            self.bridge.settle(keep, old)

    def _running_fade(self, lid, state):
        """The bulb's current fade, dropped once finished or overridden elsewhere."""
        fade = self.fades.get(lid)
        if fade:
            direction, end = fade
            overridden = state["on"] == (direction == "out")
            if direction == "in" and state.get("bri") != self._level(lid):
                overridden = True
            if overridden or time.monotonic() >= end:
                del self.fades[lid]
        return self.fades.get(lid)

    def _forget_fades(self, ids):
        for lid in ids:
            self.fades.pop(lid, None)

    # -- operations

    def status(self):
        with self.lock:
            lights = self._read_lights()
            self._read_timers()
            busy = {t[0] for t in self.timers.values() if t[1] > time.time() - 120}
            lamps, levels = [], {}
            for lid in self.known:
                state = lights[lid]["state"]
                reachable = state.get("reachable", True)
                fade = self._running_fade(lid, state)
                timer = self._timer(lid) if state["on"] else None
                # A finished sleep fade leaves bri=1 until the "off" fires.
                if state["on"] and not fade and lid not in busy:
                    levels[lid] = min(254, max(1, state.get("bri", 254)))
                lamps.append({
                    "id": lid,
                    "name": lights[lid].get("name", "Lamp " + lid),
                    # Still glowing during a fade-out, though the bridge says "off".
                    "on": state["on"] or bool(fade),
                    "bri": self._dimmed(timer) if timer else levels.get(lid, self._level(lid)),
                    "reachable": reachable,
                    "fade": fade and {
                        "direction": fade[0],
                        "seconds_left": max(0, round(fade[1] - time.monotonic()))},
                    "sleep": timer and {
                        "minutes": timer[2] // 60,
                        "seconds_left": max(0, round(timer[1] - time.time()))},
                })
            self._set_levels(levels)
            searching = round(self.search_end - time.monotonic())
            return {"lamps": lamps,
                    "daily": self._daily_status(),
                    "search": {"seconds_left": searching} if searching > 0 else None}

    def power(self, target, on):
        with self.lock:
            ids = self._ids(target)
            self._delete_timers(ids)
            if on:
                self._put_levels(target, ids)
            else:
                self._put(target, on=False)
            self._forget_fades(ids)

    def brightness(self, target, bri):
        with self.lock:
            ids = self._ids(target)
            self._delete_timers(ids)
            self._put(target, on=True, bri=bri)
            self._forget_fades(ids)
            self._set_levels({lid: bri for lid in ids})

    def fade_to(self, target, direction):
        with self.lock:
            ids = self._ids(target)
            lights = self._read_lights()
            if self.timers is None:
                self._read_timers()
            # Bulbs already part-way through a change carry on from where they are.
            fresh = [lid for lid in ids
                     if not self._running_fade(lid, lights[lid]["state"])
                     and not (lights[lid]["state"]["on"] and self._timer(lid))]
            self._delete_timers(ids)
            ticks = FADE_SECONDS * 10
            if direction == "out":
                self._put(target, on=False, transitiontime=ticks)
            else:
                for each in [target] if fresh == ids else fresh:
                    self._put(each, on=True, bri=1, transitiontime=0)
                if fresh:
                    time.sleep(0.3)     # let the bulbs settle before the ramp
                self._put_levels(target, ids, transitiontime=ticks)
            end = time.monotonic() + FADE_SECONDS
            self.fades.update({lid: (direction, end) for lid in ids})

    def blink(self, target):
        with self.lock:
            self._ids(target)
            self._put(target, alert="select")

    def rename(self, target, name):
        """Rename a bulb on the bridge, so other Hue apps show the new name too."""
        with self.lock:
            self._ids(target)
            self.bridge.call("PUT", "/lights/" + target, {"name": name})

    def sleep(self, target, minutes):
        """Dim over the period; a timer on the bridge then switches the bulb off.

        Each bulb gets its own timer, even for ALL, so that taking manual
        control of one doesn't stop the other from going off.
        """
        with self.lock:
            ids = self._ids(target)
            lights = self._read_lights()
            self._read_timers()
            busy = {t[0] for t in self.timers.values() if t[1] > time.time() - 120}
            secs = minutes * 60
            end = int(time.time()) + secs
            starts = {}
            for lid in ids:
                state = lights[lid]["state"]
                fade = self._running_fade(lid, state)
                if not state["on"] or not state.get("reachable", True):
                    continue
                if fade and fade[0] == "out":
                    continue
                timer = self._timer(lid)
                starts[lid] = self._dimmed(timer) if timer else state.get("bri", 254)
                if lid not in busy:
                    self._set_levels({lid: starts[lid]})
            if not starts:
                raise AppError("Turn a lamp on before starting the sleep timer.",
                               status=409, code="lamp_off")
            self._config()
            created, dimming = [], []
            try:
                # Store every "off" first, so a failure can't leave a fade without one.
                for lid, start in starts.items():
                    sid = self._create_timer(lid, minutes, end, secs, start)
                    self.timers[sid] = (lid, end, secs, start)
                    created.append(sid)
                for lid in starts:
                    self._put(lid, bri=1, transitiontime=secs * 10)
                    dimming.append(lid)
            except AppError:
                for sid in created:
                    if self.timers[sid][0] in dimming:
                        continue            # this bulb is fully set up; keep it
                    try:
                        self.bridge.call("DELETE", "/schedules/" + sid)
                        del self.timers[sid]
                    except AppError:
                        pass
                raise
            self._forget_fades(starts)
            self._delete_timers(list(starts), keep=created)

    def _create_timer(self, lid, minutes, end, secs, start):
        reply = self.bridge.call("POST", "/schedules", {
            "name": SCHEDULE_NAME,
            "description": "light=%s end=%d secs=%d from=%d" % (lid, end, secs, start),
            "command": {
                "address": "/api/%s/lights/%s/state" % (self.bridge.username, lid),
                "method": "PUT",
                "body": {"on": False},
            },
            "localtime": "PT00:%02d:00" % minutes,
        })
        return str(reply[0]["success"]["id"])

    def cancel_sleep(self, target):
        """Remove the timer and hold each bulb at the level it has dimmed to."""
        with self.lock:
            ids = self._ids(target)
            lights = self._read_lights()
            self._read_timers()
            timers = {lid: self._timer(lid) for lid in ids}
            self._delete_timers(ids)
            for lid, timer in timers.items():
                if timer and lights[lid]["state"]["on"]:
                    self._put(lid, bri=self._dimmed(timer))

    # -- daily schedule

    def _daily_status(self):
        """The schedule as the bridge has it, else the last one, turned off."""
        running = [(kind, item) for kind, item in self.daily_on_bridge.values()
                   if item.get("status", "enabled") == "enabled"]
        if not running:
            return self.daily and dict(self.daily, enabled=False, adjusted=False)
        # A time stays None if another app removed half of the pair.
        found = {"target": ALL, "on": None, "off": None, "bri": 254, "enabled": True,
                 "adjusted": False}
        for kind, item in running:
            stored = self._stored_time(item)
            label = re.fullmatch(r"target=(\w+)(?: at=(\d\d:\d\d))?", item.get("description", ""))
            found["target"] = label[1] if label else ALL
            found[kind] = (label and label[2]) or stored
            if stored and abs(minutes_between(found[kind], stored)) >= CLOCK_TOLERANCE:
                found["adjusted"] = True
            if kind == "on":
                found["bri"] = item["command"]["body"].get("bri", 254)
        return found

    @staticmethod
    def _stored_time(item):
        """The time by the bridge's own clock at which a daily schedule fires."""
        m = re.search(r"T(\d\d:\d\d)", item.get("localtime", ""))
        return m and m[1]

    def _config(self):
        """The bridge's settings, after giving it a time zone if it has none.

        Without one, a first-generation bridge refuses every schedule.
        """
        config = self.bridge.call("GET", "/config")
        zone = mac_timezone()
        if config.get("timezone") not in (None, "", "none") or not zone:
            return config
        log("the bridge has no time zone, setting it to %s" % zone)
        try:
            self.bridge.call("PUT", "/config", {"timezone": zone})
            for _ in range(5):          # its local time can take a moment to appear
                config = self.bridge.call("GET", "/config")
                if re.match(r"\d{4}-", str(config.get("localtime"))):
                    break
                time.sleep(1)
        except AppError as e:           # if it matters, storing the schedule fails too
            log("time zone not set: %s" % e)
        return config

    def _clock_shift(self):
        """How many minutes the bridge's clock is ahead of this computer's.

        An old bridge can lose the time or sit in the wrong time zone, and it runs
        schedules by its own clock, so stored times are moved by this much.
        """
        config = self._config()
        for key in ("localtime", "UTC"):    # without a time zone it has only UTC
            try:
                clock = calendar.timegm(time.strptime(config.get(key), "%Y-%m-%dT%H:%M:%S"))
            except (TypeError, ValueError):
                continue
            return round((clock - calendar.timegm(time.localtime())) / 60)
        raise AppError("The bridge didn't report its clock, so it can't run a schedule.")

    def _delete_daily(self, keep=()):
        old = [sid for sid in self.daily_on_bridge if sid not in keep]
        for sid in old:
            try:
                self.bridge.call("DELETE", "/schedules/" + sid)
            except AppError as e:
                if e.code != "not_found":
                    raise
            del self.daily_on_bridge[sid]
        if old or keep:
            self.bridge.settle(keep, old)

    def set_daily(self, target, on, off, bri):
        """Store the pair on the bridge, which then runs it without this server."""
        if on == off:
            raise AppError("The on and off times must be different.",
                           status=400, code="bad_request")
        with self.lock:
            self._ids(target)
            self._read_timers()
            shift = self._clock_shift()
            created = []
            try:
                # A slow fade leaves a bulb at minimum, so "on" always sets a level.
                for kind, at, body in (("on", on, {"on": True, "bri": bri}),
                                       ("off", off, {"on": False})):
                    reply = self.bridge.call("POST", "/schedules", daily_schedule(
                        self.bridge.username, DAILY_NAMES[kind], target, at, body, shift))
                    created.append(str(reply[0]["success"]["id"]))
            except AppError:
                for sid in created:
                    try:
                        self.bridge.call("DELETE", "/schedules/" + sid)
                    except AppError:
                        pass
                raise
            self.daily = {"target": target, "on": on, "off": off, "bri": bri}
            self._save()
            self._delete_daily(keep=created)    # the previous pair

    def stop_daily(self):
        with self.lock:
            self._read_timers()
            current = self._daily_status()
            if current and current["enabled"] and current["on"] and current["off"]:
                self.daily = {k: current[k] for k in ("target", "on", "off", "bri")}
                self._save()
            self._delete_daily()

    def sync_daily(self):
        """Store the schedule again if the bridge's clock was changed or lost."""
        with self.lock:
            self._read_timers()
            daily = self._daily_status()
            if not (daily and daily["enabled"] and daily["on"] and daily["off"]):
                return
            shift = self._clock_shift()
            for kind, item in self.daily_on_bridge.values():
                right = add_minutes(daily[kind], shift)
                stored = self._stored_time(item)
                if stored and abs(minutes_between(stored, right)) >= CLOCK_TOLERANCE:
                    log("bridge clock changed, storing the daily schedule again")
                    self.set_daily(daily["target"], daily["on"], daily["off"], daily["bri"])
                    return

    # -- pairing

    def search(self, serial=None):
        """Ask the bridge to look for new bulbs, optionally by serial number."""
        with self.lock:
            self.bridge.call("POST", "/lights",
                             {"deviceid": [serial.upper()]} if serial else None)
            self.search_end = time.monotonic() + SEARCH_SECONDS


# ---------------------------------------------------------------- web

def field(body, name, valid):
    value = body.get(name)
    if not valid(value):
        raise AppError("Invalid value for %s." % name, status=400, code="bad_request")
    return value


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def target(body):
    return field(body, "target", lambda v: isinstance(v, str) and (
        v == ALL or re.fullmatch(r"[0-9]{1,4}", v)))


def is_serial(value):
    return value is None or (
        isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{6}", value))


def bulb(body):
    return field(body, "target", lambda v: v != ALL and target(body))


def is_name(value):
    # The bridge allows 32; count bytes so accented names can't be cut short.
    return (isinstance(value, str) and value == value.strip() and value.isprintable()
            and 1 <= len(value.encode("utf-8", "replace")) <= 32)


def is_time(value):
    return isinstance(value, str) and re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", value)


COMMANDS = {
    "/api/power": lambda lamps, b: lamps.power(
        target(b), field(b, "on", lambda v: isinstance(v, bool))),
    "/api/brightness": lambda lamps, b: lamps.brightness(
        target(b), field(b, "bri", lambda v: is_int(v) and 1 <= v <= 254)),
    "/api/fade": lambda lamps, b: lamps.fade_to(
        target(b), field(b, "direction", lambda v: v in ("in", "out"))),
    "/api/blink": lambda lamps, b: lamps.blink(target(b)),
    "/api/sleep": lambda lamps, b: lamps.sleep(
        target(b), field(b, "minutes", lambda v: is_int(v) and v in SLEEP_MINUTES)),
    "/api/sleep/cancel": lambda lamps, b: lamps.cancel_sleep(target(b)),
    "/api/rename": lambda lamps, b: lamps.rename(bulb(b), field(b, "name", is_name)),
    "/api/daily": lambda lamps, b: lamps.set_daily(
        target(b), field(b, "on", is_time), field(b, "off", is_time),
        field(b, "bri", lambda v: is_int(v) and 1 <= v <= 254)),
    "/api/daily/stop": lambda lamps, b: lamps.stop_daily(),
    "/api/search": lambda lamps, b: lamps.search(field(b, "serial", is_serial)),
}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, lamps, network):
        self.lamps, self.network = lamps, network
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
            self._json(200, self.server.lamps.status())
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
        command(self.server.lamps, self._read_body())
        self._json(200, self.server.lamps.status())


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
    lamps = Lamps(Bridge(config["bridge_ip"], config["username"], config["bridge_port"]))
    # Bind only to the home-network address, and follow it when it changes.
    server = address = None
    waiting = False
    next_sync = 0
    while True:
        current = lan_address(config)
        if current != address and server:
            log("network changed, closing %s" % address)
            server.shutdown()
            server.server_close()
            server = address = None
        if current and not server:
            try:
                server = Server((current, config["port"]), lamps, config["network"])
            except OSError as e:
                log("can't listen on %s:%d: %s" % (current, config["port"], e))
            else:
                address, waiting = current, False
                threading.Thread(target=server.serve_forever, daemon=True).start()
                log("listening on http://%s:%d/" % (address, config["port"]))
        elif not current and not waiting:
            waiting = True
            log("not on the bridge's network, waiting")
        if server and time.time() >= next_sync:
            next_sync = time.time() + CLOCK_CHECK_SECONDS
            try:
                lamps.sync_daily()
            except AppError:
                pass        # already logged; tried again next time
            except (KeyError, TypeError, AttributeError, IndexError) as e:
                log("unexpected bridge reply: %r" % e)
        time.sleep(5)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
