import http.client
import ipaddress
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]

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
        self.lamp = self.new_lamp()
        self.app = server.Server(("127.0.0.1", 0), self.lamp, LOCAL)
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        threading.Thread(target=self.app.serve_forever, args=(0.01,), daemon=True).start()
        quiet = mock.patch.object(server, "log")
        self.log = quiet.start()
        self.addCleanup(quiet.stop)

    def new_lamp(self, user=USER, port=None):
        return server.Lamp(server.Bridge("127.0.0.1", user, port or self.bridge.server_port, 1),
                           1, self.state_path)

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

    def light_writes(self):
        return [b for m, p, b in self.bridge.writes if m == "PUT"]

    # -- lamp

    def test_state(self):
        self.assertEqual(self.state(), {"name": "Lux Lamp 1", "on": True, "bri": 200,
                                        "reachable": True, "fade": None, "sleep": None})

    def test_power_restores_remembered_level(self):
        self.state()
        self.assertFalse(self.post("/api/power", {"on": False})["on"])
        self.bridge.state["bri"] = 1        # what the real bridge does after a slow fade
        self.assertEqual(self.post("/api/power", {"on": True})["bri"], 200)
        self.assertEqual(self.light_writes(), [{"on": False}, {"on": True, "bri": 200}])

    def test_level_survives_restart(self):
        self.post("/api/brightness", {"bri": 77})
        self.assertEqual(self.new_lamp().level, 77)

    def test_brightness_works_while_off(self):
        self.bridge.state["on"] = False
        for bri in (1, 254):
            state = self.post("/api/brightness", {"bri": bri})
            self.assertEqual((state["on"], state["bri"]), (True, bri))

    def test_fade_out(self):
        state = self.post("/api/fade", {"direction": "out"})
        self.assertEqual(self.light_writes(), [{"on": False, "transitiontime": 300}])
        self.assertTrue(state["on"])        # still glowing
        self.assertEqual(state["fade"]["direction"], "out")
        self.lamp.fade = ("out", time.monotonic() - 1)
        state = self.state()
        self.assertEqual((state["on"], state["fade"]), (False, None))

    def test_fade_in_from_off(self):
        self.state()
        self.post("/api/power", {"on": False})
        self.bridge.writes.clear()
        state = self.post("/api/fade", {"direction": "in"})
        self.assertEqual(self.light_writes(), [
            {"on": True, "bri": 1, "transitiontime": 0},
            {"on": True, "bri": 200, "transitiontime": 300}])
        self.assertEqual((state["bri"], state["fade"]["direction"]), (200, "in"))

    def test_fade_in_reverses_fade_out_without_a_jump(self):
        self.state()
        self.post("/api/fade", {"direction": "out"})
        self.bridge.writes.clear()
        self.post("/api/fade", {"direction": "in"})
        self.assertEqual(self.light_writes(), [{"on": True, "bri": 200, "transitiontime": 300}])

    def test_blink(self):
        self.post("/api/blink")
        self.assertEqual(self.light_writes(), [{"alert": "select"}])

    # -- sleep timer

    def test_sleep_dims_and_stores_off_on_bridge(self):
        for minutes in (10, 20, 30):
            state = self.post("/api/sleep", {"minutes": minutes})
            self.assertEqual(state["sleep"]["minutes"], minutes)
            self.assertEqual(self.light_writes()[-1],
                             {"bri": 1, "transitiontime": minutes * 600})
            (item,) = self.bridge.schedules.values()
            self.assertEqual(item["localtime"], "PT00:%d:00" % minutes)
            self.assertEqual(item["command"], {
                "address": "/api/%s/lights/1/state" % USER, "method": "PUT",
                "body": {"on": False}})

    def test_sleep_progress_survives_restart_and_keeps_level(self):
        self.state()
        self.post("/api/sleep", {"minutes": 10})
        lamp = self.new_lamp()
        now = time.time()
        with mock.patch.object(server.time, "time", lambda: now + 300):
            state = lamp.status()
            self.assertAlmostEqual(state["bri"], 100, delta=2)
            self.assertAlmostEqual(state["sleep"]["seconds_left"], 300, delta=2)
            lamp.cancel_sleep()
        self.assertAlmostEqual(self.light_writes()[-1]["bri"], 100, delta=2)
        self.assertEqual(self.bridge.schedules, {})
        self.assertEqual(self.new_lamp().level, 200)

    def test_manual_control_cancels_sleep(self):
        for path, body in (("/api/power", {"on": True}), ("/api/brightness", {"bri": 9}),
                           ("/api/fade", {"direction": "out"})):
            self.bridge.state["on"] = True
            self.post("/api/sleep", {"minutes": 10})
            self.assertIsNone(self.post(path, body)["sleep"])
            self.assertEqual(self.bridge.schedules, {})
            self.lamp.fade = None

    def test_other_schedules_are_left_alone(self):
        self.bridge.schedules["99"] = {"name": "Wake up", "description": ""}
        self.post("/api/sleep", {"minutes": 10})
        self.post("/api/sleep/cancel")
        self.assertEqual(list(self.bridge.schedules), ["99"])

    def test_sleep_refused_when_off(self):
        self.bridge.state["on"] = False
        self.assertEqual(self.post("/api/sleep", {"minutes": 10}, 409)["code"], "lamp_off")
        self.assertEqual(self.bridge.writes, [])

    def test_failed_sleep_leaves_no_timer(self):
        self.bridge.fail = ("PUT", "lights")
        self.post("/api/sleep", {"minutes": 10}, 502)
        self.assertEqual(self.bridge.schedules, {})

    def test_failed_schedule_does_not_dim(self):
        self.bridge.fail = ("POST", "schedules")
        self.post("/api/sleep", {"minutes": 10}, 502)
        self.assertEqual(self.light_writes(), [])

    # -- errors

    def test_bridge_unreachable(self):
        self.app.lamp = self.new_lamp(port=1)
        status, data, _ = self.request("GET", "/api/state")
        self.assertEqual((status, json.loads(data)["code"]), (502, "bridge_unreachable"))

    def test_wrong_username_is_reported_but_not_leaked(self):
        self.app.lamp = self.new_lamp(user="secret-name")
        status, data, _ = self.request("GET", "/api/state")
        self.assertEqual((status, json.loads(data)["code"]), (502, "unauthorized"))
        self.assertNotIn(b"secret-name", data)
        self.assertNotIn("secret-name", str(self.log.mock_calls))

    # -- web

    def test_invalid_values(self):
        for path, body in (
                ("/api/brightness", {"bri": 0}), ("/api/brightness", {"bri": 255}),
                ("/api/brightness", {"bri": True}), ("/api/brightness", {"bri": "9"}),
                ("/api/power", {"on": 1}), ("/api/power", {}),
                ("/api/fade", {"direction": ["in"]}), ("/api/sleep", {"minutes": 15}),
                ("/api/blink", "[]"), ("/api/blink", "{")):
            self.post(path, body, 400)
        self.assertEqual(self.bridge.writes, [])

    def test_only_known_paths(self):
        for path in ("/config.json", "/../config.json", "/state.json", "/api/config",
                     "/lights/1", "/static/app.js"):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        self.post("/api/lights", {}, 404)

    def test_cross_site_requests_refused(self):
        post = ("POST", "/api/blink", {})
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


class ConfigTest(unittest.TestCase):
    def load(self, **values):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.json")
            with open(path, "w") as f:
                json.dump(values, f)
            return server.load_config(path)

    def test_defaults(self):
        config = self.load(bridge_ip="10.1.2.3", username="abcdef")
        self.assertEqual((config["light_id"], config["port"]), (1, 8180))
        self.assertEqual(str(config["network"]), "10.1.2.0/24")

    def test_rejected(self):
        for values in ({}, {"bridge_ip": "8.8.8.8", "username": "abcdef"},
                       {"bridge_ip": "10.1.2.3", "username": "a/b/c/d"},
                       {"bridge_ip": "10.1.2.3", "username": "abcdef", "network": "0.0.0.0/0"}):
            with self.assertRaises(server.ConfigError):
                self.load(**values)


if __name__ == "__main__":
    unittest.main()
