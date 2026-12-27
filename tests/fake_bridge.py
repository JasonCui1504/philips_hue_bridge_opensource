"""A small stand-in for a v1 Hue Bridge with one white lamp."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER = "test-user"


class FakeBridge(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port=0):
        super().__init__(("127.0.0.1", port), FakeHandler)
        self.state = {"on": True, "bri": 200, "alert": "none", "reachable": True}
        self.schedules = {}
        self.next_id = 1
        self.writes = []        # (method, path, body)
        self.fail = None        # (method, path prefix) to refuse
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def error(self, kind, text):
        self.reply([{"error": {"type": kind, "address": "/", "description": text}}])

    def handle_any(self):
        b = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        _, _, user, path = self.path.split("/", 3)
        if user != USER:
            return self.error(1, "unauthorized user")
        if self.command != "GET":
            b.writes.append((self.command, path, body))
        if b.fail and self.command == b.fail[0] and path.startswith(b.fail[1]):
            return self.error(901, "Internal error, 503")
        if (self.command, path) == ("GET", "lights/1"):
            return self.reply({"name": "Lux Lamp 1", "state": b.state})
        if (self.command, path) == ("PUT", "lights/1/state"):
            if not body.get("on", b.state["on"]) and "bri" in body:
                return self.error(201, "parameter, bri, is not modifiable. Device is set to off.")
            b.state.update({k: v for k, v in body.items() if k != "transitiontime"})
            return self.reply([{"success": {k: v}} for k, v in body.items()])
        if (self.command, path) == ("GET", "schedules"):
            return self.reply(b.schedules)
        if (self.command, path) == ("POST", "schedules"):
            if len(body["name"]) > 32 or len(body["description"]) > 64:
                return self.error(7, "invalid value")
            sid = str(b.next_id)
            b.next_id += 1
            b.schedules[sid] = dict(body, status="enabled")
            return self.reply([{"success": {"id": sid}}])
        if self.command == "DELETE" and path.startswith("schedules/"):
            if b.schedules.pop(path.split("/")[1], None) is None:
                return self.error(3, "resource not available")
            return self.reply([{"success": "deleted"}])
        self.error(3, "resource not available")

    do_GET = do_PUT = do_POST = do_DELETE = handle_any
