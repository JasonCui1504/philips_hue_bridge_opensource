"""Pieces shared by the Hue and Wemo sides."""
import json
import os
import sys
import threading
import time


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=sys.stderr, flush=True)


class AppError(Exception):
    """An error whose message is safe and useful to show on the phone."""

    def __init__(self, message, status=502, code="device_error"):
        super().__init__(message)
        self.status = status
        self.code = code


class Store:
    """Settings and schedules in one JSON file, replaced atomically on save."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
            if not isinstance(self.data, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log("could not read saved data, starting empty: %s" % e)
            self.data = {}
            try:
                os.replace(path, path + ".unreadable")
            except OSError:
                pass

    def section(self, name, defaults):
        """The named part of the data, with any missing keys filled in."""
        with self.lock:
            part = self.data.setdefault(name, {})
            for key, value in defaults.items():
                part.setdefault(key, value)
            return part

    def save(self):
        with self.lock:
            try:
                with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=1)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(self.path + ".tmp", self.path)
            except OSError as e:
                log("could not save: %s" % e)
                raise AppError("The Mac couldn't save that. Is its disk full?", status=500)
