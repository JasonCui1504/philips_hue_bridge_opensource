import datetime
import http.client
import ipaddress
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]

import common  # noqa: E402
import hue  # noqa: E402
import server  # noqa: E402
import wemo  # noqa: E402
import wemo_rule_test as rule_test  # noqa: E402
from fake_devices import USER, FakeBridge, FakePlug  # noqa: E402

LOCAL = ipaddress.IPv4Network("127.0.0.0/24")


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "state.json")
        for module in (common, hue, server, wemo):
            quiet = mock.patch.object(module, "log")
            quiet.start()
            self.addCleanup(quiet.stop)
        self.bridge = self.started(FakeBridge())
        self.plug = self.started(FakePlug())
        self.store = common.Store(self.path)
        self.hue = self.new_hue()
        self.wemo = self.new_wemo()
        self.app = server.Server(("127.0.0.1", 0), LOCAL, self.hue, self.wemo)
        threading.Thread(target=self.app.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)

    def started(self, fake):
        self.addCleanup(fake.server_close)
        self.addCleanup(fake.shutdown)
        return fake.start()

    def new_hue(self, user=USER, port=None):
        return hue.Hue(hue.Bridge("127.0.0.1", user, port or self.bridge.server_port, 1), self.store)

    def new_wemo(self, ip="127.0.0.1", ports=None, store=None):
        store = store or self.store
        return wemo.Wemo(wemo.Plug(ip, LOCAL, store, ports or [1, self.plug.server_port], 1), store)

    def request(self, method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.server_port, timeout=10)
        self.addCleanup(conn.close)
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
            body = body if isinstance(body, str) else json.dumps(body)
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        return response.status, response.read()

    def post(self, path, expect=200, **body):
        status, data = self.request("POST", "/api/" + path, body)
        self.assertEqual(status, expect, data)
        return json.loads(data)

    def get(self, side):
        status, data = self.request("GET", "/api/%s/state" % side)
        self.assertEqual(status, 200, data)
        return json.loads(data)


