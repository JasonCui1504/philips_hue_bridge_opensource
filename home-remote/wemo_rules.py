"""The schedules an old Wemo plug keeps in its own memory.

The plug holds them as a zipped SQLite file. Everything in it that isn't ours stays
as it is. The layout is the Wemo app's own; a Wemo Mini was seen to run it.
"""
import contextlib
import io
import os
import sqlite3
import tempfile
import zipfile

from common import AppError

NAME = "Home remote"            # our rules' names start with this
MAX_FILE = 5_000_000
# A plug that never had a schedule has no file. This is an empty one with every table
# the Wemo app makes: plugs ignore a file that lacks some.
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
        raise AppError("The plug's schedule file has an unknown format.") from e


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
                yield db, content
            except sqlite3.Error as e:
                raise AppError("The plug's schedule file has an unexpected layout.") from e


def wanted(items):
    """What the plug should hold for these weekly schedules, in comparable form."""
    return sorted((int(i["time"][:2]) * 3600 + int(i["time"][3:]) * 60, i["on"], tuple(sorted(
        (day + 1) % 7 + 1 for day in i["days"])))           # 1 = Sunday ... 7 = Saturday
        for i in items if i["enabled"])


def ours(data):
    """What the plug's file holds for us, in the same form."""
    with opened(unpack(data)[1]) as (db, _):
        rules = {}
        for rule, state, day, start, action in db.execute(
                "SELECT r.RuleID, r.State, d.DayID, d.StartTime, d.StartAction FROM RULES r "
                "LEFT JOIN RULEDEVICES d ON d.RuleID = r.RuleID WHERE r.Name LIKE ?",
                (NAME + "%",)):
            rules.setdefault((rule, state, start, action), []).append(day or 0)
        return sorted((start or 0, action == 1 if state == "1" else None, tuple(sorted(days)))
                      for (_, state, start, action), days in rules.items())


def replace(data, udn, items):
    """The plug's file with our rules replaced by these schedules."""
    name, database = unpack(data)
    with opened(database) as (db, content):
        def insert(table, **values):
            db.execute("INSERT INTO %s (%s) VALUES (%s)" % (
                table, ", ".join(values), ", ".join("?" * len(values))), list(values.values()))
        old = db.execute("SELECT RuleID FROM RULES WHERE Name LIKE ?", (NAME + "%",)).fetchall()
        for table in ("RULEDEVICES", "TARGETDEVICES", "RULES"):
            db.executemany("DELETE FROM %s WHERE RuleID = ?" % table, old)
        rule, order = (max([0] + [int(r[0] or 0) for r in db.execute(
            "SELECT %s FROM RULES" % column)]) for column in ("RuleID", "RuleOrder"))
        for start, on, days in wanted(items):
            rule, order = rule + 1, order + 1
            insert("RULES", RuleID=rule, Name="%s %d" % (NAME, rule), Type="Simple Switch",
                   RuleOrder=order, StartDate="12201982", EndDate="07301982", State="1",
                   Sync="NOSYNC")
            for day in days:
                insert("RULEDEVICES", RuleID=rule, DeviceID=udn, GroupID=0, DayID=day,
                       StartTime=start, RuleDuration=0, StartAction=float(on),
                       EndAction=float(on), SensorDuration=-1, Type=-1, Value=-1, Level=-1,
                       ZBCapabilityStart="", ZBCapabilityEnd="", OnModeOffset=-1,
                       OffModeOffset=-1, CountdownTime=-1, EndTime=-1)
            insert("TARGETDEVICES", RuleID=rule, DeviceID=udn, DeviceIndex=0)
        db.commit()
        return pack(name, content())
