#!/usr/bin/env python3
"""Does the Wemo plug still run a schedule stored on the plug itself?

Looks first, without changing anything. Then, only after a yes, it sets the plug's
clock, saves a backup, stores a rule that switches the plug in a few minutes (in the
two layouts known to exist, one after the other), watches, and puts the plug's own
rules back. Nothing here can reset the plug or touch its Wi-Fi.
"""
import base64
import contextlib
import datetime
import http.client
import io
import ipaddress
import json
import os
import re
import signal
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import zipfile

import wemo

RULE_NAME = "Home remote test"
# How two other projects lay out a rule. "Simple Switch" is the Wemo app's own way.
LAYOUTS = ("Simple Switch", "Time Interval")
CLOCK_VALUES = ["DstSupported", "TimeZone", "UTC", "dst"]
TABLES = ("RULES", "RULEDEVICES", "TARGETDEVICES")
BACKUPS = os.path.join(os.path.expanduser("~"), "Wemo rule backup")
MAX_FILE = 5_000_000
# A plug that never had a schedule has no rules file. This is the empty one that the
# Wemo app would have made, with every table: plugs ignore a file that lacks some.
BLANK = """
CREATE TABLE RULES(RuleID PRIMARY KEY, Name TEXT NOT NULL, Type TEXT NOT NULL,
  RuleOrder INTEGER, StartDate TEXT, EndDate TEXT, State TEXT, Sync INTEGER);
CREATE TABLE RULEDEVICES(RuleDevicePK INTEGER PRIMARY KEY AUTOINCREMENT, RuleID INTEGER,
  DeviceID TEXT, GroupID INTEGER, DayID INTEGER, StartTime INTEGER, RuleDuration INTEGER,
  StartAction REAL, EndAction REAL, SensorDuration INTEGER, Type INTEGER, Value INTEGER,
  Level INTEGER, ZBCapabilityStart TEXT, ZBCapabilityEnd TEXT, OnModeOffset INTEGER,
  OffModeOffset INTEGER, CountdownTime INTEGER, EndTime INTEGER);
CREATE TABLE DEVICECOMBINATION(DeviceCombinationPK INTEGER PRIMARY KEY AUTOINCREMENT,
  RuleID INTEGER, SensorID TEXT, SensorGroupID INTEGER, DeviceID TEXT, DeviceGroupID INTEGER);
CREATE TABLE GROUPDEVICES(GroupDevicePK INTEGER PRIMARY KEY AUTOINCREMENT, GroupID INTEGER,
  DeviceID TEXT);
CREATE TABLE LOCATIONINFO(LocationPk INTEGER PRIMARY KEY AUTOINCREMENT, cityName TEXT,
  countryName TEXT, latitude TEXT, longitude TEXT, countryCode TEXT, region TEXT);
CREATE TABLE BLOCKEDRULES(Primarykey INTEGER PRIMARY KEY AUTOINCREMENT, ruleId TEXT);
CREATE TABLE RULESNOTIFYMESSAGE(RuleID INTEGER PRIMARY KEY AUTOINCREMENT,
  NotifyRuleID INTEGER, Message TEXT, Frequency INTEGER);
CREATE TABLE SENSORNOTIFICATION(SensorNotificationPK INTEGER PRIMARY KEY AUTOINCREMENT,
  RuleID INTEGER, NotifyRuleID INTEGER, NotificationMessage TEXT, NotificationDuration INTEGER);
CREATE TABLE TARGETDEVICES(TargetDevicesPK INTEGER PRIMARY KEY AUTOINCREMENT, RuleID INTEGER,
  DeviceID TEXT, DeviceIndex INTEGER);
"""


class Stop(Exception):
    """The test can't go on. The message says why."""


