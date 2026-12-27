"""Hue bulbs on a first-generation bridge (v1 API, HTTP)."""
import calendar
import http.client
import json
import os
import re
import secrets
import threading
import time

from common import AppError, log, unreachable

ALL = "all"
FADE_SECONDS = 30
SEARCH_SECONDS = 60
WEEKLY_NAME = "Home remote weekly"
OLD_TIMER_NAME = "Home remote sleep"     # from earlier versions, deleted when seen
MAX_WEEKLY = 40
WEEK = 7 * 1440             # minutes
CLOCK_TOLERANCE = 2         # minutes


def bridge_time(days, at, shift):
    """A repeating v1 time for weekdays (0 = Monday) and HH:MM.

    The bridge runs it by its own clock, which is `shift` minutes ahead of the real
    time, so the time moves by that much, onto another weekday if need be.
    """
    mask, clock = 0, 0
    for day in days:
        moved = (day * 1440 + int(at[:2]) * 60 + int(at[3:]) + shift) % WEEK
        mask |= 64 >> (moved // 1440)
        clock = moved % 1440
    return "W%03d/T%02d:%02d:00" % (mask, clock // 60, clock % 60)


def mac_timezone():
    """This computer's time zone, such as America/New_York, or None."""
    m = re.search(r"zoneinfo/([A-Za-z0-9_+/-]+)$", os.path.realpath("/etc/localtime"))
    return m and m[1]


def clock(config, key):
    """A bridge time as seconds, or None. Local times are read as if they were UTC."""
    try:
        return calendar.timegm(time.strptime(config.get(key), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


class Bridge:
    """Sends one request. Never puts the username in an error or a log."""

    pause = 0.5         # seconds between looks at the schedule list

    def __init__(self, ip, username, port=80, timeout=4):
        self.ip, self.username, self.port, self.timeout = ip, username, port, timeout

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection(self.ip, self.port, timeout=self.timeout)
        try:
            conn.request(method, "/api/%s%s" % (self.username, path),
                         None if body is None else json.dumps(body),
                         {"Content-Type": "application/json"} if body is not None else {})
            data = conn.getresponse().read(1 << 20)
        except (OSError, http.client.HTTPException) as e:
            log("hue bridge unreachable: %s" % (e or type(e).__name__))
            raise unreachable(e, "Can't reach the Hue Bridge. Check that it has power and is "
                                 "plugged into the router.")
        finally:
            conn.close()
        try:
            reply = json.loads(data)
        except ValueError:
            raise AppError("The device at the bridge's address isn't a Hue Bridge.")
        errors = [i["error"] for i in reply if "error" in i] if isinstance(reply, list) else []
        if errors:
            kind = errors[0].get("type")
            if kind == 1:
                raise AppError("The Hue Bridge rejected the username. Check config.json.",
                               code="unauthorized")
            raise AppError("The Hue Bridge refused that: %s." % "; ".join(
                e.get("description", "") for e in errors),
                code="not_found" if kind == 3 else "device_error")
        return reply

    def settle(self, present=(), absent=()):
        """Wait until the bridge's list shows schedules just stored or deleted.

        An old bridge can lag. A schedule that outlives its deletion would keep
        switching the lamps, so deleting is repeated and must succeed.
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


class Hue:
    """Bulb controls. A target is a light ID such as "1", or ALL (bridge group 0).

    The bridge reports a transition's end state as soon as it starts, so fades are
    tracked here. And a bulb that slowly faded off comes back at minimum, so each
    bulb's last level is kept and sent with every "on".
    """

    def __init__(self, bridge, store):
        self.bridge = bridge
        self.store = store
        self.saved = store.section("hue", {"levels": {}})
        self.lock = threading.RLock()
        self.ids = []
        self.fades = {}         # light ID: (direction, monotonic end)
        self.weekly = {}        # schedule ID: (settings, time as stored on the bridge)
        self.old_timers = []    # schedule IDs
        self.loaded = False
        self.search_end = 0

    # -- reading

    def _lights(self):
        lights = self.bridge.call("GET", "/lights")
        for lid in lights:
            if "state" not in lights[lid]:      # early firmware lists names only
                lights[lid] = self.bridge.call("GET", "/lights/" + lid)
        self.ids = sorted(lights, key=int)
        return lights

    def _schedules(self):
        schedules = self.bridge.call("GET", "/schedules")
        for sid in schedules:
            # Early firmware lists names only. Other apps' schedules don't matter here.
            if "command" not in schedules[sid] and schedules[sid].get("name", "").startswith(
                    "Home remote"):
                schedules[sid] = self.bridge.call("GET", "/schedules/" + sid)
        return schedules

    def _read_weekly(self):
        self.weekly, self.old_timers = {}, []
        for sid, item in self._schedules().items():
            name = item.get("name", "")
            if name == OLD_TIMER_NAME:
                self.old_timers.append(sid)
            m = re.fullmatch(r"target=(\w+) days=([0-6]+) at=(\d\d:\d\d)",
                             item.get("description", ""))
            if name.startswith(WEEKLY_NAME) and m:
                body = item["command"]["body"]
                self.weekly[sid] = ({
                    "id": int(sid), "target": m[1], "days": [int(d) for d in m[2]],
                    "time": m[3], "on": body["on"], "bri": body.get("bri")},
                    item.get("localtime", ""))

    def _delete_old_timers(self):
        """Done before the clock is set, which could set them off."""
        for sid in self.old_timers:
            try:
                self.bridge.call("DELETE", "/schedules/" + sid)
            except AppError as e:
                if e.code != "not_found":
                    raise
        self.old_timers = []

    def _targets(self, target):
        if not self.loaded or (target != ALL and target not in self.ids):
            self._lights()
            self.loaded = True
        if target == ALL and self.ids:
            return list(self.ids)
        if target not in self.ids:
            raise AppError("The Hue Bridge doesn't know that bulb.", 404, "not_found")
        return [target]

    def _fade(self, lid, state):
        """The running fade, dropped when finished or overridden elsewhere."""
        fade = self.fades.get(lid)
        if fade:
            changed = state["on"] == (fade[0] == "out") or (
                fade[0] == "in" and state.get("bri") != self._level(lid))
            if changed or time.monotonic() >= fade[1]:
                del self.fades[lid]
        return self.fades.get(lid)

    # -- writing

    def _level(self, lid):
        return self.saved["levels"].get(lid, 254)

    def _keep_levels(self, levels):
        with self.store.lock:
            if any(self.saved["levels"].get(k) != v for k, v in levels.items()):
                self.saved["levels"].update(levels)
                self.store.save()

    def _put(self, target, **state):
        self.bridge.call("PUT", "/groups/0/action" if target == ALL
                         else "/lights/%s/state" % target, state)

    def _put_levels(self, target, ids, **extra):
        if target == ALL and len({self._level(lid) for lid in ids}) == 1:
            self._put(ALL, on=True, bri=self._level(ids[0]), **extra)
        else:
            for lid in ids:
                self._put(lid, on=True, bri=self._level(lid), **extra)

    # -- commands

    def status(self):
        with self.lock:
            lights = self._lights()
            self._read_weekly()
            self.loaded = True
            bulbs, levels = [], {}
            for lid in self.ids:
                state = lights[lid]["state"]
                fade = self._fade(lid, state)
                if state["on"] and not fade:
                    levels[lid] = min(254, max(1, state.get("bri", 254)))
                bulbs.append({
                    "id": lid,
                    "name": lights[lid].get("name", "Bulb " + lid),
                    "on": state["on"] or bool(fade),    # still glowing in a fade-out
                    "bri": levels.get(lid, self._level(lid)),
                    "reachable": state.get("reachable", True),
                    "fade": fade and {"direction": fade[0],
                                      "seconds_left": max(0, round(fade[1] - time.monotonic()))},
                })
            self._keep_levels(levels)
            return {"bulbs": bulbs,
                    "weekly": sorted((w for w, _ in self.weekly.values()),
                                     key=lambda w: (w["time"], w["id"])),
                    "searching": max(0, round(self.search_end - time.monotonic()))}

    def power(self, target, on):
        with self.lock:
            ids = self._targets(target)
            if on:
                self._put_levels(target, ids)
            else:
                self._put(target, on=False)
            for lid in ids:
                self.fades.pop(lid, None)

    def brightness(self, target, bri):
        with self.lock:
            ids = self._targets(target)
            self._put(target, on=True, bri=bri)
            for lid in ids:
                self.fades.pop(lid, None)
            self._keep_levels({lid: bri for lid in ids})

    def fade(self, target, direction):
        with self.lock:
            ids = self._targets(target)
            lights = self._lights()
            # Bulbs already part-way through a change carry on from where they are.
            fresh = [lid for lid in ids if not self._fade(lid, lights[lid]["state"])]
            if direction == "out":
                self._put(target, on=False, transitiontime=FADE_SECONDS * 10)
            else:
                for each in [target] if fresh == ids else fresh:
                    self._put(each, on=True, bri=1, transitiontime=0)
                if fresh:
                    time.sleep(0.3)
                self._put_levels(target, ids, transitiontime=FADE_SECONDS * 10)
            end = time.monotonic() + FADE_SECONDS
            self.fades.update({lid: (direction, end) for lid in ids})

    def blink(self, target):
        with self.lock:
            self._targets(target)
            self._put(target, alert="select")

    # -- weekly schedules, which the bridge runs without this Mac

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

    def _set_clock(self, config):
        """Give the bridge the Mac's time if its own is wrong.

        A first-generation bridge can no longer get the time from the internet. It
        then sits in 1970, and its schedules never run.
        """
        def right(config):
            utc, local = clock(config, "UTC"), clock(config, "localtime")
            return (utc is not None and abs(utc - time.time()) < CLOCK_TOLERANCE * 60
                    and (local is None or abs(local - utc) < 86400))

        if right(config):
            return config
        log("the bridge's clock says %s, setting it" % config.get("UTC"))
        try:
            self.bridge.call("PUT", "/config", {
                "UTC": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())})
            for _ in range(5):
                config = self.bridge.call("GET", "/config")
                if right(config):
                    return config
                time.sleep(2 * self.bridge.pause)
        except AppError as e:
            log("clock not set: %s" % e)
        # A clock that is wrong but running will do: the stored times are moved to match.
        time.sleep(4 * self.bridge.pause)
        later = self.bridge.call("GET", "/config")
        if clock(later, "UTC") is None or clock(later, "UTC") == clock(config, "UTC"):
            raise AppError("The Hue Bridge's clock isn't running and the app couldn't set it, "
                           "so the bridge can't run schedules.")
        return later

    def _clock_shift(self):
        """How many minutes the bridge's clock is ahead of the Mac's.

        It should be none, but the bridge may be in the wrong time zone.
        """
        config = self._set_clock(self._config())
        for key in ("localtime", "UTC"):        # without a time zone it has only UTC
            now = clock(config, key)
            if now is not None:
                return round((now - calendar.timegm(time.localtime())) / 60)
        raise AppError("The Hue Bridge didn't report its clock, so it can't run a schedule.")

    def add_weekly(self, target, days, at, on, bri):
        with self.lock:
            self._targets(target)
            self._read_weekly()
            if len(self.weekly) >= MAX_WEEKLY:
                raise AppError("Too many schedules. Delete one first.", 409, "full")
            self._delete_old_timers()
            days, before = sorted(days), set(self.weekly)
            shift = self._clock_shift()
            path = "/groups/0/action" if target == ALL else "/lights/%s/state" % target
            reply = self.bridge.call("POST", "/schedules", {
                # A bridge lost schedules that shared a name, so each has its own.
                "name": "%s %s" % (WEEKLY_NAME, secrets.token_hex(4)),
                "description": "target=%s days=%s at=%s" % (target, "".join(map(str, days)), at),
                "command": {"address": "/api/%s%s" % (self.bridge.username, path),
                            "method": "PUT",
                            "body": {"on": True, "bri": bri} if on else {"on": False}},
                "localtime": bridge_time(days, at, shift)})
            sid = str(reply[0]["success"]["id"])
            self.bridge.settle(present=[sid, *before])
            self._read_weekly()
            if sid not in self.weekly:
                log("schedule %s was accepted but isn't listed with %s" % (sid, sorted(self.weekly)))
                raise AppError("The Hue Bridge accepted that schedule but didn't keep it.")
            if sid in before or before - set(self.weekly):
                log("schedule %s replaced one of %s" % (sid, sorted(before)))
                raise AppError("The Hue Bridge dropped an earlier schedule when it saved this one. "
                               "Check the list.")

    def delete_weekly(self, wid):
        with self.lock:
            self._read_weekly()
            if str(wid) not in self.weekly:     # never delete another app's schedule
                raise AppError("That schedule no longer exists.", 404, "not_found")
            self.bridge.call("DELETE", "/schedules/%d" % wid)
            self.bridge.settle(absent=[str(wid)])

    def sync_weekly(self):
        """Correct the stored times if the bridge's clock was changed or lost."""
        with self.lock:
            self._read_weekly()
            self._delete_old_timers()
            if not self.weekly:
                return
            shift = self._clock_shift()
            for sid, (w, stored) in self.weekly.items():
                near = {bridge_time(w["days"], w["time"], shift + d)
                        for d in range(1 - CLOCK_TOLERANCE, CLOCK_TOLERANCE)}
                if stored not in near:
                    log("bridge clock changed, correcting weekly schedule %s" % sid)
                    self.bridge.call("PUT", "/schedules/" + sid, {
                        "localtime": bridge_time(w["days"], w["time"], shift)})

    # -- pairing

    def search(self, serial):
        with self.lock:
            self.bridge.call("POST", "/lights",
                             {"deviceid": [serial.upper()]} if serial else None)
            self.search_end = time.monotonic() + SEARCH_SECONDS
