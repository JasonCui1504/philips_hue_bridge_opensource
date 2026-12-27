"""Stand-ins for the Hue Bridge and the Wemo plug."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER = "test-user"


class Fake(ThreadingHTTPServer):
    daemon_threads = True

    def start(self):
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def handle_error(self, request, client_address):
        pass


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def answer(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class FakeBridge(Fake):
    def __init__(self, port=0, bulbs=2):
        super().__init__(("127.0.0.1", port), BridgeHandler)
        self.lights, self.schedules, self.writes = {}, {}, []
        self.next_id, self.unpaired, self.fail, self.clock_error = 1, 0, None, 0
        for _ in range(bulbs):
            self.add()

    def add(self):
        n = str(len(self.lights) + 1)
        self.lights[n] = {"name": "Lux Lamp " + n, "state": {
            "on": True, "bri": 200, "reachable": True}}


class BridgeHandler(Quiet):
    def error(self, kind, text):
        self.answer(json.dumps([{"error": {"type": kind, "description": text}}]).encode())

    def ok(self, value="done"):
        self.answer(json.dumps([{"success": value}]).encode())

    def handle_any(self):
        b, raw = self.server, self.body()
        body = json.loads(raw) if raw else None
        _, _, user, path = self.path.split("/", 3)
        if user != USER:
            return self.error(1, "unauthorized user")
        if self.command != "GET":
            b.writes.append((self.command, path, body))
        if b.fail and b.fail == (self.command, path.split("/")[0]):
            return self.error(901, "internal error")
        parts = path.split("/")
        if self.command == "GET" and path in ("lights", "schedules"):
            return self.answer(json.dumps(getattr(b, path)).encode())
        if (self.command, path) == ("GET", "config"):
            now, form = time.time() + b.clock_error, "%Y-%m-%dT%H:%M:%S"
            return self.answer(json.dumps({
                "UTC": time.strftime(form, time.gmtime(now)),
                "localtime": time.strftime(form, time.localtime(now))}).encode())
        if self.command == "PUT" and parts[0] == "schedules" and parts[1] in b.schedules:
            b.schedules[parts[1]].update(body)
            return self.ok()
        if (self.command, path) == ("POST", "lights"):
            while b.unpaired:
                b.unpaired -= 1
                b.add()
            return self.ok()
        if (self.command, path) == ("POST", "schedules"):
            assert len(body["name"]) <= 32 and len(body["description"]) <= 64
            sid, b.next_id = str(b.next_id), b.next_id + 1
            b.schedules[sid] = body
            return self.ok({"id": sid})
        if self.command == "DELETE" and parts[0] == "schedules":
            return self.ok() if b.schedules.pop(parts[1], None) else self.error(3, "not available")
        if self.command == "PUT" and path == "groups/0/action":
            chosen = list(b.lights.values())
        elif self.command == "PUT" and parts[0] == "lights" and parts[1] in b.lights:
            chosen = [b.lights[parts[1]]]
            if "bri" in body and not body.get("on", chosen[0]["state"]["on"]):
                return self.error(201, "parameter not modifiable, device is off")
        else:
            return self.error(3, "resource not available")
        for light in chosen:
            light["state"].update({k: v for k, v in body.items() if k in ("on", "bri")})
        self.ok()

    do_GET = do_PUT = do_POST = do_DELETE = handle_any


class FakePlug(Fake):
    """Like old firmware, it answers "Error" when asked for the state it is in."""

    def __init__(self, port=0, udn="uuid:Socket-1_0-TEST", name="Test plug"):
        super().__init__(("127.0.0.1", port), PlugHandler)
        self.on, self.udn, self.name, self.stuck, self.sets = False, udn, name, False, []


class PlugHandler(Quiet):
    def do_GET(self):
        if self.path != "/setup.xml":
            return self.answer(b"", 404)
        self.answer(("<?xml version='1.0'?><root xmlns='urn:Belkin:device-1-0'><device>"
                     "<deviceType>urn:Belkin:device:controllee:1</deviceType>"
                     "<friendlyName>%s</friendlyName><UDN>%s</UDN></device></root>"
                     % (self.server.name, self.server.udn)).encode())

    def do_POST(self):
        p, body = self.server, self.body().decode()
        m = re.fullmatch(r'"urn:Belkin:service:basicevent:1#(Set|Get)BinaryState"',
                         self.headers.get("SOAPACTION", ""))
        if (self.path != "/upnp/control/basicevent1" or not m
                or self.headers.get("Content-Type") != 'text/xml; charset="utf-8"'
                or '<u:%sBinaryState xmlns:u="urn:Belkin:service:basicevent:1">' % m[1] not in body):
            return self.answer(b"bad request", 500)
        value = str(int(p.on))
        if m[1] == "Set":
            wanted = re.search(r"<BinaryState>([01])</BinaryState>", body)[1]
            p.sets.append(wanted == "1")
            if p.stuck or wanted == value:
                value = "Error"
            else:
                p.on, value = wanted == "1", wanted
        self.answer(("<s:Envelope><s:Body><u:%sBinaryStateResponse><BinaryState>%s</BinaryState>"
                     "</u:%sBinaryStateResponse></s:Body></s:Envelope>" % (m[1], value, m[1])).encode())