class HueTest(Base):
    def puts(self):
        found = [(p, b) for m, p, b in self.bridge.writes if m == "PUT"]
        self.bridge.writes.clear()
        return found

    def test_state(self):
        self.bridge.lights["2"]["state"]["reachable"] = False
        same = {"on": True, "bri": 200, "fade": None, "sleep": None}
        self.assertEqual(self.get("hue"), {"searching": 0, "weekly": [], "bulbs": [
            {"id": "1", "name": "Lux Lamp 1", "reachable": True, **same},
            {"id": "2", "name": "Lux Lamp 2", "reachable": False, **same}]})

    def test_one_bulb(self):
        self.get("hue")
        one = {"target": "2"}
        self.assertEqual([b["on"] for b in self.post("hue/power", on=False, **one)["bulbs"]],
                         [True, False])
        self.bridge.lights["2"]["state"]["bri"] = 1     # as after a slow fade to off
        self.post("hue/power", on=True, **one)
        self.post("hue/brightness", bri=1, **one)
        self.post("hue/blink", **one)
        self.assertEqual([b for p, b in self.puts() if p == "lights/2/state"], [
            {"on": False}, {"on": True, "bri": 200}, {"on": True, "bri": 1}, {"alert": "select"}])

    def test_both_use_the_group(self):
        self.get("hue")
        for path, body, sent in (
                ("power", {"on": False}, {"on": False}),
                ("power", {"on": True}, {"on": True, "bri": 200}),
                ("brightness", {"bri": 50}, {"on": True, "bri": 50}),
                ("blink", {}, {"alert": "select"}),
                ("fade", {"direction": "out"}, {"on": False, "transitiontime": 300}),
                # part-way through a fade it carries on, with no jump to minimum
                ("fade", {"direction": "in"}, {"on": True, "bri": 50, "transitiontime": 300})):
            self.post("hue/" + path, target="all", **body)
            self.assertEqual(self.puts(), [("groups/0/action", sent)])

    def test_fade_in_from_off(self):
        self.get("hue")
        self.post("hue/power", target="1", on=False)
        self.puts()
        state = self.post("hue/fade", target="1", direction="in")
        self.assertEqual([b for _, b in self.puts()], [
            {"on": True, "bri": 1, "transitiontime": 0},
            {"on": True, "bri": 200, "transitiontime": 300}])
        self.assertEqual(state["bulbs"][0]["fade"]["direction"], "in")

    def test_fade_out_shows_as_on_until_done(self):
        bulb = self.post("hue/fade", target="1", direction="out")["bulbs"][0]
        self.assertEqual((bulb["on"], bulb["fade"]["direction"]), (True, "out"))
        self.hue.fades["1"] = ("out", time.monotonic() - 1)
        self.assertFalse(self.get("hue")["bulbs"][0]["on"])

    def test_both_keep_their_own_levels(self):
        self.bridge.lights["2"]["state"]["bri"] = 90
        self.get("hue")
        self.post("hue/power", target="all", on=False)
        state = self.post("hue/power", target="all", on=True)
        self.assertEqual([b["bri"] for b in state["bulbs"]], [200, 90])

    def test_sleep_both_then_take_over_one(self):
        for minutes in (10, 20, 30):
            state = self.post("hue/sleep", target="all", minutes=minutes)
            self.assertEqual([b["sleep"]["minutes"] for b in state["bulbs"]], [minutes] * 2)
            self.assertEqual(self.puts(), [("lights/%d/state" % i,
                                           {"bri": 1, "transitiontime": minutes * 600})
                                          for i in (1, 2)])
            self.assertEqual(len(self.bridge.schedules), 2)
        item = list(self.bridge.schedules.values())[1]
        self.assertEqual(item["localtime"], "PT00:30:00")
        self.assertEqual(item["command"], {"address": "/api/%s/lights/2/state" % USER,
                                           "method": "PUT", "body": {"on": False}})
        state = self.post("hue/brightness", target="1", bri=9)
        self.assertEqual([bool(b["sleep"]) for b in state["bulbs"]], [False, True])

    def test_cancel_sleep_after_restart_holds_the_level(self):
        self.get("hue")
        self.post("hue/sleep", target="1", minutes=10)
        now = time.time()
        with mock.patch.object(hue.time, "time", lambda: now + 300):
            again = self.new_hue()
            self.assertAlmostEqual(again.status()["bulbs"][0]["bri"], 100, delta=2)
            again.cancel_sleep("1")
        self.assertAlmostEqual(self.puts()[-1][1]["bri"], 100, delta=2)
        self.assertEqual(self.bridge.schedules, {})
        self.assertEqual(self.store.data["hue"]["levels"]["1"], 200)

    def test_failed_sleep_leaves_nothing_behind(self):
        self.bridge.fail = ("POST", "schedules")
        self.post("hue/sleep", 502, target="all", minutes=10)
        self.assertEqual(self.puts(), [])
        self.bridge.fail = ("PUT", "lights")
        self.post("hue/sleep", 502, target="all", minutes=10)
        self.assertEqual(self.bridge.schedules, {})

    def test_sleep_needs_a_lit_bulb_and_leaves_other_schedules(self):
        self.bridge.schedules["99"] = {"name": "Wake up"}
        self.bridge.lights["1"]["state"]["on"] = False
        self.assertEqual(self.post("hue/sleep", 409, target="1", minutes=10)["code"], "off")
        self.post("hue/sleep", target="all", minutes=10)
        self.post("hue/sleep/cancel", target="all")
        self.assertEqual(list(self.bridge.schedules), ["99"])

    WEEKLY = {"target": "all", "days": [6, 0], "time": "18:05", "on": True, "bri": 120}

    def test_weekly_is_stored_on_the_bridge(self):
        state = self.post("hue/weekly", **self.WEEKLY)
        self.assertEqual(state["weekly"], [{**self.WEEKLY, "days": [0, 6], "id": 1}])
        (item,) = self.bridge.schedules.values()
        self.assertEqual(item["localtime"], "W065/T18:05:00")       # Monday 64, Sunday 1
        self.assertEqual(item["command"], {"address": "/api/%s/groups/0/action" % USER,
                                           "method": "PUT", "body": {"on": True, "bri": 120}})
        self.assertNotIn("autodelete", item)
        self.post("hue/weekly", **{**self.WEEKLY, "target": "2", "on": False})
        item = self.bridge.schedules["2"]
        self.assertEqual((item["command"]["address"], item["command"]["body"]),
                         ("/api/%s/lights/2/state" % USER, {"on": False}))
        self.assertEqual(self.new_hue().status()["weekly"], self.get("hue")["weekly"])

    def test_weekly_delete_only_our_own(self):
        self.bridge.schedules["99"] = {"name": "Wake up"}
        self.post("hue/weekly", **self.WEEKLY)
        self.post("hue/sleep", target="all", minutes=10)
        self.post("hue/power", target="all", on=False)      # cancels sleep, not weekly
        self.post("hue/weekly/delete", 404, id=99)
        self.assertEqual(self.post("hue/weekly/delete", id=1)["weekly"], [])
        self.assertEqual(list(self.bridge.schedules), ["99"])

    def test_bridge_time(self):
        for days, at, shift, expected in (
                ([0, 1, 2, 3, 4, 5, 6], "18:00", 0, "W127/T18:00:00"),
                ([0], "23:30", 60, "W032/T00:30:00"),               # into Tuesday
                ([0], "00:30", -60, "W001/T23:30:00"),              # back to Sunday
                ([4], "12:00", -3 * 1440 - 90, "W032/T10:30:00"),   # days behind
                ([4], "12:00", hue.WEEK * 52 + 5, "W004/T12:05:00")):
            self.assertEqual(hue.bridge_time(days, at, shift), expected)

    def test_weekly_follows_the_bridge_clock(self):
        self.bridge.clock_error = 86400
        self.post("hue/weekly", **self.WEEKLY)
        self.assertEqual(self.bridge.schedules["1"]["localtime"], "W096/T18:05:00")
        self.hue.sync_weekly()
        self.assertEqual(len(self.bridge.writes), 1)        # nothing to correct
        self.bridge.clock_error = 0
        self.hue.sync_weekly()
        self.assertEqual(self.bridge.schedules["1"]["localtime"], "W065/T18:05:00")
        self.assertEqual(self.get("hue")["weekly"][0]["time"], "18:05")

    def test_pairing(self):
        del self.bridge.lights["2"]
        self.bridge.unpaired = 1
        state = self.post("hue/search", serial="ab12cd")
        self.assertEqual([b["id"] for b in state["bulbs"]], ["1", "2"])
        self.assertGreater(state["searching"], 0)
        self.post("hue/search", serial=None)
        self.assertEqual([b for _, _, b in self.bridge.writes], [{"deviceid": ["AB12CD"]}, None])

    def test_errors(self):
        self.assertEqual(self.post("hue/blink", 404, target="7")["code"], "not_found")
        self.app.sides["hue"] = (self.new_hue(port=1), server.HUE)
        status, data = self.request("GET", "/api/hue/state")
        self.assertEqual((status, json.loads(data)["code"]), (502, "unreachable"))
        self.assertEqual(self.get("wemo")["error"], None)       # the other tab is unaffected
        self.app.sides["hue"] = (self.new_hue(user="secret-name"), server.HUE)
        status, data = self.request("GET", "/api/hue/state")
        self.assertEqual(json.loads(data)["code"], "unauthorized")
        self.assertNotIn(b"secret-name", data)