class Plug:
    def __init__(self, ip, ports=wemo.PORTS):
        self.ip, self.ports, self.port, self.info = ip, ports, None, ""
        self.no_file = False        # did the last fetch find no rules file?

    def http(self, method, path, body=None, headers=None, timeout=5, port=None):
        conn = http.client.HTTPConnection(self.ip, port or self.port, timeout=timeout)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read(MAX_FILE)
        except (OSError, http.client.HTTPException) as e:
            raise Stop("The plug didn't answer (%s)." % (e or type(e).__name__)) from e
        finally:
            conn.close()

    def find(self):
        for port in self.ports:
            try:
                status, data = self.http("GET", "/setup.xml", timeout=3, port=port)
            except Stop:
                continue
            text = data.decode("utf-8", "replace")
            if status == 200 and "urn:Belkin:device:" in text:
                self.port, self.info = port, text
                return self
        raise Stop("No Wemo answered at %s. Check the address and that this Mac is on "
                   "the same Wi-Fi." % self.ip)

    def tag(self, name):
        m = re.search(r"<%s>([^<]*)</%s>" % (name, name), self.info)
        return m[1].strip() if m else ""

    def soap(self, service, action, value="", timeout=10):
        kind = "urn:Belkin:service:%s:1" % service
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                '<u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>'
                % (action, kind, value, action)).encode()
        status, data = self.http(
            "POST", "/upnp/control/%s1" % service, body,
            {"Content-Type": 'text/xml; charset="utf-8"',
             "SOAPACTION": '"%s#%s"' % (kind, action)}, timeout)
        if status != 200:
            raise Stop("The plug refused %s (HTTP %d)." % (action, status))
        reply = data.decode("utf-8", "replace")
        if re.search(r"<(\w+:)?Fault>", reply):     # an error, though it says HTTP 200
            code = re.search(r"<errorCode>\s*(\d+)", reply)
            raise Stop("The plug refused %s (error %s)." % (action, code[1] if code else "?"))
        return reply

    def clock(self):
        """What the plug says the time is, or why it doesn't."""
        try:
            reply = self.soap("timesync", "GetTime")
        except Stop as e:
            return "unknown. %s" % e
        return " ".join(re.sub(r"<[^>]*>", " ", reply).split()) or "an empty answer"

    def set_clock(self):
        """Give the plug this Mac's time, if it takes the values we know of."""
        status, data = self.http("GET", "/timesyncservice.xml")
        action = re.search(r"<action>\s*<name>\s*TimeSync\s*</name>(.*?)</action>",
                           data.decode("utf-8", "replace"), re.S)
        if status != 200 or not action:
            raise Stop("The plug doesn't describe how to set its clock. Nothing was changed.")
        values = []
        for argument in re.findall(r"<argument>(.*?)</argument>", action[1], re.S):
            name = re.search(r"<name>\s*(\w+)", argument)
            if name and not re.search(r"<direction>\s*out", argument):
                values.append(name[1])
        if sorted(values) != CLOCK_VALUES:
            raise Stop("The plug's clock command takes other values (%s). Nothing was changed."
                       % ", ".join(values))
        now = time.time()
        reply = self.soap("timesync", "TimeSync", (
            "<UTC>%d</UTC><TimeZone>%s</TimeZone><dst>%d</dst><DstSupported>%d</DstSupported>"
            % (now, zone(time.timezone), time.localtime(now).tm_isdst > 0, time.daylight != 0)))
        return " ".join(re.sub(r"<[^>]*>", " ", reply).split())

    def is_on(self):
        m = re.search(r"<BinaryState>\s*(\d+)", self.soap("basicevent", "GetBinaryState"))
        if not m:
            raise Stop("The plug didn't say whether it is on.")
        return m[1] != "0"

    def switch(self, on):
        if self.is_on() != on:
            self.soap("basicevent", "SetBinaryState", "<BinaryState>%d</BinaryState>" % on)

    def fetch(self):
        """The rules on the plug, as (version, the zip file exactly as sent).

        With no rules file on the plug, that is a blank one.
        """
        reply = self.soap("rules", "FetchRules")
        version = re.search(r"<ruleDbVersion>\s*(\d+)", reply)
        path = re.search(r"<ruleDbPath>\s*([^<\s]+)", reply)
        if not version or not path:
            raise Stop("The plug didn't say where its rules are.")
        # Only ever ask the plug itself, whatever address the reply names.
        status, data = self.http("GET", urllib.parse.urlsplit(path[1]).path, timeout=15)
        self.no_file = status == 404
        if self.no_file:
            return int(version[1]), blank_file()
        if status != 200:
            raise Stop("The plug didn't hand over its rules file (HTTP %d)." % status)
        return int(version[1]), data

    def store(self, version, name, database):
        # The plug wants the CDATA markers themselves escaped, and only applies the
        # file when processDb is 1.
        reply = self.soap("rules", "StoreRules",
                          "<ruleDbVersion>%d</ruleDbVersion><processDb>1</processDb>"
                          "<ruleDbBody>&lt;![CDATA[%s]]&gt;</ruleDbBody>"
                          % (version, base64.b64encode(pack(name, database)).decode()), 30)
        if "successful" not in reply.lower():
            raise Stop("The plug didn't accept the rules.")


