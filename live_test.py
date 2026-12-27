#!/usr/bin/env python3
"""Exercise every feature on the real lamps, through the running server.

Tests each bulb on its own, checking that the others don't change, and then all
of them together. Takes about 45 seconds and puts the lamps back. Fades are started and
then reversed or stopped, not watched to the end.
"""
import http.client
import json
import sys
import time

import server


def main():
    try:
        config = server.load_config()
    except server.ConfigError as e:
        print("FAIL  config:", e)
        return 1
    address = server.lan_address(config)
    if not address:
        print("FAIL  This computer isn't on the bridge's network.")
        return 1

    def call(path, body=None):
        conn = http.client.HTTPConnection(address, config["port"], timeout=30)
        try:
            conn.request("GET" if body is None else "POST", path,
                         None if body is None else json.dumps(body),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            data = json.loads(response.read())
        finally:
            conn.close()
        if response.status != 200:
            raise RuntimeError(data.get("error", "HTTP %d" % response.status))
        return data

    failures = []

    def check(label, ok):       # goes on after a failure, so one run shows them all
        print("ok   " if ok else "FAIL ", label, flush=True)
        if not ok:
            failures.append(label)

    bridge = server.Bridge(config["bridge_ip"], config["username"], config["bridge_port"])

    def timers():
        return [s for s in bridge.call("GET", "/schedules").values()
                if s.get("name") == server.SCHEDULE_NAME]

    for attempt in range(20):       # the server may still be starting
        try:
            before = call("/api/state")
            break
        except OSError:
            time.sleep(1)
        except RuntimeError as e:
            print("FAIL ", e)
            return 1
    else:
        print("FAIL  The server isn't answering on http://%s:%d" % (address, config["port"]))
        return 1

    lamps = before["lamps"]
    print("ok    Bridge answered. Bulbs found: %d" % len(lamps))
    for lamp in lamps:
        print("      ID %s  %s  (%s%s)" % (lamp["id"], lamp["name"], "on" if lamp["on"] else "off",
                                          "" if lamp["reachable"] else ", UNREACHABLE"))
    if any(lamp["sleep"] or lamp["fade"] for lamp in lamps):
        print("SKIP  A fade or sleep timer is running, so the lamps were left alone.")
        return 1

    def view(state, ids):
        return [lamp for lamp in state["lamps"] if lamp["id"] in ids]

    def exercise(target, ids, label):
        print("\n" + label)

        def step(name, path, body, expected):
            others = [lamp["id"] for lamp in lamps if lamp["id"] not in ids]
            try:
                untouched = view(call("/api/state"), others)
                state = call(path, dict(body, target=target))
            except RuntimeError as e:
                print("      Error: %s" % e)
                return check(name, False)
            passed = all(expected(lamp) for lamp in view(state, ids))
            if not passed:
                print("      Reported: %s" % json.dumps(view(state, ids)))
            check(name, passed)
            if view(state, others) != untouched:
                check("  and left the other bulbs alone", False)

        def fading(direction):
            return lambda lamp: lamp["fade"] and lamp["fade"]["direction"] == direction

        step("On", "/api/power", {"on": True}, lambda lamp: lamp["on"])
        time.sleep(1)
        for bri in (1, 127, 254):
            step("Brightness %d" % bri, "/api/brightness", {"bri": bri},
                 lambda lamp: lamp["bri"] == bri)
            time.sleep(1.5)
        if target != server.ALL:
            step("Blink accepted", "/api/blink", {}, lambda lamp: True)
            time.sleep(1.5)
            name = view(before, ids)[0]["name"]
            step("Rename accepted (same name)", "/api/rename", {"name": name},
                 lambda lamp: lamp["name"] == name)
        step("30 s fade out started", "/api/fade", {"direction": "out"}, fading("out"))
        time.sleep(3)
        step("30 s fade in started", "/api/fade", {"direction": "in"}, fading("in"))
        time.sleep(2)
        for minutes in (10, 20, 30):
            step("%d min sleep timer started" % minutes, "/api/sleep", {"minutes": minutes},
                 lambda lamp: lamp["sleep"] and lamp["sleep"]["minutes"] == minutes)
            check("  and stored on the bridge", len(timers()) == len(ids))
        step("Sleep timer cancelled", "/api/sleep/cancel", {}, lambda lamp: not lamp["sleep"])
        check("  and removed from the bridge", not timers())
        step("Off", "/api/power", {"on": False}, lambda lamp: not lamp["on"])
        time.sleep(1)

    def daily_schedule():
        """Store a daily schedule due 12 hours from now, then remove it."""
        print("\nDaily schedule")
        at = time.strftime("%H:%M", time.localtime(time.time() + 12 * 3600))
        shift = server.Lamps(bridge)._clock_shift()     # also sets a missing time zone
        reply = bridge.call("POST", "/schedules", server.daily_schedule(
            bridge.username, "Lamp remote test", server.ALL, at, {"on": False}))
        sid = str(reply[0]["success"]["id"])
        try:
            bridge.settle(present=[sid])
            stored = bridge.call("GET", "/schedules").get(sid, {})
            check("Accepted by the bridge", stored.get("localtime") == "W127/T%s:00" % at)
        finally:
            bridge.call("DELETE", "/schedules/" + sid)
            bridge.settle(absent=[sid])
        if abs(shift) >= server.CLOCK_TOLERANCE:
            print("NOTE  The bridge's clock is %d min %s. The app corrects schedules for this."
                  % (abs(shift), "ahead" if shift > 0 else "behind"))
        check("Removed again", sid not in bridge.call("GET", "/schedules"))

    problems = []
    usable = [lamp for lamp in lamps if lamp["reachable"]]
    groups = [(lamp["id"], [lamp["id"]], "%s (ID %s)" % (lamp["name"], lamp["id"]))
              for lamp in usable]
    if len(usable) > 1 and len(usable) == len(lamps):
        groups.append((server.ALL, [lamp["id"] for lamp in lamps], "All bulbs together"))
    try:
        for part, args in [(exercise, g) for g in groups] + [(daily_schedule, ())]:
            try:
                part(*args)
            except (RuntimeError, server.AppError, OSError) as e:
                print("FAIL ", e)
                failures.append(str(e))
        if failures:
            problems.append("%d checks failed" % len(failures))
    finally:
        print()
        try:
            for lamp in usable:
                call("/api/brightness", {"target": lamp["id"], "bri": lamp["bri"]})
                if not lamp["on"]:
                    call("/api/power", {"target": lamp["id"], "on": False})
            print("Lamps put back as they were.")
        except (RuntimeError, OSError) as e:
            print("FAIL  Couldn't put the lamps back:", e)
            problems.append("the lamps weren't put back")

    for lamp in lamps:
        if not lamp["reachable"]:
            problems.append("%s is unreachable: switch it on at the wall, wait a minute"
                            % lamp["name"])
    if len(lamps) < 2:
        print("NOTE  The bridge knows fewer than 2 bulbs. To add one, open the app and use "
              "\"Search for bulb\", then run this again.")
    if problems:
        print("Live test INCOMPLETE:")
        for problem in problems:
            print("  -", problem)
        print("Then run it again.")
        return 1
    print("Live test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