class WemoTest(Base):
    def upcoming(self, state=None):
        return [(u["kind"], u["on"]) for u in (state or self.get("wemo"))["upcoming"]]

    def test_power_and_state(self):
        self.assertTrue(self.post("wemo/power", on=True)["on"])
        self.assertTrue(self.plug.on)
        self.post("wemo/power", on=True)        # the plug says "Error", but it is on
        self.plug.on = False                    # someone pressed the button on it
        self.wemo.poll()
        state = self.get("wemo")
        self.assertEqual((state["on"], state["name"]), (False, "Test plug"))
        self.plug.stuck = True
        self.assertIn("didn't switch", self.post("wemo/power", 502, on=True)["error"])

    def test_port_change(self):
        self.wemo.poll()
        moved = self.started(FakePlug())
        self.wemo.plug.ports = (self.plug.server_port, moved.server_port)
        self.plug.shutdown()
        self.plug.server_close()
        self.assertTrue(self.post("wemo/power", on=True)["on"])
        self.assertTrue(moved.on)

    def scan(self, w, *plugs):
        w.plug.ports = [p.server_port for p in plugs]
        w.plug.hosts = lambda: ["127.0.0.1"]
        w.plug.scan()

    def test_new_address_is_found_by_scanning(self):
        w = self.new_wemo(ip="127.0.0.9")
        with mock.patch.object(w.plug, "_start_scan") as start:
            w.poll()
        start.assert_called_once()
        self.assertIn("Can't reach the Wemo", w.status()["error"])
        self.scan(w, self.plug)
        w.poll()
        self.assertEqual((w.on, w.error), (False, None))
        self.assertEqual(common.Store(self.path).data["wemo"]["location"]["ip"], "127.0.0.1")

    def test_scan_never_picks_another_plug(self):
        other = self.started(FakePlug(udn="uuid:Socket-1_0-OTHER"))
        w = self.new_wemo(ip="127.0.0.9")
        self.scan(w, self.plug, other)          # unknown which is ours
        self.assertIsNone(w.saved["location"])
        self.wemo.poll()                        # now ours is known
        self.scan(self.wemo, other)
        self.assertEqual(self.wemo.saved["location"]["udn"], self.plug.udn)

    def test_no_scan_away_from_home(self):
        plug = self.new_wemo(ip="127.0.0.9").plug
        plug.at_home = lambda: False
        with mock.patch.object(plug, "scan") as scan:
            plug._start_scan()
        scan.assert_not_called()

    def test_timer_runs_once(self):
        self.assertEqual(self.upcoming(self.post("wemo/timer", minutes=5, on=True)),
                         [("timer", True)])
        now = time.time()
        self.wemo.tick(now + 290)
        self.assertEqual(self.plug.sets, [])
        self.wemo.tick(now + 302)
        self.wemo.tick(now + 303)
        self.assertEqual(self.plug.sets, [True])
        self.assertEqual(self.get("wemo")["upcoming"], [])

    def test_late_timer_is_skipped_even_after_a_restart(self):
        self.post("wemo/timer", minutes=5, on=True)
        again = self.new_wemo(store=common.Store(self.path))
        again.tick(time.time() + 300 + wemo.GRACE + 5)
        self.assertEqual(self.plug.sets, [])
        state = again.status()
        self.assertEqual((state["upcoming"], state["skipped"][0]["reason"]),
                         ([], "the Mac was asleep"))
        self.post("wemo/skipped/clear")

    def test_unreachable_plug_is_retried_then_skipped(self):
        w = self.new_wemo(ip="127.0.0.1", ports=[1])
        w.plug.at_home = lambda: False
        now = time.time()
        w.saved["timers"].append({"id": 1, "at": now - 1, "on": True})
        w.tick(now)
        self.assertEqual((len(w.pending), w.saved["skipped"]), (1, []))
        w.plug.ports = (self.plug.server_port,)
        w.tick(now + 5)
        self.assertEqual((w.pending, self.plug.sets), ([], [True]))
        w.pending.append(("Timer", now - wemo.GRACE - 5, False))
        w.plug.ports, w.saved["location"] = (1,), None
        w.tick(now + 6)
        self.assertEqual((w.pending, w.saved["skipped"][0]["reason"]),
                         ([], "the plug didn't answer"))

    def test_tap_overrides_an_action_being_retried(self):
        self.wemo.pending.append(("Timer", time.time(), True))
        self.post("wemo/power", on=False)
        self.wemo.tick()
        self.assertNotIn(True, self.plug.sets)

    def test_cancel_timer(self):
        state = self.post("wemo/timer", minutes=5, on=False)
        state = self.post("wemo/cancel", kind="timer", id=state["upcoming"][0]["id"])
        self.assertEqual(state["upcoming"], [])

    def weekly_in(self, seconds):
        """A weekly schedule due this many seconds from now, to the minute."""
        when = datetime.datetime.fromtimestamp(time.time() + seconds)
        self.post("wemo/weekly", days=[when.weekday()], time=when.strftime("%H:%M"), on=True)
        return when.replace(second=0, microsecond=0).timestamp()

    def test_weekly_runs_and_comes_back_next_week(self):
        due = self.weekly_in(3600)
        self.wemo.tick(due - 1)
        self.assertEqual(self.plug.sets, [])
        self.wemo.tick(due + 1)
        self.wemo.tick(due + 2)
        self.assertEqual(self.plug.sets, [True])
        self.wemo.tick(due + 7 * 86400 + 3601)          # slept through the next one
        self.assertEqual(self.plug.sets, [True])
        self.assertEqual(len(self.wemo.saved["skipped"]), 1)

    def test_weekly_skip_once_pause_and_delete(self):
        due = self.weekly_in(3600)
        wid = self.get("wemo")["weekly"][0]["id"]
        state = self.post("wemo/cancel", kind="weekly", id=wid)
        self.assertAlmostEqual(state["upcoming"][0]["at"] - due, 7 * 86400, delta=3601)
        self.wemo.tick(due + 1)
        self.assertEqual(self.plug.sets, [])
        state = self.post("wemo/weekly/enable", id=wid, enabled=False)
        self.assertEqual((state["upcoming"], state["weekly"][0]["enabled"]), ([], False))
        self.assertEqual(self.post("wemo/weekly/delete", id=wid)["weekly"], [])
        self.post("wemo/weekly/delete", 404, id=wid)

    def test_next_time(self):
        monday = datetime.datetime(2026, 3, 2, 12, 0).timestamp()
        for days, at, expected in (([0], "12:30", (2, 12, 30)), ([0], "12:00", (9, 12, 0)),
                                   ([2, 6], "08:00", (4, 8, 0)), ([6], "23:59", (8, 23, 59))):
            when = datetime.datetime.fromtimestamp(wemo.next_time(days, at, monday))
            self.assertEqual((when.day, when.hour, when.minute), expected)

    def test_auto_off(self):
        self.post("wemo/auto-off", minutes=30)
        self.assertEqual(self.upcoming(), [])
        self.plug.on = True             # turned on at the plug itself
        self.wemo.poll()
        self.assertEqual(self.upcoming(), [("auto", False)])
        self.wemo.tick(time.time() + 1802)
        self.assertEqual(self.plug.sets, [False])
        self.post("wemo/power", on=True)
        self.assertEqual(self.upcoming(), [("auto", False)])
        self.assertEqual(self.upcoming(self.post("wemo/cancel", kind="auto", id=0)), [])
        self.assertEqual(self.get("wemo")["auto_off"], 30)      # only this once
        self.post("wemo/power", on=False)
        self.post("wemo/power", on=True)
        self.assertEqual(self.upcoming(), [("auto", False)])
        self.assertEqual(self.upcoming(self.post("wemo/auto-off", minutes=None)), [])

    def test_away_plan(self):
        for seed in range(300):
            rng = random.Random(seed)
            now = datetime.datetime(2026, 3, 2, rng.randrange(24), rng.randrange(60)).timestamp()
            start, end = rng.choice([("18:00", "23:00"), ("21:30", "01:15"), ("19:00", "20:00")])
            plan, until = wemo.plan_away(start, end, now, 0, rng)
            times = [t for t, _ in plan]
            self.assertTrue(plan and times == sorted(set(times)))
            self.assertEqual([on for _, on in plan], [True, False] * (len(plan) // 2))
            self.assertTrue(now < times[0] and times[-1] <= until)
            closes = datetime.datetime.fromtimestamp(until).strftime("%H:%M")
            self.assertEqual(closes, end)
            later, until2 = wemo.plan_away(start, end, times[-1] + 1, until, rng)
            self.assertGreater(later[0][0], until)
            self.assertLess(until2 - until, 90000)

    def test_away_runs_the_evening_then_plans_the_next(self):
        state = self.post("wemo/away", enabled=True, start="18:00", end="23:00")
        self.assertEqual(self.upcoming(state), [("away", True)])
        plan, until = list(self.wemo.saved["away"]["plan"]), self.wemo.saved["away"]["until"]
        for at, _ in plan:
            self.wemo.tick(at + 1)
        self.assertEqual(self.plug.sets, [on for _, on in plan])
        self.assertGreater(self.wemo.saved["away"]["until"], until)
        state = self.post("wemo/cancel", kind="away", id=0)
        self.assertEqual((state["away"], state["upcoming"]),
                         ({"enabled": False, "start": "18:00", "end": "23:00"}, []))


class WebTest(Base):
    def test_invalid_values(self):
        day = {"days": [0], "time": "10:00", "on": True}
        for path, body in (
                ("hue/brightness", {"target": "1", "bri": 0}), ("hue/power", {"target": "1", "on": 1}),
                ("hue/brightness", {"target": "1", "bri": 255}), ("hue/blink", {"target": "1/../2"}),
                ("hue/sleep", {"target": "1", "minutes": 15}), ("hue/search", {"serial": "xyz"}),
                ("hue/weekly", {**day, "target": "1", "bri": 0}), ("hue/weekly", {**day, "bri": 9}),
                ("wemo/power", {}), ("wemo/timer", {"minutes": 0, "on": True}),
                ("wemo/timer", {"minutes": 1441, "on": True}), ("wemo/timer", {"minutes": True, "on": True}),
                ("wemo/weekly", {**day, "days": []}), ("wemo/weekly", {**day, "days": [7]}),
                ("wemo/weekly", {**day, "days": [1, 1]}), ("wemo/weekly", {**day, "time": "24:00"}),
                ("wemo/cancel", {"kind": "x", "id": 1}), ("wemo/auto-off", {"minutes": 0}),
                ("wemo/away", {"enabled": True, "start": "18:00", "end": "18:30"})):
            self.post(path, 400, **body)
        self.assertEqual((self.bridge.writes, self.plug.sets), ([], []))

    def test_only_known_paths(self):
        for path in ("/config.json", "/state.json", "/../config.json", "/api/hue/power",
                     "/api/hue", "/static/app.js", "/server.py"):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        self.post("hue/lights", 404)

    def test_other_websites_are_refused(self):
        post = ("POST", "/api/wemo/power", {"on": True})
        self.assertEqual(self.request(*post, Host="evil.example")[0], 403)
        self.assertEqual(self.request(*post, Origin="http://evil.example")[0], 403)
        self.assertEqual(self.request(*post, Content_Type="text/plain")[0], 400)
        self.assertEqual(self.plug.sets, [])
        self.assertEqual(self.request(*post, Host="My-Mac.local:1", Origin="http://my-mac.local:1")[0], 200)

    def test_clients_outside_the_network_are_dropped(self):
        self.app.network = ipaddress.IPv4Network("192.168.0.0/24")
        with self.assertRaises((http.client.HTTPException, OSError)):
            self.request("GET", "/")

    def test_static_files(self):
        for path in server.STATIC:
            self.assertEqual(self.request("GET", path)[0], 200)

    def test_config(self):
        good = {"hue": {"bridge_ip": "10.0.0.2", "username": "abcdef"}, "wemo": {"ip": "10.0.0.3"}}
        path = self.path + ".config"

        def load(**changes):
            with open(path, "w") as f:
                json.dump({**good, **changes}, f)
            return server.load_config(path)
        self.assertEqual((load()["port"], load()["plug_ports"]), (8190, list(wemo.PORTS)))
        for bad in ({"wemo": {}}, {"wemo": {"ip": "10.0.9.3"}}, {"network": "0.0.0.0/0"},
                    {"port": 80}, {"hue": {"bridge_ip": "8.8.8.8", "username": "abcdef"}},
                    {"hue": {"bridge_ip": "10.0.0.2", "username": "a/b/c/d"}}, {"hue": 1}):
            with self.assertRaises(server.ConfigError):
                load(**bad)

    def test_damaged_saved_data_is_kept_aside(self):
        with open(self.path, "w") as f:
            f.write("{")
        self.assertEqual(common.Store(self.path).data, {})
        self.assertTrue(os.path.exists(self.path + ".unreadable"))


class RuleTest(unittest.TestCase):
    """The one-off test of schedules stored on the plug itself."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in (mock.patch.object(rule_test, "BACKUPS", os.path.join(folder.name, "b")),
                      mock.patch.object(rule_test.signal, "signal"),
                      mock.patch("builtins.print")):
            patch.start()
            self.addCleanup(patch.stop)
        self.fake = FakePlug().start()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        self.plug = rule_test.Plug("127.0.0.1", [self.fake.server_address[1]]).find()
        self.before = self.fake.query("SELECT * FROM RULES")

    def run_test(self, **options):
        return rule_test.test(self.plug, *rule_test.look(self.plug), **{
            "lead": 2, "gap": 2, "early": 1, "late": 1, "poll": .05, "whole_minute": False, **options})

    def assert_put_back(self):
        self.assertEqual(self.fake.query("SELECT * FROM RULES"), self.before)
        self.assertEqual(self.fake.query("SELECT count(*) FROM RULEDEVICES"), [(0,)])
        self.assertEqual(self.fake.query("SELECT cityName FROM LOCATIONINFO"), [("Testville",)])
        self.assertFalse(os.path.exists(rule_test.pending_path()))

    def test_works_and_puts_everything_back(self):
        for on in (False, True):
            self.fake.on = on
            self.fake.fired.clear()
            self.fake.sets.clear()
            self.assertEqual(self.run_test(), "Simple Switch")
            self.assertEqual((self.fake.on, self.fake.sets), (on, [on]))
            self.assert_put_back()
        self.assertEqual(self.fake.stores, [8, 9, 10, 11])

    def test_looking_changes_nothing(self):
        rule_test.look(self.plug)
        self.assertEqual((self.fake.stores, self.fake.sets), ([], []))

    def test_never_runs(self):
        self.fake.mode = "never runs"
        self.assertIsNone(self.run_test(lead=1, gap=0, late=.2))
        self.assert_put_back()

    def test_refused_or_forgotten(self):
        for mode in ("refuses", "forgets"):
            self.fake.mode = mode
            with self.assertRaises(rule_test.Stop):
                self.run_test(lead=1)
            self.assert_put_back()

    def test_interrupted(self):
        with mock.patch.object(rule_test, "watch", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_test()
        self.assert_put_back()

    def test_cut_off_then_run_again(self):
        with mock.patch.object(rule_test, "watch", side_effect=KeyboardInterrupt), \
                mock.patch.object(rule_test, "restore"):
            with self.assertRaises(KeyboardInterrupt):
                self.run_test()
        self.assertEqual(len(self.fake.query("SELECT * FROM RULES")), 3)
        rule_test.finish_earlier(self.plug)
        self.assert_put_back()

    def test_plug_lost_before_restore(self):
        with mock.patch.object(rule_test, "watch", side_effect=KeyboardInterrupt), \
                mock.patch.object(rule_test.Plug, "find", side_effect=[
                    self.plug] + [rule_test.Stop("gone")] * 4), \
                mock.patch.object(rule_test.time, "sleep"):
            with self.assertRaisesRegex(rule_test.Stop, "NOT back yet"):
                self.run_test()
        self.assertTrue(os.path.exists(rule_test.pending_path()))
        rule_test.finish_earlier(self.plug)
        self.assert_put_back()

    def test_switched_by_something_else(self):
        self.fake.mode = "never runs"
        self.assertRaisesRegex(rule_test.Stop, "too early", rule_test.watch, self.plug, True,
                               [time.time() + 60], 5, 1, .05)

    def test_unknown_files_are_left_alone(self):
        self.fake.rules = b"not a zip"
        self.assertRaises(rule_test.Stop, rule_test.look, self.plug)
        self.assertEqual(self.fake.stores, [])

    def test_second_layout(self):
        self.fake.runs = "Time Interval"
        self.assertEqual(self.run_test(), "Time Interval")
        self.assert_put_back()

    def test_clock(self):
        self.assertIn("501", self.plug.clock())
        with mock.patch.object(rule_test.time, "timezone", 25200):
            self.plug.set_clock()
        self.assertAlmostEqual(int(self.fake.clock[0]), time.time(), delta=5)
        self.assertEqual(self.fake.clock[1], "-07.00")
        self.assertEqual([rule_test.zone(z) for z in (0, -19800, 12600, -36000)],
                         ["00.00", "05.50", "-03.50", "10.00"])

    def test_unknown_clock_command_changes_nothing(self):
        self.fake.clock_values = ["UTC", "Other"]
        self.assertRaisesRegex(rule_test.Stop, "other values", self.run_test)
        self.assertEqual((self.fake.clock, self.fake.stores), (None, []))

    def test_plug_without_a_rules_file(self):
        self.fake.rules = None
        self.fake.version = 0
        self.assertTrue(self.run_test())
        self.assertEqual((self.fake.stores, self.fake.on), ([1, 2], False))
        self.assertEqual(self.fake.query("SELECT * FROM RULES"), [])
        self.assertEqual(self.fake.query(
            "SELECT count(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite%'"), [(9,)])
        self.assertFalse(os.path.exists(rule_test.pending_path()))

    def test_plug_without_a_rules_file_refuses(self):
        self.fake.rules, self.fake.mode = None, "refuses"
        with mock.patch.object(rule_test.time, "sleep"), self.assertRaises(rule_test.Stop):
            self.run_test()
        self.assertEqual(len(self.fake.stores), 1)      # nothing to undo, so no second write
        self.assertFalse(os.path.exists(rule_test.pending_path()))

    def test_days(self):
        data = rule_test.unpack(self.fake.rules)[1]
        for day, expected in ((27, 1), (28, 2)):        # a Sunday and a Monday
            when = datetime.datetime(2026, 12, day, 18, 5)
            row = rule_test.rows(rule_test.add_rule(data, "u", when, True))["RULEDEVICES"][0]
            self.assertEqual((row["DayID"], row["StartTime"]), (expected, 65100))


if __name__ == "__main__":
    unittest.main()
