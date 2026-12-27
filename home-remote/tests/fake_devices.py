"""Stand-ins for the Hue Bridge and the Wemo plug."""
import base64
import calendar
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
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
        self.ghosts = {}            # deleted schedules, still listed this many more times
        self.lag = 0
        self.names_only = False     # very early firmware lists schedules like that
        self.timezone = "Europe/Paris"      # "none" is a bridge that was never told
        self.clock_set, self.clock_locked = True, False     # unset, it sits in 1970
        self.one_per_name = False   # drops a schedule whose name is taken, but says "success"
        self.presses = 1        # requests for a username before the button is pressed
        for _ in range(bulbs):
            self.add()

    def times(self):
        now = time.time() + self.clock_error if self.clock_set else 0
        return time.gmtime(now), time.localtime(now) if self.clock_set else time.gmtime(0)

    def run_schedules(self):
        """Run the weekly schedules by the bridge's own clock, until the program ends."""
        last = None
        while True:
            now = self.times()[1]
            minute = time.strftime("T%H:%M:00", now)
            for item in list(self.schedules.values()) if minute != last else ():
                mask, _, at = item["localtime"][1:].partition("/")
                if self.clock_set and at == minute and int(mask) & 64 >> now.tm_wday:
                    BridgeHandler.switch(self, item["command"]["address"].split("/", 3)[3],
                                         item["command"]["body"])
            last = minute
            time.sleep(.5)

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
        if (self.command, self.path) == ("POST", "/api"):
            b.presses -= 1
            return self.error(101, "link button not pressed") if b.presses >= 0 else self.ok(
                {"username": USER})
        _, _, user, path = self.path.split("/", 3)
        if user != USER:
            return self.error(1, "unauthorized user")
        if self.command != "GET":
            b.writes.append((self.command, path, body))
        if b.fail and b.fail == (self.command, path.split("/")[0]):
            return self.error(901, "internal error")
        parts = path.split("/")
        if (self.command, path) == ("GET", "schedules"):
            listed = dict(b.schedules)
            for sid, ghost in b.ghosts.items():
                if ghost[1] > 0:
                    ghost[1] -= 1
                    listed[sid] = ghost[0]
            if any(g[1] >= 0 and k in listed for k, g in b.ghosts.items()) and not b.names_only:
                return self.answer(json.dumps(dict(sorted(listed.items()))).encode())
        if self.command == "GET" and b.names_only and parts[0] == "schedules":
            return self.answer(json.dumps(b.schedules[parts[1]] if parts[1:] else {
                k: {"name": v["name"]} for k, v in b.schedules.items()}).encode())
        if self.command == "GET" and path in ("lights", "schedules"):
            return self.answer(json.dumps(getattr(b, path)).encode())
        if (self.command, path) == ("GET", "config"):
            form, (utc, local) = "%Y-%m-%dT%H:%M:%S", b.times()
            return self.answer(json.dumps({
                "UTC": time.strftime(form, utc), "timezone": b.timezone,
                "localtime": "none" if b.timezone == "none" else time.strftime(form, local),
            }).encode())
        if (self.command, path) == ("PUT", "config"):
            if "UTC" in body and b.clock_locked:
                return self.error(6, "parameter, UTC, not available")
            if "UTC" in body:
                sent = calendar.timegm(time.strptime(body["UTC"], "%Y-%m-%dT%H:%M:%S"))
                b.clock_set, b.clock_error = True, round((sent - time.time()) / 60) * 60
            b.timezone = body.get("timezone", b.timezone)
            return self.ok()
        if self.command == "PUT" and parts[0] == "schedules" and parts[1] in b.schedules:
            b.schedules[parts[1]].update(body)
            return self.ok()
        if (self.command, path) == ("POST", "lights"):
            while b.unpaired:
                b.unpaired -= 1
                b.add()
            return self.ok()
        if (self.command, path) == ("POST", "schedules"):
            if b.timezone == "none":
                return self.error(7, "Cannot set parameter localtime because timezone has not "
                                     "been configured")
            if "autodelete" in body:        # as a real first-generation bridge answers
                return self.error(6, "parameter, autodelete, not available")
            assert len(body["name"]) <= 32 and len(body["description"]) <= 64
            sid, b.next_id = str(b.next_id), b.next_id + 1
            if not b.one_per_name or body["name"] not in [
                    item["name"] for item in b.schedules.values()]:
                b.schedules[sid] = body
            return self.ok({"id": sid})
        if self.command == "DELETE" and parts[0] == "schedules":
            if parts[1] not in b.schedules:
                return self.error(3, "not available")
            b.ghosts[parts[1]] = [b.schedules.pop(parts[1]), b.lag]
            return self.ok()
        if self.command == "PUT" and path == "groups/0/action":
            pass
        elif self.command == "PUT" and parts[0] == "lights" and parts[1] in b.lights:
            if "bri" in body and not body.get("on", b.lights[parts[1]]["state"]["on"]):
                return self.error(201, "parameter not modifiable, device is off")
        else:
            return self.error(3, "resource not available")
        self.switch(b, path, body)
        self.ok()

    @staticmethod
    def switch(bridge, path, body):
        for light in bridge.lights.values() if path == "groups/0/action" else [
                bridge.lights[path.split("/")[1]]]:
            light["state"].update({k: v for k, v in body.items() if k in ("on", "bri")})

    do_GET = do_PUT = do_POST = do_DELETE = handle_any