# ---------------------------------------------------------------- the rules file

def zone(seconds_west):
    """The standard time zone as the plug wants it, such as -07.00."""
    hours = -seconds_west / 3600
    return ("-" if hours < 0 else "") + "%05.2f" % abs(hours)


def pack(name, database):
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, database)
    return packed.getvalue()


def blank_file():
    with opened(b"") as (db, content):
        db.executescript(BLANK)
        return pack("temppluginRules.db", content())


def unpack(data):
    """The (name, bytes) of the database in the plug's zip file."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            (entry,) = z.infolist()
            if entry.file_size > MAX_FILE:
                raise ValueError("too large")
            return entry.filename, z.read(entry)
    except (zipfile.BadZipFile, ValueError, RuntimeError, NotImplementedError) as e:
        raise Stop("The plug's rules file has an unknown format: %s" % e) from e


@contextlib.contextmanager
def opened(database):
    """The database as (connection, function that returns its bytes)."""
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "rules.db")
        with open(path, "wb") as f:
            f.write(database)

        def content():
            with open(path, "rb") as f:
                return f.read()
        with contextlib.closing(sqlite3.connect(path)) as db:
            try:
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise Stop("The plug's rules file is damaged.")
                if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                    raise Stop("The plug's rules file has an unexpected format.")
                yield db, content
            except sqlite3.Error as e:
                raise Stop("The plug's rules file has an unexpected layout: %s" % e) from e


def rows(database):
    """Every rule row, for showing and for comparing."""
    with opened(database) as (db, _):
        result = {}
        for table in TABLES:
            cursor = db.execute("SELECT * FROM " + table)
            names = [c[0] for c in cursor.description]
            result[table] = [dict(zip(names, row)) for row in cursor]
        return result


def add_rule(database, udn, when, on, layout=LAYOUTS[0]):
    """The same database plus one weekly rule, in one of the LAYOUTS."""
    simple = layout == LAYOUTS[0]
    unused = -1 if simple else 0
    with opened(database) as (db, content):
        def insert(table, **values):
            have = {c[1] for c in db.execute("PRAGMA table_info(%s)" % table)}
            if set(values) - have:
                raise Stop("The plug's %s table lacks %s." % (
                    table, ", ".join(sorted(set(values) - have))))
            db.execute("INSERT INTO %s (%s) VALUES (%s)" % (
                table, ", ".join(values), ", ".join("?" * len(values))), list(values.values()))
        rule = 1 + max([0] + [int(r[0] or 0) for r in db.execute("SELECT RuleID FROM RULES")])
        order = 1 + max([-1] + [int(r[0] or 0) for r in db.execute("SELECT RuleOrder FROM RULES")])
        insert("RULES", RuleID=rule, Name=RULE_NAME, Type=layout, RuleOrder=order,
               StartDate="12201982", EndDate="07301982", State="1", Sync="NOSYNC")
        insert("RULEDEVICES", RuleID=rule, DeviceID=udn, GroupID=0,
               DayID=when.isoweekday() % 7 + 1,             # 1 = Sunday ... 7 = Saturday
               StartTime=when.hour * 3600 + when.minute * 60 + when.second, RuleDuration=0,
               StartAction=float(on), EndAction=float(on) if simple else -1.0,
               SensorDuration=unused, Type=unused, Value=unused, Level=unused, ZBCapabilityStart="", ZBCapabilityEnd="", OnModeOffset=unused,
               OffModeOffset=unused, CountdownTime=unused, EndTime=-1)
        insert("TARGETDEVICES", RuleID=rule, DeviceID=udn, DeviceIndex=0)
        db.commit()
        return content()


# ---------------------------------------------------------------- backup and restore

def pending_path():
    return os.path.join(BACKUPS, "restore-needed.json")


def save(path, data):
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def back_up(udn, data):
    os.makedirs(BACKUPS, mode=0o700, exist_ok=True)
    path = os.path.join(BACKUPS, time.strftime("rules-%Y%m%d-%H%M%S.zip"))
    save(path, data)
    save(pending_path(), json.dumps({"udn": udn, "file": path}).encode())
    return path


def restore(plug, data, pause=3):
    """Put the backed-up rules back, and check that the plug really has them."""
    name, original = unpack(data)
    wanted, problem, missing = rows(original), None, False
    for attempt in range(4):
        if attempt:
            time.sleep(pause * attempt)
        try:
            plug.find()             # its port can change
            version, current = plug.fetch()
            if plug.no_file and not missing:
                missing = True      # maybe still storing, so believe it only the second time
                continue
            if rows(unpack(current)[1]) == wanted:
                os.remove(pending_path())
                return
            if attempt < 3:
                plug.store(version + 1, name, original)
        except Stop as e:
            problem = e
    raise Stop("The plug's own rules are NOT back yet. %s\nKeep the plug powered and run "
               "this again: it puts them back first." % (problem or "It kept the test rule."))


def finish_earlier(plug):
    """Restore after a test that was cut off, for example by closing the window."""
    try:
        with open(pending_path(), encoding="utf-8") as f:
            pending = json.load(f)
    except FileNotFoundError:
        return
    if pending["udn"] != plug.tag("UDN"):
        raise Stop("An earlier test on another Wemo still has to be undone. Enter that "
                   "plug's address.")
    print("An earlier test was cut off. Putting the plug's own rules back first.")
    with open(pending["file"], "rb") as f:
        restore(plug, f.read())
    print("ok    the plug's own rules are back")


# ---------------------------------------------------------------- the test

def look(plug):
    """Show what the plug has, changing nothing. Returns (version, zip, database)."""
    print("ok    found %s, model %s, firmware %s" % (
        plug.tag("friendlyName") or "a Wemo", plug.tag("modelName") or "?",
        plug.tag("firmwareVersion") or "?"))
    if "urn:Belkin:service:rules:1" not in plug.info:
        raise Stop("This plug can't store rules, so there is nothing to test.")
    version, data = plug.fetch()
    database = unpack(data)[1]
    found = rows(database)
    if plug.no_file:
        print("ok    it has no schedules stored, and no rules file yet (version %d)" % version)
    else:
        print("ok    read its rules file (version %d): %d rule(s)" % (version, len(found["RULES"])))
    for table in TABLES:
        for row in found[table]:
            shown = {k: "(plug)" if k == "DeviceID" else v for k, v in row.items()}
            print("      %s %s" % (table, shown))
    if any(r["Name"] == RULE_NAME for r in found["RULES"]):
        raise Stop("A test rule from before is still on the plug, but its backup is missing.")
    print("      Its clock: %s" % plug.clock())
    return version, data, database


def watch(plug, was_on, dues, early, late, poll):
    """Which of the due times made the plug switch (0, 1...), or None."""
    while time.time() < dues[-1] + late:
        try:
            switched = plug.is_on() != was_on
        except Stop:
            switched = False        # a missed answer; ask again
        if switched:
            passed = [i for i, due in enumerate(dues) if time.time() >= due - early]
            if not passed:
                raise Stop("The plug switched too early, so something else did it. "
                           "Run the test again.")
            return passed[-1]
        time.sleep(poll)
    return None


def test(plug, version, data, database, lead=180, gap=120, early=5, late=120, poll=2,
         whole_minute=True):
    """Set the clock, store the rule both ways, watch, and always put the rules back.

    Returns the layout that worked, or None.
    """
    name = unpack(data)[0]
    was_on = plug.is_on()
    print("ok    clock sent. The plug answered: %s" % (plug.set_clock() or "(nothing)"))
    print("      Its clock now: %s" % plug.clock())
    when = datetime.datetime.now() + datetime.timedelta(seconds=lead)
    if whole_minute:
        when = (when + datetime.timedelta(seconds=59)).replace(second=0)
    when = when.replace(microsecond=0)
    whens = [when + datetime.timedelta(seconds=gap * i) for i in range(len(LAYOUTS))]
    changed = database
    for at, layout in zip(whens, LAYOUTS):
        changed = add_rule(changed, plug.tag("UDN"), at, not was_on, layout)
    print("ok    backup saved: %s" % back_up(plug.tag("UDN"), data))
    try:
        plug.store(version + 1, name, changed)
        for _ in range(3):          # it may need a moment to store them
            time.sleep(min(3, lead / 8))
            plug.find()
            kept = rows(unpack(plug.fetch()[1])[1]) == rows(changed)
            if kept:
                break
        if not kept:
            raise Stop("The plug said yes but didn't keep the rule.")
        print("ok    rule stored on the plug, in two layouts")
        print("      It should turn itself %s at %s. Don't touch it. Watching..." % (
            "off" if was_on else "on", " or ".join(w.strftime("%H:%M:%S") for w in whens)), flush=True)
        ran = watch(plug, was_on, [w.timestamp() for w in whens], early, late, poll)
        return None if ran is None else LAYOUTS[ran]
    finally:
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)      # don't cut off the clean-up
        print("      Putting the plug's own rules back...", flush=True)
        restore(plug, data)
        print("ok    the plug's own rules are back")
        plug.switch(was_on)


def configured_ip():
    here = os.path.dirname(os.path.abspath(__file__))
    app = os.path.expanduser("~/Library/Application Support/HomeRemote")
    for folder in (here, app):
        try:
            with open(os.path.join(folder, "config.json"), encoding="utf-8") as f:
                return json.load(f)["wemo"]["ip"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return ""


def main():
    def interrupted(*_):
        raise KeyboardInterrupt
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, interrupted)
    known = configured_ip()
    ip = input("Wemo IP address%s: " % (" [%s]" % known if known else "")).strip() or known
    try:
        if not ipaddress.IPv4Address(ip).is_private:
            raise ValueError
    except ValueError:
        raise Stop("That isn't an address on a home network.") from None

    print("\nPart 1: looking only. Nothing is changed.")
    plug = Plug(ip).find()
    finish_earlier(plug)
    version, data, database = look(plug)

    on, no_file = plug.is_on(), plug.no_file
    print("\nPart 2: the test. It takes about 8 minutes and")
    print("  - sets the plug's clock from this Mac")
    print("  - creates the plug's first rules file" if no_file else
          "  - saves a backup of the rules shown above")
    print("  - stores a test rule in two layouts, so the plug turns itself %s" % ("off" if on else "on"))
    print("  - %s, and switches it back %s" % (
        "removes the test rule again" if no_file else "puts the plug's own rules back",
        "on" if on else "off"))
    if no_file:
        print("One thing can't be undone: an empty rules file stays on the plug afterwards.")
    print("Unplug any heater, iron or medical device from it first. Keep this Mac open and")
    print("don't unplug the Wemo until this says it has finished.")
    if input("Type yes to run the test: ").strip().lower() != "yes":
        print("\nStopped. Nothing was changed on the plug.")
        return 0
    layout = test(plug, version, data, database)
    if layout:
        print("\nRESULT: IT WORKED (%s). The plug ran its own schedule." % layout)
    else:
        print("\nRESULT: IT DIDN'T SWITCH. The plug kept the rule but ran neither layout.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as e:
        print("\nSTOPPED:", e)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
    sys.exit(1)
