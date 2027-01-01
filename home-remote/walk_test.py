#!/usr/bin/env python3
"""Find the WalkingPad over Bluetooth, connect to it and print its status.

It never moves the belt: every Bluetooth write except the few harmless ones in
ALLOWED_WRITES is refused before it leaves the Mac. Run by "Test WalkingPad.command".
Use --scan to choose the pad again, and --debug to print the Bluetooth details.
"""
import asyncio
import logging
import os
import sys

import bleak
from bleak.exc import BleakError
from walkingpad_controller import ProtocolType, WalkingPadController
from walkingpad_controller.const import (
    BeltState, FTMS_CONTROL_POINT_UUID, FTMS_NAME_PREFIXES, FTMS_SERVICE_UUID,
    KINGSMITH_VENDOR_PREAMBLE_PAYLOAD, KINGSMITH_VENDOR_PREAMBLE_UUID,
    WILINK_COMMAND_CHAR_UUID, WILINK_SERVICE_UUID)

from common import AppError, Store

# macOS hides the pad's address, so this holds an identifier valid on this Mac only.
SAVED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "walk.json")
SCAN_SECONDS = 10
CONNECT_SECONDS = 90
STATUS_SECONDS = 10
MPH = 0.621371
PAD_NAMES = ("WALKINGPAD", "KINGSMITH", "KS-") + FTMS_NAME_PREFIXES
PAD_SERVICES = {FTMS_SERVICE_UUID, WILINK_SERVICE_UUID}
ALLOWED_WRITES = {
    (WILINK_COMMAND_CHAR_UUID, bytes.fromhex("f7a20000a2fd")),      # "send your status"
    (FTMS_CONTROL_POINT_UUID, b"\x00"),     # "request control", part of connecting
    (KINGSMITH_VENDOR_PREAMBLE_UUID, KINGSMITH_VENDOR_PREAMBLE_PAYLOAD),    # goes before it
}


def block_other_writes():
    """Make every Bluetooth connection refuse writes that aren't in ALLOWED_WRITES."""
    write = bleak.BleakClient.write_gatt_char

    async def guarded(self, char, data, response=None):
        uuid = str(getattr(char, "uuid", char)).lower()
        if (uuid, bytes(data)) not in ALLOWED_WRITES:
            raise BleakError("refused to send %s to the pad" % bytes(data).hex())
        return await write(self, char, data, response)

    bleak.BleakClient.write_gatt_char = guarded


def looks_like_pad(name, services):
    return (name or "").upper().startswith(PAD_NAMES) or bool(
        PAD_SERVICES & {s.lower() for s in services})


async def find_pad(saved_id):
    """The saved pad, or the one the user picks, or None."""
    print("Looking for the WalkingPad for %d seconds..." % SCAN_SECONDS, flush=True)
    found = (await bleak.BleakScanner.discover(SCAN_SECONDS, return_adv=True)).values()
    found = [(device, adv.local_name or device.name, adv) for device, adv in found]
    for device, name, _ in found:
        if device.address == saved_id:
            print("Found the saved pad: %s" % (name or "no name"))
            return device, name
    if saved_id:
        print("The saved pad didn't answer.")
    found.sort(key=lambda f: -f[2].rssi)        # nearest first
    pads = [f for f in found if looks_like_pad(f[1], f[2].service_uuids)]
    if not pads:
        pads = [f for f in found if f[1]]
        print("Nothing looks like a WalkingPad. " + (
            "These devices are nearby:" if pads else "No named devices are nearby."))
    for n, (device, name, adv) in enumerate(pads, 1):
        print("  %d. %s  (signal %d dBm, %s)" % (n, name or "no name", adv.rssi, device.address))
    while pads:
        answer = input("Number of your WalkingPad (press Return to quit): ").strip()
        if not answer:
            break
        if answer.isdecimal() and 1 <= int(answer) <= len(pads):
            return pads[int(answer) - 1][:2]
    return None


def describe(status):
    try:
        belt = BeltState(status.belt_state).name.lower()
    except ValueError:
        belt = "unknown"
    return "belt %s, %.1f km/h (%.1f mph), time %d:%02d, distance %d m, steps %d" % (
        belt, status.speed, status.speed * MPH, *divmod(status.duration, 60),
        status.distance, status.steps)


async def show_status(pad, latest):
    """Print what the pad adds to latest, once a second. Returns whether it reported anything."""
    reported = False
    for _ in range(STATUS_SECONDS):
        if not pad.connected:
            print("FAIL  The connection dropped.")
            return False
        # Only this protocol is asked. For others the library would repeat old data.
        if pad.protocol == ProtocolType.WILINK:
            await pad.update_state()
        await asyncio.sleep(1)
        if latest:
            reported = True
            print("      " + describe(latest[-1]), flush=True)
            latest.clear()
    return reported


async def run(args):
    store = Store(SAVED_PATH)
    saved = store.section("pad", {"id": None})
    found = await find_pad(None if "--scan" in args else saved["id"])
    if not found:
        print("FAIL  No WalkingPad. Check that it's switched on and near the Mac, and close the")
        print("      KS Fit app on every phone: the pad accepts only one connection.")
        return 1
    device, name = found
    pad = WalkingPadController(device, name)
    latest = []
    pad.register_status_callback(latest.append)     # some pads report only while connecting
    print("Connecting...", flush=True)
    try:
        await asyncio.wait_for(pad.connect(), CONNECT_SECONDS)
        print("ok    connected, using the %s protocol" % pad.protocol.value)
        saved.update(id=device.address, name=name, protocol=pad.protocol.value)
        store.save()
        print("ok    identifier saved in walk.json: %s" % device.address)
        print("      Speed range %.1f-%.1f km/h, step %.2f, firmware %s, can be controlled: %s" % (
            pad.min_speed, pad.max_speed, pad.speed_increment, pad.firmware_version or "unknown",
            {True: "yes", False: "no"}.get(pad.supports_remote_control, "unknown")))
        reported = await show_status(pad, latest)
    finally:
        await pad.disconnect()
    print("ok    status received" if reported else "FAIL  The pad sent no status.")
    return 0 if reported else 1


def main():
    logging.basicConfig(level=logging.DEBUG if "--debug" in sys.argv else logging.ERROR)
    block_other_writes()
    print("This only reads the WalkingPad's status. It can't move the belt.")
    try:
        result = asyncio.run(run(sys.argv[1:]))
    except asyncio.TimeoutError:
        print("FAIL  The pad didn't answer in time. Switch it off and on, then try again.")
        result = 1
    except (BleakError, AppError, RuntimeError, OSError) as e:
        print("FAIL  %s" % (e or type(e).__name__))
        print("      If this is about permission, open System Settings > Privacy & Security >")
        print("      Bluetooth, turn on Terminal, and run this again.")
        result = 1
    print("\nWalkingPad test", "FAILED" if result else "passed")
    return result


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(1)