class FakePlug(Fake):
    """Like old firmware, it answers "Error" when asked for the state it is in."""

    def __init__(self, port=0, udn="uuid:Socket-1_0-TEST", name="Test plug"):
        super().__init__(("127.0.0.1", port), PlugHandler)
        self.on, self.udn, self.name, self.stuck, self.sets = False, udn, name, False, []
        # Rules kept on the plug. mode: "works", "never runs", "forgets" or "refuses"
        self.rules, self.version, self.mode, self.stores = rules_zip(), 7, "works", []
        self.fired, self.clock = set(), None

    def query(self, sql):
        with tempfile.TemporaryDirectory() as folder:
            with zipfile.ZipFile(io.BytesIO(self.rules)) as z:
                path = z.extract(z.namelist()[0], folder)
            db = sqlite3.connect(path)
            try:
                return db.execute(sql).fetchall()
            finally:
                db.close()

    def run_rules(self):
        if self.mode != "works" or not self.rules or not self.clock:
            return
        now = time.localtime()
        second = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
        for rule, start, action in self.query(
                "SELECT d.RuleID, StartTime, StartAction FROM RULEDEVICES d JOIN RULES r ON "
                "r.RuleID = d.RuleID WHERE State = '1' AND r.Type = 'Simple Switch' AND "
                "DayID = %d" % ((now.tm_wday + 1) % 7 + 1)):
            if 0 <= second - start < 5 and rule not in self.fired:
                self.fired.add(rule)
                self.on = action == 1


def rules_zip():
    """A rules file with one old, switched-off rule, and a table that must survive."""
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "rules.db")
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE RULES (RuleID PRIMARY KEY, Name TEXT NOT NULL, Type TEXT NOT NULL,
                RuleOrder INTEGER, StartDate TEXT, EndDate TEXT, State TEXT, Sync INTEGER);
            CREATE TABLE RULEDEVICES (RuleDevicePK INTEGER PRIMARY KEY AUTOINCREMENT,
                RuleID INTEGER, DeviceID TEXT, GroupID INTEGER, DayID INTEGER, StartTime INTEGER,
                RuleDuration INTEGER, StartAction REAL, EndAction REAL, SensorDuration INTEGER,
                Type INTEGER, Value INTEGER, Level INTEGER, ZBCapabilityStart TEXT,
                ZBCapabilityEnd TEXT, OnModeOffset INTEGER, OffModeOffset INTEGER,
                CountdownTime INTEGER, EndTime INTEGER);
            CREATE TABLE TARGETDEVICES (TargetDevicesPK INTEGER PRIMARY KEY AUTOINCREMENT,
                RuleID INTEGER, DeviceID TEXT, DeviceIndex INTEGER);
            CREATE TABLE LOCATIONINFO (LocationPk INTEGER PRIMARY KEY, cityName TEXT);
            INSERT INTO RULES VALUES (4, 'Old rule', 'Simple Switch', 2, '12201982', '07301982',
                '0', 'NOSYNC');
            INSERT INTO LOCATIONINFO VALUES (1, 'Testville');""")
        db.close()
        with open(path, "rb") as f:
            data = f.read()
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as z:
        z.writestr("temppluginRules.db", data)
    return packed.getvalue()


class PlugHandler(Quiet):
    def do_GET(self):
        if self.path == "/rules.db":
            return self.answer(self.server.rules or b"", 200 if self.server.rules else 404)
        if self.path != "/setup.xml":
            return self.answer(b"", 404)
        self.answer(("<?xml version='1.0'?><root xmlns='urn:Belkin:device-1-0'><device>"
                     "<deviceType>urn:Belkin:device:controllee:1</deviceType>"
                     "<friendlyName>%s</friendlyName><UDN>%s</UDN>"
                     "<serviceType>urn:Belkin:service:rules:1</serviceType></device></root>"
                     % (self.server.name, self.server.udn)).encode())

    def do_POST(self):
        p, body = self.server, self.body().decode()
        if self.path == "/upnp/control/rules1":
            return self.rules(p, body)
        if self.path == "/upnp/control/timesync1":
            if "#GetTime" in self.headers.get("SOAPACTION", "") and not p.clock:
                return self.answer(b"<s:Fault><errorCode>501</errorCode></s:Fault>")
            if "#TimeSync" in self.headers.get("SOAPACTION", ""):
                p.clock = re.search(r"<UTC>(\d+)</UTC><TimeZone>(-?\d\d\.\d\d)</TimeZone>"
                                    r"<dst>([01])</dst><DstSupported>([01])</DstSupported>",
                                    body).groups()
            return self.answer(("<status>%s</status>" % " ".join(p.clock)).encode())
        p.run_rules()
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

    def rules(self, p, body):
        action = self.headers.get("SOAPACTION", "").strip('"').rpartition("#")[2]
        if action == "FetchRules":
            # An address that isn't the plug's: only the path may be used.
            return self.answer(("<ruleDbVersion>%d</ruleDbVersion><ruleDbPath>"
                                "http://203.0.113.9:1/rules.db</ruleDbPath>" % p.version).encode())
        m = re.search(r"<ruleDbVersion>(\d+)</ruleDbVersion><processDb>1</processDb>"
                      r"<ruleDbBody>&lt;!\[CDATA\[([A-Za-z0-9+/=]+)\]\]&gt;</ruleDbBody>", body)
        p.stores.append(int(m[1]))
        if p.mode == "refuses":
            return self.answer(b"<errorInfo>failed</errorInfo>")
        if p.mode != "forgets":
            p.version, p.rules = int(m[1]), base64.b64decode(m[2])
        self.answer(b"<errorInfo>Storing of rules DB Successful!</errorInfo>")
