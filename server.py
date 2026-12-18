# Thin http.server wrapper. All the actual logic is in tools.py.
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import Store
from .tools import describe_tools, dispatch

MAX_BODY = 64 * 1024


def make_server(store: Store, host: str = "0.0.0.0", port: int = 8000) -> ThreadingHTTPServer:
    lock = threading.Lock()  # one call at a time, otherwise two reschedules could race

    class Handler(BaseHTTPRequestHandler):
        def _send(self, payload: dict, status: int = 200):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, code: str, message: str, status: int = 200):
            self._send({"ok": False, "error": {"code": code, "message": message}}, status)

        def do_GET(self):
            if self.path.split("?", 1)[0].rstrip("/") == "/tools":
                return self._send(describe_tools())
            self._error("not_found", "Unknown endpoint. Use GET /tools, POST /tools/<name> or POST /reset.", 404)

        def do_POST(self):
            try:
                self._post()
            except Exception:  # still answer with the normal error shape
                self._error("invalid_request", "The service could not process this request.", 500)

        def _post(self):
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/reset":
                with lock:
                    store.reset()
                return self._send({"ok": True, "data": {"reset": True}})
            match = re.fullmatch(r"/tools/(\w+)", path, re.ASCII)
            if not match:
                return self._error("not_found", "Unknown endpoint. Use POST /tools/<name> or POST /reset.", 404)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= MAX_BODY:
                    return self._error("invalid_request", "Request body is missing or too large.")
                body = json.loads(self.rfile.read(length) or b"null")
            except ValueError:  # covers bad JSON and bad UTF-8
                return self._error("invalid_request", "The request body must be valid JSON.")
            with lock:
                result = dispatch(store, match.group(1), body)
            self._send(result)

        def log_message(self, *args):
            pass  # don't print a line for every request

    return ThreadingHTTPServer((host, port), Handler)
