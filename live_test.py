#!/usr/bin/env python3
"""Exercise every feature on the real lamp, through the running server.

Takes about 20 seconds and puts the lamp back as it was. Fades are started and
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

    def check(label, ok):
        print("ok   " if ok else "FAIL ", label, flush=True)
        if not ok:
            raise RuntimeError("the bridge didn't report the expected state")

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

    print("ok    Bridge answered: %s is %s" % (before["name"], "on" if before["on"] else "off"))
    if not before["reachable"]:
        print("FAIL  The bridge can't reach the lamp. Is it switched on at the wall?")
        return 1
    if before["sleep"] or before["fade"]:
        print("SKIP  A fade or sleep timer is running, so the lamp was left alone.")
        return 1

    failed = False
    try:
        check("On", call("/api/power", {"on": True})["on"])
        time.sleep(1)
        for bri in (1, 127, 254):
            check("Brightness %d" % bri, call("/api/brightness", {"bri": bri})["bri"] == bri)
            time.sleep(1.5)
        call("/api/blink", {})
        check("Blink accepted", True)
        time.sleep(2)
        fade = call("/api/fade", {"direction": "out"})["fade"]
        check("30 s fade out started", fade and fade["direction"] == "out")
        time.sleep(4)
        fade = call("/api/fade", {"direction": "in"})["fade"]
        check("30 s fade in started", fade and fade["direction"] == "in")
        time.sleep(3)
        for minutes in (10, 20, 30):
            sleep = call("/api/sleep", {"minutes": minutes})["sleep"]
            check("%d min sleep timer stored on the bridge" % minutes,
                  sleep and sleep["minutes"] == minutes and len(timers()) == 1)
        state = call("/api/sleep/cancel", {})
        check("Sleep timer cancelled", not state["sleep"] and not timers())
        check("Off", not call("/api/power", {"on": False})["on"])
        time.sleep(1)
    except (RuntimeError, server.AppError, OSError) as e:
        print("FAIL ", e)
        failed = True
    finally:
        try:
            call("/api/brightness", {"bri": before["bri"]})
            if not before["on"]:
                call("/api/power", {"on": False})
            print("      Lamp put back as it was.")
        except (RuntimeError, OSError) as e:
            print("FAIL  Couldn't put the lamp back:", e)
            failed = True
    print("\nLive test", "FAILED" if failed else "passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
