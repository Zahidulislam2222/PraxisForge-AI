"""GCP Cloud Run wrapper for the deterministic receipt check (Phase 4 P4-10, Phase 7 D11).

Standard library only. Serves the same receipt_check.py the core and the AWS Lambda run:
POST / with {"artifact": {...}, "payload_hash": "..."} returns the check result; GET /healthz.
Cloud Run admits only callers with an identity token (the service is not public), so this
process adds no authentication of its own. Synthetic fixtures only.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import receipt_check

MAX_EVENT_BYTES = int(os.environ["VALIDATOR_MAX_EVENT_BYTES"])


class Handler(BaseHTTPRequestHandler):
    server_version = "receipt-validator"
    sys_version = ""

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._send(200, {"ok": True}) if self.path == "/healthz" else self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        if self.path != "/" or not 0 < length <= MAX_EVENT_BYTES:
            self._send(413 if length > MAX_EVENT_BYTES else 400, {"error": "a JSON body under the size limit is required"})
            return
        try:
            event = json.loads(self.rfile.read(length))
        except ValueError:
            self._send(400, {"error": "body is not JSON"})
            return
        self._send(200, receipt_check.handler(event))

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - BaseHTTPRequestHandler's signature
        # Request line and status only: never the body.
        print(json.dumps({"event": "request", "line": self.requestline[:80], "status": args[1] if len(args) > 1 else None}), flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer((os.environ["VALIDATOR_HOST"], int(os.environ["PORT"])), Handler).serve_forever()
