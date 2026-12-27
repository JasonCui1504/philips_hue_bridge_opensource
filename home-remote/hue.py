"""Hue bulbs on a first-generation bridge (v1 API, HTTP)."""
import calendar
import http.client
import json
import os
import re
import threading
import time

from common import AppError, log, unreachable

ALL = "all"
FADE_SECONDS = 30
SEARCH_SECONDS = 60
SLEEP_MINUTES = (10, 20, 30)
SCHEDULE_NAME = "Home remote sleep"
WEEKLY_NAME = "Home remote weekly"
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
        self.timers = {}        # schedule ID: (light ID, end, seconds, starting level)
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

    def _read_timers(self):
        self.timers, self.weekly = {}, {}
        for sid, item in self._schedules().items():
            # Progress is kept in the description, so it survives a restart.
            m = re.fullmatch(r"light=(\d+) end=(\d+) secs=(\d+) from=(\d+)",
                             item.get("description", ""))
            if item.get("name") == SCHEDULE_NAME and m:
                self.timers[sid] = (m[1], int(m[2]), max(1, int(m[3])), int(m[4]))
            m = re.fullmatch(r"target=(\w+) days=([0-6]+) at=(\d\d:\d\d)",
                             item.get("description", ""))
            if item.get("name") == WEEKLY_NAME and m:
                body = item["command"]["body"]
                self.weekly[sid] = ({
                    "id": int(sid), "target": m[1], "days": [int(d) for d in m[2]],
                    "time": m[3], "on": body["on"], "bri": body.get("bri")},
                    item.get("localtime", ""))

    def _targets(self, target):
        if not self.loaded or (target != ALL and target not in self.ids):
            self._lights()
            self._read_timers()
            self.loaded = True
        if target == ALL and self.ids:
            return list(self.ids)
        if target not in self.ids:
            raise AppError("The Hue Bridge doesn't know that bulb.", 404, "not_found")
        return [target]

    def _timer(self, lid):
        now = time.time()
        live = [t for t in self.timers.values() if t[0] == lid and t[1] > now]
        return max(live, key=lambda t: t[1] - t[2]) if live else None      # the newest

    @staticmethod
    def _dimmed(timer):
        _, end, secs, start = timer
        return max(1, round(1 + (start - 1) * min(1, max(0, (end - time.time()) / secs))))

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

    def _delete_timers(self, ids, keep=()):
        old = [s for s, t in self.timers.items() if t[0] in ids and s not in keep]
        for sid in old:
            try:
                self.bridge.call("DELETE", "/schedules/" + sid)
            except AppError as e:
                if e.code != "not_found":       # it already fired
                    raise
            del self.timers[sid]
        if old or keep:
            self.bridge.settle(keep, old)

    def _drop_finished(self):
        """Delete sleep schedules that ran, in case the bridge kept them."""
        for sid in [s for s, t in self.timers.items() if t[1] < time.time() - 120]:
            try:
                self.bridge.call("DELETE", "/schedules/" + sid)
            except AppError as e:
                if e.code != "not_found":
                    continue
            del self.timers[sid]

    # -- commands

    def status(self):
        with self.lock:
            lights = self._lights()
            self._read_timers()
            self.loaded = True
            timed = {t[0] for t in self.timers.values()}
            bulbs, levels = [], {}
            for lid in self.ids:
                state = lights[lid]["state"]
                fade = self._fade(lid, state)
                timer = self._timer(lid) if state["on"] else None
                if state["on"] and not fade and lid not in timed:
                    levels[lid] = min(254, max(1, state.get("bri", 254)))
                bulbs.append({
                    "id": lid,
                    "name": lights[lid].get("name", "Bulb " + lid),
                    "on": state["on"] or bool(fade),    # still glowing in a fade-out
                    "bri": self._dimmed(timer) if timer
                    else levels.get(lid, self._level(lid)),
                    "reachable": state.get("reachable", True),
                    "fade": fade and {"direction": fade[0],
                                      "seconds_left": max(0, round(fade[1] - time.monotonic()))},
                    "sleep": timer and {"minutes": timer[2] // 60, "at": timer[1],
                                        "seconds_left": max(0, round(timer[1] - time.time()))},
                })
            self._keep_levels(levels)
            return {"bulbs": bulbs,
                    "weekly": sorted((w for w, _ in self.weekly.values()),
                                     key=lambda w: (w["time"], w["id"])),
                    "searching": max(0, round(self.search_end - time.monotonic()))}

    def power(self, target, on):
        with self.lock:
            ids = self._targets(target)
            self._delete_timers(ids)
            if on:
                self._put_levels(target, ids)
            else:
                self._put(target, on=False)
            for lid in ids:
                self.fades.pop(lid, None)

    def brightness(self, target, bri):
        with self.lock:
            ids = self._targets(target)
            self._delete_timers(ids)
            self._put(target, on=True, bri=bri)
            for lid in ids:
                self.fades.pop(lid, None)
            self._keep_levels({lid: bri for lid in ids})

    def fade(self, target, direction):
        with self.lock:
            ids = self._targets(target)
            lights = self._lights()
            # Bulbs already part-way through a change carry on from where they are.
            fresh = [lid for lid in ids if not self._fade(lid, lights[lid]["state"])
                     and not (lights[lid]["state"]["on"] and self._timer(lid))]
            self._delete_timers(ids)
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

    def sleep(self, target, minutes):
        """Dim over the period, then a schedule on the bridge switches the bulb off.

        One schedule per bulb, even for ALL, so each can be cancelled by itself.
        """
        with self.lock:
            ids = self._targets(target)
            lights = self._lights()
            self._read_timers()
            self._drop_finished()
            timed = {t[0] for t in self.timers.values()}
            secs, starts = minutes * 60, {}
            end = int(time.time()) + secs
            for lid in ids:
                state, timer = lights[lid]["state"], self._timer(lid)
                fade = self._fade(lid, state)
                if not state["on"] or not state.get("reachable", True) or (
                        fade and fade[0] == "out"):
                    continue
                starts[lid] = self._dimmed(timer) if timer else state.get("bri", 254)
                if lid not in timed:
                    self._keep_levels({lid: starts[lid]})
            if not starts:
                raise AppError("Turn a bulb on before starting a sleep timer.", 409, "off")
            self._config()
            created, dimming = {}, set()
            try:
                # Every "off" is stored first, so no dim can be left without an end.
                for lid, start in starts.items():
                    reply = self.bridge.call("POST", "/schedules", {
                        "name": SCHEDULE_NAME,
                        "description": "light=%s end=%d secs=%d from=%d" % (lid, end, secs, start),
                        "command": {
                            "address": "/api/%s/lights/%s/state" % (self.bridge.username, lid),
                            "method": "PUT", "body": {"on": False}},
                        "localtime": "PT00:%02d:00" % minutes})
                    sid = str(reply[0]["success"]["id"])
                    created[sid] = lid
                    self.timers[sid] = (lid, end, secs, start)
                for lid in starts:
                    self._put(lid, bri=1, transitiontime=secs * 10)
                    dimming.add(lid)
            except AppError:
                for sid, lid in created.items():
                    if lid not in dimming:
                        try:
                            self.bridge.call("DELETE", "/schedules/" + sid)
                            del self.timers[sid]
                        except AppError:
                            pass
                raise
            for lid in starts:
                self.fades.pop(lid, None)
            self._delete_timers(list(starts), keep=created)

    def cancel_sleep(self, target):
        """Remove the timer and hold each bulb at the level it has dimmed to."""
        with self.lock:
            ids = self._targets(target)
            lights = self._lights()
            self._read_timers()
            timers = {lid: self._timer(lid) for lid in ids}
            self._delete_timers(ids)
            for lid, timer in timers.items():
                if timer and lights[lid]["state"]["on"]:
                    self._put(lid, bri=self._dimmed(timer))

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

    def _clock_shift(self):
        """How many minutes the bridge's clock is ahead of the Mac's.

        An old bridge can lose the time or sit in the wrong time zone.
        """
        config = self._config()
        for key in ("localtime", "UTC"):        # without a time zone it has only UTC
            try:
                clock = calendar.timegm(time.strptime(config.get(key), "%Y-%m-%dT%H:%M:%S"))
            except (TypeError, ValueError):
                continue
            return round((clock - calendar.timegm(time.localtime())) / 60)
        raise AppError("The Hue Bridge didn't report its clock, so it can't run a schedule.")

    def add_weekly(self, target, days, at, on, bri):
        with self.lock:
            self._targets(target)
            self._read_timers()
            if len(self.weekly) >= MAX_WEEKLY:
                raise AppError("Too many schedules. Delete one first.", 409, "full")
            days = sorted(days)
            path = "/groups/0/action" if target == ALL else "/lights/%s/state" % target
            reply = self.bridge.call("POST", "/schedules", {
                "name": WEEKLY_NAME,
                "description": "target=%s days=%s at=%s" % (target, "".join(map(str, days)), at),
                "command": {"address": "/api/%s%s" % (self.bridge.username, path),
                            "method": "PUT",
                            "body": {"on": True, "bri": bri} if on else {"on": False}},
                "localtime": bridge_time(days, at, self._clock_shift())})
            self.bridge.settle(present=[str(reply[0]["success"]["id"])])

    def delete_weekly(self, wid):
        with self.lock:
            self._read_timers()
            if str(wid) not in self.weekly:     # never delete another app's schedule
                raise AppError("That schedule no longer exists.", 404, "not_found")
            self.bridge.call("DELETE", "/schedules/%d" % wid)
            self.bridge.settle(absent=[str(wid)])

    def sync_weekly(self):
        """Correct the stored times if the bridge's clock was changed or lost."""
        with self.lock:
            self._read_timers()
            self._drop_finished()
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
