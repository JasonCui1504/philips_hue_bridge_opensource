#!/usr/bin/env python3
"""Test the real devices through the running server, then put them back.

Takes about a minute. Asks before switching anything, unless run with --yes.
"""
import http.client
import json
import sys
import time

import server
from common import AppError
from hue import Bridge


def main():
    try:
        config = server.load_config()
    except server.ConfigError as e:
        print("FAIL  config:", e)
        return 1
    address = server.lan_address(config)
    if not address:
        print("FAIL  This Mac isn't on the devices' network.")
        return 1
    if "--yes" not in sys.argv:
        print("This switches the Hue bulbs and the Wemo plug on and off for about a minute.")
        print("Skip it if something on the plug shouldn't be switched.")
        if input("Run the test now? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Not tested. Nothing was switched.")
            return 0

    def call(path, **body):
        conn = http.client.HTTPConnection(address, config["port"], timeout=90)
        try:
            conn.request("POST" if not path.endswith("state") else "GET", "/api/" + path,
                         json.dumps(body), {"Content-Type": "application/json"})
            response = conn.getresponse()
            data = json.loads(response.read())
        finally:
            conn.close()
        if response.status != 200:
            raise RuntimeError(data["error"])
        return data

    failures = []

    def check(label, ok):       # goes on after a failure, so one run shows them all
        print("ok   " if ok else "FAIL ", label, flush=True)
        if not ok:
            failures.append(label)

    def attempt_part(part):
        try:
            part()
        except (RuntimeError, TypeError, KeyError, StopIteration) as e:
            check("%s: %s" % (part.__name__.replace("_", " "), e or "no answer"), False)

    def weekly_schedule(tab, place, before, **body):
        """Store a schedule that is days away, then delete it."""
        old = {w["id"] for w in before["weekly"]}
        day = (time.localtime().tm_wday + 3) % 7
        after = call(tab + "/weekly", days=[day], time="12:00", **body)["weekly"]
        added = [w["id"] for w in after if w["id"] not in old]
        check("weekly schedule stored on the " + place, len(added) == 1)
        for wid in added:
            after = call(tab + "/weekly/delete", id=wid)["weekly"]
        check("weekly schedule removed", {w["id"] for w in after} == old)

    def test_hue():
        try:
            info = Bridge(config["bridge_ip"], config["username"], config["bridge_port"]).call(
                "GET", "/config")
            print("      Bridge software %s, API %s, clock %s" % tuple(
                info.get(k, "?") for k in ("swversion", "apiversion", "localtime")))
        except AppError as e:
            print("      Bridge details unknown: %s" % e)
        bulbs = call("hue/state")["bulbs"]
        for b in bulbs:
            print("      ID %s  %s  (%s%s)" % (b["id"], b["name"], "on" if b["on"] else "off",
                                              "" if b["reachable"] else ", UNREACHABLE"))
        if any(b["sleep"] or b["fade"] for b in bulbs):
            raise RuntimeError("a fade or sleep timer is running, so the bulbs were left alone")
        usable = [b for b in bulbs if b["reachable"]]
        groups = [(b["id"], [b["id"]], b["name"]) for b in usable]
        if len(usable) == len(bulbs) > 1:
            groups.append(("all", [b["id"] for b in bulbs], "Both together"))
        try:
            for target, ids, label in groups:
                def step(name, path, expected, **body):
                    name = "%s: %s" % (label, name)
                    try:
                        before = call("hue/state")["bulbs"]
                        after = call("hue/" + path, target=target, **body)["bulbs"]
                    except RuntimeError as e:
                        print("      Error: %s" % e)
                        return check(name, False)
                    passed = all(expected(b) for b in after if b["id"] in ids)
                    if not passed:
                        print("      Reported: %s" % json.dumps(after))
                    check(name, passed)
                    if [b for b in before if b["id"] not in ids] != [
                            b for b in after if b["id"] not in ids]:
                        check(name + ", leaving the other bulb alone", False)
                step("on", "power", lambda b: b["on"], on=True)
                for bri in (1, 254):
                    time.sleep(1)
                    step("brightness %d" % bri, "brightness", lambda b: b["bri"] == bri, bri=bri)
                time.sleep(1)
                step("blink", "blink", lambda b: True)
                time.sleep(1.5)
                step("fade out starts", "fade", lambda b: b["fade"] and b["fade"]["direction"] == "out",
                     direction="out")
                time.sleep(3)
                step("fade in starts", "fade", lambda b: b["fade"] and b["fade"]["direction"] == "in",
                     direction="in")
                time.sleep(1)
                for minutes in (10, 20, 30):
                    step("%d min sleep timer" % minutes, "sleep",
                         lambda b: b["sleep"] and b["sleep"]["minutes"] == minutes,
                         minutes=minutes)
                step("sleep timer cancelled", "sleep/cancel", lambda b: not b["sleep"])
                step("off", "power", lambda b: not b["on"], on=False)
                time.sleep(1)
        finally:
            for b in usable:
                call("hue/brightness", target=b["id"], bri=b["bri"])
                if not b["on"]:
                    call("hue/power", target=b["id"], on=False)
            print("      Bulbs put back as they were.")
        def hue_schedule():
            weekly_schedule("hue", "bridge", call("hue/state"), target="all", on=False, bri=1)
        attempt_part(hue_schedule)
        if len(bulbs) < 2:
            print("NOTE  Only one bulb is paired. Open the Hue tab and use \"Search for bulb\".")
        if len(usable) < len(bulbs):
            raise RuntimeError("a bulb is unreachable: switch it on at the wall and test again")

    def test_wemo():
        for _ in range(45):             # finding it by scanning takes a little while
            before = call("wemo/state")
            if before["on"] is not None:
                break
            time.sleep(1)
        else:
            raise RuntimeError(before["error"] or "the plug didn't answer")
        print("      %s  (%s)" % (before["name"], "on" if before["on"] else "off"))
        def plug_switch():
            for on in (not before["on"], before["on"]):
                check("turned %s" % ("on" if on else "off"), call("wemo/power", on=on)["on"] == on)
                time.sleep(2)
                check("  and reports it", call("wemo/state")["on"] == on)

        def plug_timer():
            old = {u["id"] for u in before["upcoming"] if u["kind"] == "timer"}
            timer = next(u for u in call("wemo/timer", minutes=60, on=before["on"])["upcoming"]
                         if u["kind"] == "timer" and u["id"] not in old)
            after = call("wemo/cancel", kind="timer", id=timer["id"])["upcoming"]
            check("countdown timer added and cancelled",
                  {u["id"] for u in after if u["kind"] == "timer"} == old)

        def plug_schedule():
            weekly_schedule("wemo", "plug", before, on=before["on"])

        try:
            attempt_part(plug_switch)
        finally:
            call("wemo/power", on=before["on"])
            print("      Plug put back as it was.")
        attempt_part(plug_timer)
        attempt_part(plug_schedule)

    failed = False
    for name, test in (("Hue", test_hue), ("Wemo", test_wemo)):
        print("\n" + name)
        for attempt in range(20):       # the server may still be starting
            try:
                test()
            except ConnectionError as e:
                if attempt < 19:
                    time.sleep(1)
                    continue
                print("FAIL  The server isn't answering:", e)
                failed = True
            except (RuntimeError, OSError, TypeError, KeyError, http.client.HTTPException) as e:
                print("FAIL ", e)
                failed = True
            break
    failed = failed or bool(failures)
    print("\nReal-device test", "FAILED" if failed else "passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(1)
