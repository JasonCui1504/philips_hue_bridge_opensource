import http.client
import ipaddress
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]

import configure  # noqa: E402
import server  # noqa: E402
from fake_bridge import USER, FakeBridge  # noqa: E402

LOCAL = ipaddress.IPv4Network("127.0.0.0/8")


class AppTest(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.addCleanup(self.bridge.server_close)
        self.addCleanup(self.bridge.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state_path = os.path.join(folder.name, "state.json")
        self.lamps = self.new_lamps()
        self.app = server.Server(("127.0.0.1", 0), self.lamps, LOCAL)
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        threading.Thread(target=self.app.serve_forever, args=(0.01,), daemon=True).start()
        quiet = mock.patch.object(server, "log")
        self.log = quiet.start()
        self.addCleanup(quiet.stop)

    def new_lamps(self, user=USER, port=None):
        return server.Lamps(server.Bridge("127.0.0.1", user, port or self.bridge.server_port, 1),
                            self.state_path)

    def request(self, method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.server_port, timeout=10)
        self.addCleanup(conn.close)
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
            body = body if isinstance(body, str) else json.dumps(body)
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        return response.status, response.read(), response

    def post(self, path, body=None, expect=200):
        status, data, _ = self.request("POST", path, {} if body is None else body)
        self.assertEqual(status, expect, data)
        return json.loads(data)

    def state(self):
        status, data, _ = self.request("GET", "/api/state")
        self.assertEqual(status, 200, data)
        return json.loads(data)

    def light(self, lid):
        return self.bridge.lights[lid]["state"]

    def puts(self):
        """Light commands sent since the last call, as (path, body)."""
        found = [(p, b) for m, p, b in self.bridge.writes if m == "PUT"]
        self.bridge.writes.clear()
        return found

    def lamp(self, state, lid):
        return next(lamp for lamp in state["lamps"] if lamp["id"] == lid)

    # -- one bulb

    def test_state(self):
        self.light("2")["reachable"] = False
        same = {"on": True, "bri": 200, "fade": None, "sleep": None}
        self.assertEqual(self.state(), {"search": None, "daily": None, "lamps": [
            {"id": "1", "name": "Lux Lamp 1", "reachable": True, **same},
            {"id": "2", "name": "Lux Lamp 2", "reachable": False, **same}]})

    def test_old_firmware_that_lists_only_names(self):
        full = self.bridge.lights
        real = self.lamps.bridge.call

        def call(method, path, body=None):
            if path == "/lights":
                return {k: {"name": v["name"]} for k, v in full.items()}
            if path.startswith("/lights/") and method == "GET":
                return full[path.split("/")[2]]
            return real(method, path, body)
        self.lamps.bridge.call = call
        self.assertEqual([lamp["bri"] for lamp in self.state()["lamps"]], [200, 200])

    def test_power_restores_remembered_level(self):
        self.state()
        state = self.post("/api/power", {"target": "2", "on": False})
        self.assertEqual([lamp["on"] for lamp in state["lamps"]], [True, False])
        self.light("2")["bri"] = 1      # what the real bridge does after a slow fade
        self.post("/api/power", {"target": "2", "on": True})
        self.assertEqual(self.puts(), [("lights/2/state", {"on": False}),
                                       ("lights/2/state", {"on": True, "bri": 200})])

    def test_brightness_works_while_off_and_survives_restart(self):
        self.light("2")["on"] = False
        for bri in (1, 254, 77):
            lamp = self.lamp(self.post("/api/brightness", {"target": "2", "bri": bri}), "2")
            self.assertEqual((lamp["on"], lamp["bri"]), (True, bri))
        self.assertEqual(self.light("1")["bri"], 200)
        self.assertEqual(self.new_lamps().levels["2"], 77)

    def test_fade_out(self):
        state = self.post("/api/fade", {"target": "1", "direction": "out"})
        self.assertEqual(self.puts(), [("lights/1/state", {"on": False, "transitiontime": 300})])
        self.assertTrue(self.lamp(state, "1")["on"])        # still glowing
        self.assertEqual(self.lamp(state, "1")["fade"]["direction"], "out")
        self.assertIsNone(self.lamp(state, "2")["fade"])
        self.lamps.fades["1"] = ("out", time.monotonic() - 1)
        lamp = self.lamp(self.state(), "1")
        self.assertEqual((lamp["on"], lamp["fade"]), (False, None))

    def test_fade_in_from_off_then_reversed_without_a_jump(self):
        self.state()
        self.post("/api/power", {"target": "1", "on": False})
        self.puts()
        ramp = ("lights/1/state", {"on": True, "bri": 200, "transitiontime": 300})
        self.post("/api/fade", {"target": "1", "direction": "in"})
        self.assertEqual(self.puts(), [
            ("lights/1/state", {"on": True, "bri": 1, "transitiontime": 0}), ramp])
        self.post("/api/fade", {"target": "1", "direction": "out"})
        self.puts()
        self.post("/api/fade", {"target": "1", "direction": "in"})
        self.assertEqual(self.puts(), [ramp])

    def test_blink(self):
        self.post("/api/blink", {"target": "2"})
        self.assertEqual(self.puts(), [("lights/2/state", {"alert": "select"})])

    def test_rename(self):
        state = self.post("/api/rename", {"target": "2", "name": "Café lamp"})
        self.assertEqual([lamp["name"] for lamp in state["lamps"]], ["Lux Lamp 1", "Café lamp"])
        self.assertEqual(self.puts(), [("lights/2", {"name": "Café lamp"})])

    # -- both bulbs

    def test_both_use_the_group(self):
        self.state()
        group = "groups/0/action"
        for path, body, sent in (
                ("/api/power", {"on": False}, [{"on": False}]),
                ("/api/power", {"on": True}, [{"on": True, "bri": 200}]),
                ("/api/brightness", {"bri": 50}, [{"on": True, "bri": 50}]),
                ("/api/fade", {"direction": "out"}, [{"on": False, "transitiontime": 300}]),
                ("/api/fade", {"direction": "in"},
                 [{"on": True, "bri": 50, "transitiontime": 300}])):
            self.post(path, {"target": "all", **body})
            self.assertEqual(self.puts(), [(group, b) for b in sent], path)
        self.lamps.fades.clear()
        self.post("/api/power", {"target": "all", "on": False})
        self.puts()
        self.post("/api/fade", {"target": "all", "direction": "in"})
        self.assertEqual(self.puts(), [
            (group, {"on": True, "bri": 1, "transitiontime": 0}),
            (group, {"on": True, "bri": 50, "transitiontime": 300})])

    def test_both_keep_their_own_levels(self):
        self.light("2")["bri"] = 90
        self.state()
        self.post("/api/fade", {"target": "all", "direction": "out"})
        state = self.post("/api/power", {"target": "all", "on": True})
        self.assertEqual([lamp["bri"] for lamp in state["lamps"]], [200, 90])

    def test_fade_in_both_when_one_is_part_way(self):
        self.state()
        self.post("/api/fade", {"target": "1", "direction": "out"})
        self.puts()
        self.post("/api/fade", {"target": "all", "direction": "in"})
        self.assertEqual(self.puts(), [
            ("lights/2/state", {"on": True, "bri": 1, "transitiontime": 0}),
            ("groups/0/action", {"on": True, "bri": 200, "transitiontime": 300})])

    # -- sleep timer

    def test_sleep_dims_and_stores_off_on_bridge(self):
        for minutes in (10, 20, 30):
            state = self.post("/api/sleep", {"target": "2", "minutes": minutes})
            self.assertEqual(self.lamp(state, "2")["sleep"]["minutes"], minutes)
            self.assertIsNone(self.lamp(state, "1")["sleep"])
            self.assertEqual(self.puts(), [
                ("lights/2/state", {"bri": 1, "transitiontime": minutes * 600})])
            (item,) = self.bridge.schedules.values()
            self.assertEqual(item["localtime"], "PT00:%d:00" % minutes)
            self.assertEqual(item["command"], {
                "address": "/api/%s/lights/2/state" % USER, "method": "PUT",
                "body": {"on": False}})

    def test_sleep_both_then_take_over_one(self):
        state = self.post("/api/sleep", {"target": "all", "minutes": 10})
        self.assertTrue(all(lamp["sleep"] for lamp in state["lamps"]))
        self.assertEqual(len(self.bridge.schedules), 2)
        state = self.post("/api/brightness", {"target": "1", "bri": 9})
        self.assertEqual([bool(lamp["sleep"]) for lamp in state["lamps"]], [False, True])
        (item,) = self.bridge.schedules.values()
        self.assertIn("/lights/2/", item["command"]["address"])
        self.post("/api/sleep/cancel", {"target": "all"})
        self.assertEqual(self.bridge.schedules, {})

    def test_sleep_both_skips_lamps_that_are_off_or_unreachable(self):
        for change in ({"on": False}, {"on": True, "reachable": False}):
            self.light("1").update(change)
            state = self.post("/api/sleep", {"target": "all", "minutes": 10})
            self.assertEqual([bool(lamp["sleep"]) for lamp in state["lamps"]], [False, True])

    def test_sleep_progress_survives_restart_and_keeps_level(self):
        self.state()
        self.post("/api/sleep", {"target": "1", "minutes": 10})
        lamps = self.new_lamps()
        now = time.time()
        with mock.patch.object(server.time, "time", lambda: now + 300):
            lamp = self.lamp(lamps.status(), "1")
            self.assertAlmostEqual(lamp["bri"], 100, delta=2)
            self.assertAlmostEqual(lamp["sleep"]["seconds_left"], 300, delta=2)
            lamps.cancel_sleep("1")
        self.assertAlmostEqual(self.puts()[-1][1]["bri"], 100, delta=2)
        self.assertEqual(self.bridge.schedules, {})
        self.assertEqual(self.new_lamps().levels["1"], 200)

    def test_manual_control_cancels_sleep(self):
        for path, body in (("/api/power", {"on": True}), ("/api/brightness", {"bri": 9}),
                           ("/api/fade", {"direction": "out"})):
            for target in ("1", "all"):
                self.light("1")["on"] = True
                self.lamps.fades.clear()
                self.post("/api/sleep", {"target": "1", "minutes": 10})
                state = self.post(path, {"target": target, **body})
                self.assertIsNone(self.lamp(state, "1")["sleep"])
                self.assertEqual(self.bridge.schedules, {})

    def test_other_schedules_are_left_alone(self):
        self.bridge.schedules["99"] = {"name": "Wake up", "description": ""}
        self.post("/api/sleep", {"target": "all", "minutes": 10})
        self.post("/api/sleep/cancel", {"target": "all"})
        self.assertEqual(list(self.bridge.schedules), ["99"])

    def test_sleep_refused_when_off(self):
        self.light("1")["on"] = False
        reply = self.post("/api/sleep", {"target": "1", "minutes": 10}, 409)
        self.assertEqual(reply["code"], "lamp_off")
        self.assertEqual(self.bridge.writes, [])

    def test_failed_sleep_leaves_no_timer_without_a_fade(self):
        for refused, left in (("lights/1", 0), ("lights/2", 1)):
            self.bridge.fail = ("PUT", refused)
            self.post("/api/sleep", {"target": "all", "minutes": 10}, 502)
            self.assertEqual(len(self.bridge.schedules), left)

    def test_bridge_whose_schedule_list_lags(self):
        self.bridge.lag = 3
        with mock.patch.object(server.Bridge, "pause", .01):
            for minutes in (10, 20, 30, 10):
                state = self.post("/api/sleep", {"target": "all", "minutes": minutes})
                self.assertEqual([b["sleep"]["minutes"] for b in state["lamps"]], [minutes] * 2)
            state = self.post("/api/sleep/cancel", {"target": "all"})
            self.assertEqual([b["sleep"] for b in state["lamps"]], [None, None])
            for on in ("18:00", "19:00"):
                state = self.post("/api/daily", {"target": "all", "on": on, "off": "21:00", "bri": 9})
                self.assertEqual(state["daily"]["on"], on)

    def test_early_firmware_lists_schedule_names_only(self):
        self.bridge.names_only = True
        self.post("/api/daily", {"target": "all", "on": "18:00", "off": "21:00", "bri": 100})
        self.post("/api/daily/stop", {})
        self.assertEqual(self.bridge.schedules, {})

    def test_missing_time_zone_is_set(self):
        with mock.patch.object(server, "mac_timezone", return_value="America/New_York"):
            for path, body in (("/api/sleep", {"target": "all", "minutes": 10}),
                               ("/api/daily", {"target": "all", "on": "18:00", "off": "21:00",
                                               "bri": 100})):
                self.bridge.timezone = "none"
                self.post(path, body)
                self.assertEqual(self.bridge.timezone, "America/New_York")

    def test_failed_schedule_does_not_dim(self):
        self.bridge.fail = ("POST", "schedules")
        self.post("/api/sleep", {"target": "all", "minutes": 10}, 502)
        self.assertEqual(self.puts(), [])

    # -- daily schedule

    DAILY = {"target": "all", "on": "18:05", "off": "21:30", "bri": 120}

    def test_daily_is_stored_on_the_bridge(self):
        state = self.post("/api/daily", self.DAILY)
        self.assertEqual(state["daily"], {**self.DAILY, "enabled": True, "adjusted": False})
        on, off = self.bridge.schedules.values()
        self.assertEqual((on["localtime"], off["localtime"]), ("W127/T18:05:00", "W127/T21:30:00"))
        address = "/api/%s/groups/0/action" % USER
        self.assertEqual(on["command"], {"address": address, "method": "PUT",
                                         "body": {"on": True, "bri": 120}})
        self.assertEqual(off["command"], {"address": address, "method": "PUT",
                                          "body": {"on": False}})
        self.assertEqual(self.new_lamps().status()["daily"], state["daily"])

    def test_daily_change_replaces_the_old_pair(self):
        self.post("/api/daily", self.DAILY)
        changed = {"target": "2", "on": "07:00", "off": "06:00", "bri": 1}
        self.assertEqual(self.post("/api/daily", changed)["daily"],
                         {**changed, "enabled": True, "adjusted": False})
        self.assertEqual(len(self.bridge.schedules), 2)

    def test_daily_stop_remembers_the_times(self):
        self.post("/api/daily", self.DAILY)
        off = {**self.DAILY, "enabled": False, "adjusted": False}
        self.assertEqual(self.post("/api/daily/stop")["daily"], off)
        self.assertEqual(self.bridge.schedules, {})
        self.assertEqual(self.new_lamps().status()["daily"], off)

    def test_daily_and_sleep_do_not_disturb_each_other(self):
        self.post("/api/daily", self.DAILY)
        self.post("/api/sleep", {"target": "all", "minutes": 10})
        self.assertTrue(self.post("/api/power", {"target": "all", "on": False})["daily"]["enabled"])
        self.assertEqual(len(self.bridge.schedules), 2)
        self.post("/api/power", {"target": "all", "on": True})
        self.post("/api/sleep", {"target": "1", "minutes": 10})
        self.assertTrue(self.lamp(self.post("/api/daily/stop"), "1")["sleep"])

    def test_failed_daily_change_keeps_the_old_pair(self):
        self.post("/api/daily", self.DAILY)
        real, posts = self.lamps.bridge.call, []

        def call(method, path, body=None):
            if method == "POST":
                posts.append(path)
                if len(posts) == 2:
                    raise server.AppError("refused")
            return real(method, path, body)
        with mock.patch.object(self.lamps.bridge, "call", call):
            self.post("/api/daily", {**self.DAILY, "on": "10:00"}, 502)
        self.assertEqual(self.state()["daily"], {**self.DAILY, "enabled": True, "adjusted": False})
        self.assertEqual(len(self.bridge.schedules), 2)

    def stored_times(self):
        return [item["localtime"] for item in self.bridge.schedules.values()]

    def test_daily_is_corrected_for_a_wrong_bridge_clock(self):
        self.bridge.clock_error = -(6 * 60 + 10) * 60 - 86400 * 400
        with mock.patch.object(server.time, "localtime", time.gmtime):
            daily = self.post("/api/daily", self.DAILY)["daily"]
        self.assertEqual(daily, {**self.DAILY, "enabled": True, "adjusted": True})
        self.assertEqual(self.stored_times(), ["W127/T11:55:00", "W127/T15:20:00"])
        self.assertEqual(self.new_lamps().status()["daily"], daily)

    def test_daily_follows_changes_to_the_bridge_clock(self):
        self.post("/api/daily", self.DAILY)
        self.bridge.writes.clear()
        self.lamps.sync_daily()
        self.assertEqual(self.bridge.writes, [])
        self.bridge.zone_offset = 8 * 3600
        self.lamps.sync_daily()
        self.assertEqual(self.stored_times(), ["W127/T02:05:00", "W127/T05:30:00"])
        self.assertTrue(self.state()["daily"]["adjusted"])
        self.bridge.zone_offset = 0
        self.lamps.sync_daily()
        self.assertEqual(self.stored_times(), ["W127/T18:05:00", "W127/T21:30:00"])

    def test_sync_leaves_a_stopped_schedule_off(self):
        self.post("/api/daily", self.DAILY)
        self.post("/api/daily/stop")
        self.lamps.sync_daily()
        self.assertEqual(self.bridge.schedules, {})

    # -- pairing

    def test_search_finds_the_second_bulb(self):
        del self.bridge.lights["2"]
        self.assertEqual(len(self.state()["lamps"]), 1)
        self.bridge.unpaired = 1
        state = self.post("/api/search", {"serial": "ab12cd"})
        self.assertGreater(state["search"]["seconds_left"], 0)
        self.assertEqual([lamp["id"] for lamp in state["lamps"]], ["1", "2"])
        self.post("/api/search", {"serial": None})
        self.assertEqual(self.bridge.writes, [("POST", "lights", {"deviceid": ["AB12CD"]}),
                                              ("POST", "lights", None)])

    def test_no_bulbs(self):
        self.bridge.lights.clear()
        self.assertEqual(self.state()["lamps"], [])
        self.post("/api/power", {"target": "all", "on": True}, 404)

    def test_unknown_bulb(self):
        self.post("/api/blink", {"target": "7"}, 404)
        self.assertEqual(self.bridge.writes, [])

    # -- errors

    def test_bridge_unreachable(self):
        self.app.lamps = self.new_lamps(port=1)
        status, data, _ = self.request("GET", "/api/state")
        self.assertEqual((status, json.loads(data)["code"]), (502, "bridge_unreachable"))

    def test_wrong_username_is_reported_but_not_leaked(self):
        self.app.lamps = self.new_lamps(user="secret-name")
        status, data, _ = self.request("GET", "/api/state")
        self.assertEqual((status, json.loads(data)["code"]), (502, "unauthorized"))
        self.assertNotIn(b"secret-name", data)
        self.assertNotIn("secret-name", str(self.log.mock_calls))

    # -- web

    def test_invalid_values(self):
        one = {"target": "1"}
        for path, body in (
                ("/api/brightness", {**one, "bri": 0}), ("/api/brightness", {**one, "bri": 255}),
                ("/api/brightness", {**one, "bri": True}), ("/api/brightness", {**one, "bri": "9"}),
                ("/api/power", {**one, "on": 1}), ("/api/power", one), ("/api/power", {"on": True}),
                ("/api/blink", {"target": 1}), ("/api/blink", {"target": "1/../2"}),
                ("/api/fade", {**one, "direction": ["in"]}), ("/api/sleep", {**one, "minutes": 15}),
                ("/api/daily", {**self.DAILY, "on": "24:00"}),
                ("/api/daily", {**self.DAILY, "off": ""}),
                ("/api/daily", {**self.DAILY, "off": self.DAILY["on"]}),
                ("/api/rename", {"target": "all", "name": "A"}), ("/api/rename", {**one, "name": " "}),
                ("/api/rename", {**one, "name": "é" * 17}), ("/api/rename", {**one, "name": "a\nb"}),
                ("/api/search", {"serial": "xyz"}), ("/api/blink", "[]"), ("/api/blink", "{")):
            self.post(path, body, 400)
        self.assertEqual(self.bridge.writes, [])

    def test_only_known_paths(self):
        for path in ("/config.json", "/../config.json", "/state.json", "/api/config",
                     "/lights/1", "/static/app.js"):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        self.post("/api/lights", {}, 404)

    def test_cross_site_requests_refused(self):
        post = ("POST", "/api/blink", {"target": "1"})
        self.assertEqual(self.request(*post, Host="evil.example")[0], 403)
        self.assertEqual(self.request(*post, Origin="http://evil.example")[0], 403)
        self.assertEqual(self.request(*post, Content_Type="text/plain")[0], 415)
        self.assertEqual(self.bridge.writes, [])
        ok = self.request(*post, Host="My-Mac.local:8180", Origin="http://my-mac.local:8180")
        self.assertEqual(ok[0], 200)

    def test_clients_outside_network_dropped(self):
        self.app.network = ipaddress.IPv4Network("192.168.0.0/24")
        with self.assertRaises((http.client.HTTPException, OSError)):
            self.request("GET", "/")

    def test_static_files(self):
        for path, (_, content_type) in server.STATIC.items():
            status, data, response = self.request("GET", path)
            self.assertEqual((status, response.headers["Content-Type"]), (200, content_type))
            self.assertTrue(data)


class ConfigureTest(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.addCleanup(self.bridge.server_close)
        self.addCleanup(self.bridge.shutdown)

    def test_username_check_and_creation(self):
        port = self.bridge.server_port
        self.assertTrue(configure.accepts("127.0.0.1", USER, port))
        self.assertFalse(configure.accepts("127.0.0.1", "wrong", port))
        self.assertEqual(configure.create_username("127.0.0.1", port), USER)
        self.bridge.button_polls = -99
        self.assertIsNone(configure.create_username("127.0.0.1", port, seconds=0.1))

    def test_bridge_search(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as device:
            device.bind(("127.0.0.1", 0))

            def answer():
                for reply in (b"HTTP/1.1 200 OK\r\nSERVER: a TV\r\n",
                              b"HTTP/1.1 200 OK\r\nSERVER: UPnP/1.0 IpBridge/1.16.0\r\n"):
                    device.sendto(reply, device.recvfrom(2048)[1])
            threading.Thread(target=answer, daemon=True).start()
            self.assertEqual(configure.find_bridges(0.5, device.getsockname()), ["127.0.0.1"])


class ConfigTest(unittest.TestCase):
    def load(self, **values):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.json")
            with open(path, "w") as f:
                json.dump(values, f)
            return server.load_config(path)

    def test_defaults(self):
        config = self.load(bridge_ip="10.1.2.3", username="abcdef")
        self.assertEqual(config["port"], 8180)
        self.assertEqual(str(config["network"]), "10.1.2.0/24")

    def test_rejected(self):
        for values in ({}, {"bridge_ip": "8.8.8.8", "username": "abcdef"},
                       {"bridge_ip": "10.1.2.3", "username": "a/b/c/d"},
                       {"bridge_ip": "10.1.2.3", "username": "abcdef", "network": "0.0.0.0/0"}):
            with self.assertRaises(server.ConfigError):
                self.load(**values)


if __name__ == "__main__":
    unittest.main()
