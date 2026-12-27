"""An old Wemo Mini plug, the timers this Mac runs for it, and its own schedules."""
import base64
import datetime
import html
import http.client
import random
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import wemo_rules
from common import AppError, log, unreachable

PORTS = (49152, 49153, 49154, 49155)
GRACE = 60              # an action more than this many seconds late is skipped
SCAN_EVERY = 120        # seconds between scans of the network
MAX_ITEMS = 50
SYNC_EVERY = 3600       # seconds between checks of the plug's clock and schedules
SYNC_RETRY = 60


class Plug:
    """Finds the plug and sends it on, off and "are you on?"."""

    def __init__(self, ip, network, store, ports=PORTS, timeout=2, at_home=lambda: True):
        self.ip, self.network, self.store = ip, network, store
        self.ports, self.timeout = tuple(ports), timeout
        self.at_home = at_home      # never scan somebody else's network
        self.saved = store.section("wemo", {"location": None})
        self.scanning = False
        self.next_scan = 0
        location = self.saved["location"]
        if location and location.get("configured") != ip:
            self.saved["location"] = None       # the config was changed

    @property
    def name(self):
        return (self.saved["location"] or {}).get("name") or "Wemo"

    # -- finding it

    def _http(self, ip, port, method, path, body=None, headers=None, timeout=None):
        conn = http.client.HTTPConnection(ip, port, timeout=timeout or self.timeout)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read(wemo_rules.MAX_FILE)
        finally:
            conn.close()

    def _probe(self, ip, port, timeout):
        try:
            status, data = self._http(ip, port, "GET", "/setup.xml", timeout=timeout)
        except (OSError, http.client.HTTPException):
            return None
        text = data.decode("utf-8", "replace")

        def tag(name):
            m = re.search(r"<%s>([^<]*)</%s>" % (name, name), text)
            return html.unescape(m[1]).strip() if m else ""
        if status != 200 or not tag("deviceType").startswith("urn:Belkin:device:"):
            return None
        return {"configured": self.ip, "ip": ip, "port": port, "udn": tag("UDN"),
                "name": tag("friendlyName")}

    def _look(self, hosts, timeout):
        """Belkin devices on these addresses that could be our plug."""
        jobs = [(ip, port, timeout) for ip in hosts for port in self.ports]
        with ThreadPoolExecutor(min(64, len(jobs))) as pool:
            found = [d for d in pool.map(lambda job: self._probe(*job), jobs) if d]
        known = (self.saved["location"] or {}).get("udn")
        if known:
            found = [d for d in found if d["udn"] == known]
        return found

    def _use(self, device):
        log("wemo found at %s:%d" % (device["ip"], device["port"]))
        with self.store.lock:
            self.saved["location"] = device
            self.store.save()

    def hosts(self):
        return [str(ip) for ip in self.network.hosts()]

    def scan(self):
        """Search the whole subnet. Another Wemo is never picked by mistake."""
        try:
            log("wemo not at its address, scanning the network")
            found = {d["udn"]: d for d in self._look(self.hosts(), 1)}
            if len(found) == 1:
                self._use(next(iter(found.values())))
            else:
                log("scan found %d possible plugs" % len(found))
        except Exception as e:
            log("scan failed: %r" % e)
        finally:
            self.next_scan = time.monotonic() + SCAN_EVERY
            self.scanning = False

    def _start_scan(self):
        if not self.scanning and time.monotonic() >= self.next_scan and self.at_home():
            self.scanning = True
            threading.Thread(target=self.scan, daemon=True).start()

    # -- talking to it

    def _soap(self, action, value="", service="basicevent", timeout=None):
        kind = "urn:Belkin:service:%s:1" % service
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                '<u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>'
                % (action, kind, value, action)).encode()
        headers = {"Content-Type": 'text/xml; charset="utf-8"',
                   "SOAPACTION": '"%s#%s"' % (kind, action)}

        def send(place):
            status, data = self._http(place["ip"], place["port"], "POST",
                                      "/upnp/control/%s1" % service, body, headers, timeout)
            return status, data.decode("utf-8", "replace")
        place, problem = self.saved["location"], None
        if place:
            try:
                return send(place)
            except (OSError, http.client.HTTPException) as e:
                problem = e
        # The port changes now and then, so look at the last address first.
        for ip in dict.fromkeys([place["ip"] if place else self.ip, self.ip]):
            found = self._look([ip], self.timeout)
            if found:
                self._use(found[0])
                try:
                    return send(found[0])
                except (OSError, http.client.HTTPException) as e:
                    log("wemo didn't answer: %s" % (e or type(e).__name__))
        self._start_scan()
        raise unreachable(problem, "Can't reach the Wemo plug. Check that it's plugged in and "
                                   "on the Wi-Fi.")

    @staticmethod
    def _state(reply):
        """True, False, or None if the reply holds no state (some say "Error")."""
        m = re.search(r"<BinaryState>\s*(\d+)", reply[1])
        return None if reply[0] != 200 or not m else m[1] != "0"

    def get(self):
        state = self._state(self._soap("GetBinaryState"))
        if state is None:
            raise AppError("The Wemo plug sent an unexpected reply.")
        return state

    def set(self, on):
        reply = self._soap("SetBinaryState", "<BinaryState>%d</BinaryState>" % on)
        # It answers "Error" when it is already in that state, so ask before failing.
        if self._state(reply) != on and self.get() != on:
            raise AppError("The Wemo plug didn't switch. Try again.")

    # -- its own clock and schedules

    def _ask(self, service, action, value="", timeout=10):
        status, text = self._soap(action, value, service, timeout)
        if status != 200 or re.search(r"<(\w+:)?Fault>", text):    # some send errors as 200
            log("wemo refused %s: %d %s" % (action, status, text[:300]))
            raise AppError("The Wemo plug refused to store its schedule or clock.")
        return text

    def set_clock(self):
        """Give the plug this Mac's time. It doesn't know it by itself."""
        now = time.time()
        self._ask("timesync", "TimeSync", (
            "<UTC>%d</UTC><TimeZone>%s</TimeZone><dst>%d</dst><DstSupported>%d</DstSupported>"
            % (now, zone(time.timezone), time.localtime(now).tm_isdst > 0, time.daylight != 0)))

    def fetch_rules(self):
        """The plug's schedule file as (version, zip), a blank one if it has none."""
        reply = self._ask("rules", "FetchRules")
        version = re.search(r"<ruleDbVersion>\s*(\d+)", reply)
        path = re.search(r"<ruleDbPath>\s*([^<\s]+)", reply)
        if not version or not path:
            raise AppError("This Wemo plug can't store schedules.")
        place = self.saved["location"]
        try:        # only ever ask the plug itself, whatever address the reply names
            status, data = self._http(place["ip"], place["port"], "GET",
                                      urllib.parse.urlsplit(path[1]).path, timeout=10)
        except (OSError, http.client.HTTPException) as e:
            raise AppError("The Wemo plug stopped answering. Try again.") from e
        if status not in (200, 404):
            raise AppError("The Wemo plug didn't hand over its schedules.")
        return int(version[1]), data if status == 200 else wemo_rules.blank_file()

    def store_rules(self, version, data):
        # The CDATA markers must be escaped, and processDb makes the plug use the file.
        reply = self._ask("rules", "StoreRules",
                          "<ruleDbVersion>%d</ruleDbVersion><processDb>1</processDb>"
                          "<ruleDbBody>&lt;![CDATA[%s]]&gt;</ruleDbBody>"
                          % (version, base64.b64encode(data).decode()), 30)
        if "successful" not in reply.lower():
            raise AppError("The Wemo plug didn't accept the schedule.")


