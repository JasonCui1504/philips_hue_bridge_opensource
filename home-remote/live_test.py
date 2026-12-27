#!/usr/bin/env python3
"""Test the real devices through the running server, then put them back.

Waits for real schedules to run, so it takes about 4 minutes. Asks before switching anything, unless run with --yes.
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
        print("This switches the Hue bulbs and the Wemo plug on and off for about 4 minutes.")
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

    def show_clock():
        try:
            info = Bridge(config["bridge_ip"], config["username"], config["bridge_port"]).call(
                "GET", "/config")
            print("      Bridge software %s, API %s, clock %s, UTC %s, zone %s" % tuple(
                info.get(k, "?") for k in (
                    "swversion", "apiversion", "localtime", "UTC", "timezone")))
        except AppError as e:
            print("      Bridge details unknown: %s" % e)

    def test_hue():
        show_clock()
        bulbs = call("hue/state")["bulbs"]
        for b in bulbs:
            print("      ID %s  %s  (%s%s)" % (b["id"], b["name"], "on" if b["on"] else "off",
                                              "" if b["reachable"] else ", UNREACHABLE"))
        if any(b["fade"] for b in bulbs):
            raise RuntimeError("a fade is running, so the bulbs were left alone")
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
                step("off", "power", lambda b: not b["on"], on=False)
                time.sleep(1)
        finally:
            for b in usable:
                call("hue/brightness", target=b["id"], bri=b["bri"])
                if not b["on"]:
                    call("hue/power", target=b["id"], on=False)
            print("      Bulbs put back as they were.")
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

        try:
            attempt_part(plug_switch)
        finally:
            call("wemo/power", on=before["on"])
            print("      Plug put back as it was.")
        attempt_part(plug_timer)

    def test_schedules():
        """Store schedules a minute or two away on each device, and watch them run."""
        bulb = next((b for b in call("hue/state")["bulbs"] if b["reachable"]), None)
        plug = call("wemo/state")
        first = (int(time.time()) // 60 + 2) * 60       # the start of a minute
        runs = []
        if bulb:
            runs.append({"tab": "hue", "name": "bridge", "on": True, "more": {
                "target": bulb["id"], "bri": 254}, "state": lambda: next(
                    b["on"] for b in call("hue/state")["bulbs"] if b["id"] == bulb["id"])})
            call("hue/power", target=bulb["id"], on=False)
        if plug["on"] is not None:
            runs.append({"tab": "wemo", "name": "plug", "on": not plug["on"], "more": {},
                         "state": lambda: call("wemo/state")["on"]})
        try:
            for run in runs:
                run["old"] = {w["id"] for w in call(run["tab"] + "/state")["weekly"]}
                for n, on in enumerate((run["on"], not run["on"])):
                    at = time.localtime(first + 60 * n)
                    more = {k: v for k, v in run["more"].items() if on or k != "bri"}
                    if run["tab"] == "hue":
                        more.setdefault("bri", 1)
                    label = "schedule %d of 2 stored on the %s" % (n + 1, run["name"])
                    try:
                        listed = call(run["tab"] + "/weekly", days=[at.tm_wday],
                                      time=time.strftime("%H:%M", at), on=on, **more)["weekly"]
                        check(label, len({w["id"] for w in listed} - run["old"]) == n + 1)
                    except RuntimeError as e:
                        print("      Error: %s" % e)
                        check(label, False)
            show_clock()
            if time.time() > first - 2:
                print("      Storing them took too long, so the first may not run.")
            print("      Waiting for them to run, about 2 minutes...", flush=True)
            for n in (0, 1):
                start, waiting = first + 60 * n, list(runs)
                time.sleep(max(0, start - 3 - time.time()))
                for run in list(waiting):
                    if run["state"]() == (run["on"] if n == 0 else not run["on"]):
                        print("      The %s was already switched before its time." % run["name"])
                        check("the %s ran schedule %d of 2" % (run["name"], n + 1), False)
                        waiting.remove(run)
                while waiting and time.time() < start + 50:
                    for run in list(waiting):
                        if run["state"]() == (run["on"] if n == 0 else not run["on"]):
                            check("the %s ran schedule %d of 2, %+d s" % (
                                run["name"], n + 1, time.time() - start), True)
                            waiting.remove(run)
                    time.sleep(1)
                for run in waiting:
                    check("the %s ran schedule %d of 2" % (run["name"], n + 1), False)
                    if n == 0:      # so that the second can still be seen to work
                        call(run["tab"] + "/power", on=run["on"], **(
                            {"target": bulb["id"]} if run["tab"] == "hue" else {}))
        finally:
            for run in runs:
                try:
                    listed = call(run["tab"] + "/state")["weekly"]
                    for wid in {w["id"] for w in listed} - run.get("old", {w["id"] for w in listed}):
                        listed = call(run["tab"] + "/weekly/delete", id=wid)["weekly"]
                    check("test schedules removed from the " + run["name"],
                          {w["id"] for w in listed} <= run.get("old", set()))
                    if run["tab"] == "wemo":
                        call("wemo/power", on=plug["on"])
                    else:
                        call("hue/brightness", target=bulb["id"], bri=bulb["bri"])
                        if not bulb["on"]:
                            call("hue/power", target=bulb["id"], on=False)
                except RuntimeError as e:
                    print("      Error: %s" % e)
                    check("test schedules removed from the " + run["name"], False)

    failed = False
    for name, test in (("Hue", test_hue), ("Wemo", test_wemo),
                       ("Weekly schedules", test_schedules)):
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
