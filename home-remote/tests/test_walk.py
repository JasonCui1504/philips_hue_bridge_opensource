"""Tests of walk_test.py with the real Bluetooth library and simulated pads.

Skipped unless the packages in requirements-walk.txt are installed:
    .venv/bin/python -m unittest tests.test_walk
"""
import asyncio
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import bleak
    import walk_test
    import walkingpad_controller as library
    from bleak.backends.device import BLEDevice
except ImportError:
    raise unittest.SkipTest("the packages in requirements-walk.txt are not installed")

FULL = "0000%s-0000-1000-8000-00805f9b34fb"


class Services(list):
    def get_service(self, uuid):
        return next((s for s in self if s.uuid == uuid), None)

    def get_characteristic(self, uuid):
        return next((c for s in self for c in s.characteristics if c.uuid == uuid), None)


class FakePad(bleak.BleakClient):
    """Answers status questions and remembers everything written to it."""

    def __init__(self, kind):
        self.sent, self.handlers, self.up = [], {}, True
        service, chars = {"wilink": ("fe00", ("fe01", "fe02")),
                          "ftms": ("1826", ("2acd", "2ada", "2ad9", "2ad4"))}[kind]
        self.table = Services([types.SimpleNamespace(
            uuid=FULL % service, description="", characteristics=[types.SimpleNamespace(
                uuid=FULL % c, handle=n, properties=[], description="", descriptors=[])
                for n, c in enumerate(chars)])])

    services = property(lambda self: self.table)
    is_connected = property(lambda self: self.up)

    async def start_notify(self, char, handler, **_):
        uuid = getattr(char, "uuid", char)
        self.handlers[uuid] = handler
        if uuid == FULL % "2acd":       # 0 km/h
            handler(0, bytearray([0, 0, 0, 0]))

    async def read_gatt_char(self, char, **_):
        raise bleak.exc.BleakError("nothing to read")

    async def disconnect(self):
        self.up = False


async def fake_write(self, char, data, response=None):
    self.sent.append(bytes(data))
    if data[0] == 0xF7:     # state 0, 0 km/h, 65 s, 120 m, 150 steps
        self.handlers[FULL % "fe01"](0, bytearray(
            [248, 162, 0, 0, 1, 0, 0, 65, 0, 0, 12, 0, 0, 150, 0, 0, 0, 0, 0, 253]))
    else:
        self.handlers[FULL % "2ad9"](0, bytearray([0x80, data[0], 1]))


class WalkTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.saved = os.path.join(folder.name, "walk.json")
        for patch in (mock.patch.object(bleak.BleakClient, "write_gatt_char", fake_write),
                      mock.patch.object(walk_test, "SAVED_PATH", self.saved),
                      mock.patch.object(walk_test, "STATUS_SECONDS", 1)):
            patch.start()
            self.addCleanup(patch.stop)
        walk_test.block_other_writes()

    def connections(self, kind):
        self.pads = []

        async def connect(*_, **__):
            self.pads.append(FakePad(kind))
            return self.pads[-1]
        stack = contextlib.ExitStack()
        for module in ("controller", "ftms", "_wilink_transport"):
            stack.enter_context(mock.patch(
                "walkingpad_controller.%s.establish_connection" % module, connect))
        return stack

    def run_test(self, kind, name, answers=("1",), args=()):
        async def discover(*_, **__):
            return {"A": (BLEDevice("ID-1", name, None), types.SimpleNamespace(
                        local_name=name, rssi=-50, service_uuids=[])),
                    "B": (BLEDevice("ID-2", None, None), types.SimpleNamespace(
                        local_name=None, rssi=-40, service_uuids=[]))}
        out = io.StringIO()
        with self.connections(kind), contextlib.redirect_stdout(out), \
                mock.patch.object(bleak.BleakScanner, "discover", discover), \
                mock.patch("builtins.input", side_effect=answers):
            code = asyncio.run(walk_test.run(list(args)))
        return code, out.getvalue()

    def test_wilink_pad(self):
        code, out = self.run_test("wilink", "WalkingPad")
        self.assertEqual(code, 0, out)
        self.assertIn("time 1:05, distance 120 m, steps 150", out)
        self.assertEqual({d for p in self.pads for d in p.sent}, {bytes.fromhex("f7a20000a2fd")})
        self.assertFalse(any(p.up for p in self.pads))
        # The second time it is found by its identifier, without a question.
        self.assertEqual(self.run_test("wilink", "WalkingPad", answers=())[0], 0)

    def test_ftms_pad(self):
        code, out = self.run_test("ftms", "KS-HD-C2")
        self.assertEqual(code, 0, out)
        self.assertIn("ftms protocol", out)
        self.assertEqual({d for p in self.pads for d in p.sent}, {b"\x00"})

    def test_unknown_names_are_listed_and_quitting_connects_to_nothing(self):
        code, out = self.run_test("wilink", "Headphones", answers=("7", ""))
        self.assertEqual((code, self.pads), (1, []))
        self.assertIn("Nothing looks like a WalkingPad", out)
        self.assertFalse(os.path.exists(self.saved))

    def test_commands_never_reach_the_pad(self):
        async def attempt(name):
            pad = library.WalkingPadController(BLEDevice("ID-1", name, None))
            await pad.connect()
            connected = [list(p.sent) for p in self.pads]
            self.assertFalse(await pad.start())
            self.assertFalse(await pad.set_speed(2))
            await pad.switch_mode(library.OperatingMode.MANUAL)
            self.assertEqual([p.sent for p in self.pads], connected)
        for kind, name in (("wilink", "WalkingPad"), ("ftms", "KS-HD-C2")):
            with self.subTest(kind), self.connections(kind), self.assertLogs(level="WARNING"):
                asyncio.run(attempt(name))


if __name__ == "__main__":
    unittest.main()