# ---------------------------------------------------------------- times

def zone(seconds_west):
    """The standard time zone as the plug wants it, such as -07.00."""
    hours = -seconds_west / 3600
    return ("-" if hours < 0 else "") + "%05.2f" % abs(hours)


def clock_on(day, at):
    """The timestamp of HH:MM, local time, on a date."""
    return time.mktime((day.year, day.month, day.day, int(at[:2]), int(at[3:]), 0, 0, 0, -1))


def next_time(days, at, after):
    """The first HH:MM on one of the weekdays (0 = Monday) after a timestamp."""
    first = datetime.date.fromtimestamp(after)
    for i in range(9):
        day = first + datetime.timedelta(days=i)
        if day.weekday() in days and clock_on(day, at) > after:
            return clock_on(day, at)
    raise ValueError("no day chosen")


def plan_away(start, end, now, after, rng=random):
    """Random on/off times for the next evening, as ([[time, on], ...], its end).

    Evenings that end by `after` are done. The plan always ends with "off".
    """
    first = datetime.date.fromtimestamp(now)
    for i in range(-1, 4):
        day = first + datetime.timedelta(days=i)
        opens, closes = clock_on(day, start), clock_on(day, end)
        if closes <= opens:
            closes = clock_on(day + datetime.timedelta(days=1), end)
        if closes <= after or closes - now < 1200:
            continue
        minutes = 60
        t = max(opens, now) + rng.uniform(1, 10 if opens < now else 20) * minutes
        plan = []
        while t < closes - 10 * minutes:
            plan.append([round(t), True])
            last = closes - rng.uniform(0, 9) * minutes
            t = min(t + rng.uniform(20, 75) * minutes, last)
            plan.append([round(t), False])
            t += rng.uniform(5, 30) * minutes
        if plan:
            return plan, closes
    return [], after


