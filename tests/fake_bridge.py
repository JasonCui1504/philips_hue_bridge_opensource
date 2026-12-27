"""A small stand-in for a v1 Hue Bridge with white lamps."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER = "test-user"


class FakeBridge(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port=0, lamps=2):
        super().__init__(("127.0.0.1", port), FakeHandler)
        self.lights = {}
        for i in range(lamps):
            self.add_light()
        self.zone_offset = 0        # seconds from the real local time
        self.clock_error = 0
        self.ghosts = {}            # deleted schedules, still listed this many more times
        self.lag = 0
        self.names_only = False     # very early firmware lists schedules like that
        self.timezone = "Europe/Paris"      # "none" is a bridge that was never told
        self.button_polls = 0
        self.unpaired = 0       # bulbs that the next search will find
        self.schedules = {}
        self.next_id = 1
        self.writes = []        # (method, path, body)
        self.fail = None        # (method, path prefix) to refuse
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def add_light(self):
        lid = str(max(map(int, self.lights), default=0) + 1)
        self.lights[lid] = {"name": "Lux Lamp " + lid, "state": {
            "on": True, "bri": 200, "alert": "none", "reachable": True}}


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def error(self, kind, text):
        self.reply([{"error": {"type": kind, "address": "/", "description": text}}])

    def handle_any(self):
        b = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        if (self.command, self.path) == ("POST", "/api"):
            b.button_polls += 1
            if b.button_polls < 2:
                return self.error(101, "link button not pressed")
            return self.reply([{"success": {"username": USER}}])
        _, _, user, path = self.path.split("/", 3)
        if user != USER:
            return self.error(1, "unauthorized user")
        if self.command != "GET":
            b.writes.append((self.command, path, body))
        if b.fail and self.command == b.fail[0] and path.startswith(b.fail[1]):
            return self.error(901, "Internal error, 503")
        parts = path.split("/")
        if (self.command, path) == ("GET", "lights"):
            return self.reply(b.lights)
        if (self.command, path) == ("POST", "lights"):
            for _ in range(b.unpaired):
                b.add_light()
            b.unpaired = 0
            return self.reply([{"success": {"/lights": "Searching for new devices"}}])
        if self.command == "PUT" and path == "groups/0/action":
            for light in b.lights.values():
                if body.get("on", light["state"]["on"]):
                    light["state"].update(
                        {k: v for k, v in body.items() if k != "transitiontime"})
                elif "on" in body:
                    light["state"]["on"] = False
            return self.reply([{"success": {k: v}} for k, v in body.items()])
        if self.command == "PUT" and parts[0] == "lights" and parts[1] in b.lights:
            if len(parts) == 2:
                b.lights[parts[1]]["name"] = body["name"]
                return self.reply([{"success": {"/lights/%s/name" % parts[1]: body["name"]}}])
            state = b.lights[parts[1]]["state"]
            if not body.get("on", state["on"]) and "bri" in body:
                return self.error(201, "parameter, bri, is not modifiable. Device is set to off.")
            state.update({k: v for k, v in body.items() if k != "transitiontime"})
            return self.reply([{"success": {k: v}} for k, v in body.items()])
        if (self.command, path) == ("GET", "config"):
            now, form = time.time() + b.clock_error, "%Y-%m-%dT%H:%M:%S"
            return self.reply({
                "UTC": time.strftime(form, time.gmtime(now)),
                "timezone": b.timezone, "localtime": "none" if b.timezone == "none" else
                time.strftime(form, time.localtime(now + b.zone_offset))})
        if (self.command, path) == ("PUT", "config"):
            b.timezone = body["timezone"]
            return self.reply([{"success": {"/config/timezone": b.timezone}}])
        if (self.command, path) == ("GET", "schedules"):
            listed = dict(b.schedules)
            for sid, ghost in b.ghosts.items():
                if ghost[1] > 0:
                    ghost[1] -= 1
                    listed[sid] = ghost[0]
            if any(g[1] >= 0 and k in listed for k, g in b.ghosts.items()) and not b.names_only:
                return self.reply(dict(sorted(listed.items())))
        if self.command == "GET" and b.names_only and parts[0] == "schedules":
            return self.reply(b.schedules[parts[1]] if parts[1:] else {
                k: {"name": v["name"]} for k, v in b.schedules.items()})
        if (self.command, path) == ("GET", "schedules"):
            return self.reply(b.schedules)
        if (self.command, path) == ("POST", "schedules"):
            if b.timezone == "none":
                return self.error(7, "Cannot set parameter localtime because timezone has not "
                                     "been configured")
            if "autodelete" in body:        # as a real first-generation bridge answers
                return self.error(6, "parameter, autodelete, not available")
            if len(body["name"]) > 32 or len(body["description"]) > 64:
                return self.error(7, "invalid value")
            sid = str(b.next_id)
            b.next_id += 1
            b.schedules[sid] = dict(body, status="enabled")
            return self.reply([{"success": {"id": sid}}])
        if self.command == "DELETE" and path.startswith("schedules/"):
            sid = path.split("/")[1]
            if sid not in b.schedules:
                return self.error(3, "resource not available")
            b.ghosts[sid] = [b.schedules.pop(sid), b.lag]
            return self.reply([{"success": "deleted"}])
        self.error(3, "resource not available")

    do_GET = do_PUT = do_POST = do_DELETE = handle_any