# ---------------------------------------------------------------- engine

class Wemo:
    """Runs the plug's timers and away mode, and keeps them on disk.

    The plug runs the weekly schedules itself. The Mac keeps a copy, and while it is at
    home it sets the plug's clock and puts back schedules that went missing.

    Actions are removed from disk before they run, so none can run twice. One that
    is more than GRACE seconds late, usually because the Mac slept, is skipped.
    """

    def __init__(self, plug, store):
        self.plug, self.store = plug, store
        self.saved = store.section("wemo", {
            "timers": [], "weekly": [], "next_id": 1, "was_on": None, "skipped": [],
            "rules_unsure": False,      # may the plug hold something else than "weekly"?
            "auto_off": {"minutes": None, "at": None},
            "away": {"enabled": False, "start": None, "end": None, "plan": [], "until": 0}})
        self.io = threading.RLock()     # one conversation with the plug at a time
        self.lock = store.lock
        self.pending = []               # due actions, retried until GRACE runs out
        self.next_sync = 0
        self.sync_error = None
        self.settle = 2                 # seconds the plug gets to store schedules
        self.on = None
        self.error = None
        self.next_poll = 0
        self.watched = 0

    # -- the plug

    def _seen(self, on):
        """Note the plug's state, and start or stop the auto-off countdown."""
        with self.lock:
            if self.on is None:         # back after a gap: it may have lost its clock
                self.next_sync = 0
            self.on, self.error = on, None
            if on != self.saved["was_on"]:
                self.saved["was_on"] = on
                auto = self.saved["auto_off"]
                auto["at"] = (round(time.time()) + auto["minutes"] * 60
                              if on and auto["minutes"] else None)
                self.store.save()

    def _failed(self, error):
        self.on, self.error = None, str(error)

    def _switch(self, on):
        with self.io:
            try:
                self.plug.set(on)
            except AppError as e:
                self._failed(e)
                raise
            self._seen(on)

    def poll(self):
        with self.io:
            try:
                self._seen(self.plug.get())
            except AppError as e:
                self._failed(e)
        active = time.monotonic() - self.watched < 15
        self.next_poll = time.monotonic() + (4 if active else 20)

    # -- the schedules on the plug

    def _push(self, items):
        """Make the plug hold exactly these weekly schedules, and check that it does."""
        with self.io:
            self.plug.set_clock()
            version, data = self.plug.fetch_rules()
            wanted = wemo_rules.wanted(items)
            if wemo_rules.ours(data) != wanted:
                with self.lock:
                    self.saved["rules_unsure"] = True
                    self.store.save()
                self.next_sync = time.time() + SYNC_RETRY
                self.plug.store_rules(version + 1, wemo_rules.replace(
                    data, self.plug.saved["location"]["udn"], items))
                for _ in range(3):
                    time.sleep(self.settle)
                    if wemo_rules.ours(self.plug.fetch_rules()[1]) == wanted:
                        break
                else:
                    raise AppError("The Wemo plug didn't keep the schedule. Try again.")
                log("weekly schedules stored on the plug: %d" % len(wanted))
            with self.lock:
                self.sync_error = None
                self.saved["weekly"] = items
                self.saved["rules_unsure"] = False
                self.store.save()
            self.next_sync = time.time() + SYNC_EVERY

    def sync(self):
        """Refresh the plug's clock and repair its schedules, if it has any of ours."""
        with self.io:
            if not self.saved["weekly"] and not self.saved["rules_unsure"]:
                return
            self.next_sync = time.time() + SYNC_RETRY
            try:
                self._push(self.saved["weekly"])
            except AppError as e:
                self.sync_error = str(e)

    # -- the clock

    def _skip(self, what, at, on, reason):
        log("skipped: %s, turn %s (%s)" % (what, "on" if on else "off", reason))
        self.saved["skipped"] = (self.saved["skipped"] + [
            {"what": what, "at": at, "on": on, "reason": reason}])[-5:]

    def _collect(self, now):
        """Take every action that has come due off the books."""
        due, s = [], self.saved
        for timer in [t for t in s["timers"] if t["at"] <= now]:
            s["timers"].remove(timer)
            due.append(("Timer", timer["at"], timer["on"]))
        if s["auto_off"]["at"] and s["auto_off"]["at"] <= now:
            due.append(("Auto-off", s["auto_off"]["at"], False))
            s["auto_off"]["at"] = None
        away = s["away"]
        if away["enabled"]:
            passed = [step for step in away["plan"] if step[0] <= now]
            if passed:      # after a gap, only the newest step matters
                away["plan"] = [step for step in away["plan"] if step[0] > now]
                due.append(("Away mode", passed[-1][0], passed[-1][1]))
            if not away["plan"]:
                old = away["until"]
                away["plan"], away["until"] = plan_away(away["start"], away["end"], now, old)
                if away["plan"]:
                    due.append(None)        # only to save the new plan
        return due

    def tick(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            due = self._collect(now)
            if due:
                fresh = sorted((d for d in due if d), key=lambda d: d[1])
                for what, at, on in fresh:
                    if now - at > GRACE:
                        self._skip(what, at, on, "the Mac was asleep")
                    else:
                        self.pending.append((what, at, on))
                self.store.save()
            waiting = list(self.pending)
        for action in waiting:
            what, at, on = action
            with self.io:
                with self.lock:
                    if action not in self.pending:      # overtaken by a tap
                        continue
                try:
                    self._switch(on)
                    log("%s: turned %s" % (what, "on" if on else "off"))
                except AppError:
                    if time.time() - at <= GRACE:
                        return              # keep the order; try again next time
                    with self.lock:
                        self._skip(what, at, on, "the plug didn't answer")
                        self.store.save()
                with self.lock:
                    if action in self.pending:
                        self.pending.remove(action)

    def run(self):
        while True:
            try:
                self.tick()
                if time.monotonic() >= self.next_poll:
                    self.poll()
                if self.on is not None and time.time() >= self.next_sync:
                    self.sync()
            except Exception as e:          # the clock must never stop
                log("wemo engine: %r" % e)
            time.sleep(1)

    # -- commands

    def status(self):
        self.watched = time.monotonic()
        now = time.time()
        with self.lock:
            s = self.saved
            coming = [("timer", t["id"], t["at"], t["on"]) for t in s["timers"]]
            coming += [("weekly", w["id"], next_time(w["days"], w["time"], now), w["on"])
                       for w in s["weekly"] if w["enabled"]]
            if s["auto_off"]["at"]:
                coming.append(("auto", 0, s["auto_off"]["at"], False))
            if s["away"]["enabled"] and s["away"]["plan"]:
                coming.append(("away", 0, *s["away"]["plan"][0]))
            return {
                "name": self.plug.name, "on": self.on, "error": self.error,
                "scanning": self.plug.scanning,
                "upcoming": [{"kind": kind, "id": i, "at": at, "on": on,
                              "seconds_left": max(0, round(at - now))}
                             for kind, i, at, on in sorted(coming, key=lambda c: c[2])],
                "weekly": [{k: w[k] for k in ("id", "days", "time", "on", "enabled")}
                           for w in s["weekly"]],
                "weekly_error": self.sync_error,
                "auto_off": s["auto_off"]["minutes"],
                "away": {k: s["away"][k] for k in ("enabled", "start", "end")},
                "skipped": [dict(x) for x in s["skipped"]]}

    def power(self, on):
        with self.io:
            with self.lock:
                self.pending.clear()        # a tap beats an action still retrying
            self._switch(on)

    def _new_id(self):
        self.saved["next_id"] += 1
        return self.saved["next_id"] - 1

    def add_timer(self, minutes, on):
        with self.lock:
            if len(self.saved["timers"]) >= MAX_ITEMS:
                raise AppError("Too many timers. Cancel one first.", 409, "full")
            self.saved["timers"].append(
                {"id": self._new_id(), "at": round(time.time()) + minutes * 60, "on": on})
            self.store.save()

    def add_weekly(self, days, at, on):
        with self.io:
            items = self.saved["weekly"]
            if len(items) >= MAX_ITEMS:
                raise AppError("Too many schedules. Delete one first.", 409, "full")
            with self.lock:
                item = {"id": self._new_id(), "days": sorted(days), "time": at, "on": on,
                        "enabled": True}
            self._push(items + [item])

    def _change_weekly(self, wid, change):
        """Store the schedules with this one changed, or gone if change is None."""
        with self.io:
            items = self.saved["weekly"]
            if not any(w["id"] == wid for w in items):
                raise AppError("That schedule no longer exists.", 404, "not_found")
            self._push([{**w, **change} if w["id"] == wid else w for w in items
                        if w["id"] != wid or change is not None])

    def enable_weekly(self, wid, enabled):
        self._change_weekly(wid, {"enabled": enabled})

    def delete_weekly(self, wid):
        self._change_weekly(wid, None)

    def cancel(self, kind, item):
        """Cancel something upcoming. A weekly schedule is paused."""
        if kind == "weekly":
            return self.enable_weekly(item, False)
        with self.lock:
            s = self.saved
            if kind == "timer":
                s["timers"] = [t for t in s["timers"] if t["id"] != item]
            elif kind == "auto":
                s["auto_off"]["at"] = None
            else:
                s["away"].update(enabled=False, plan=[], until=0)
            self.store.save()

    def auto_off(self, minutes):
        """Switch off this long after the plug comes on, however it was turned on."""
        with self.lock:
            on = self.saved["was_on"]
            self.saved["auto_off"] = {
                "minutes": minutes,
                "at": round(time.time()) + minutes * 60 if minutes and on else None}
            self.store.save()

    def away(self, enabled, start, end):
        with self.lock:
            now = time.time()
            plan, until = plan_away(start, end, now, 0) if enabled else ([], 0)
            self.saved["away"] = {"enabled": enabled, "start": start, "end": end,
                                  "plan": plan, "until": until}
            self.store.save()

    def clear_skipped(self):
        with self.lock:
            self.saved["skipped"] = []
            self.store.save()
