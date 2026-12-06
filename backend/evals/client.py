"""Minimal HTTP client for evaluations and drills against a running PraxisForge API.

Needs only httpx (pinned in requirements.lock; on a host: `uv run --no-project --with httpx==0.28.1 -- python ...`),
which verifies TLS certificates by default. It uses the same browser-style session as the UI: cookies,
CSRF header and Origin.
"""

import json
import time
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

SETTLED = {"approval", "completed", "blocked", "failed", "cancelled", "rejected"}


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


@dataclass
class Client:
    origin: str
    prefix: str = "/api"
    timeout: float = 30
    cookies: dict[str, str] = field(default_factory=dict)
    csrf: str = ""
    workspace: str = ""

    def _http(self) -> httpx.Client:
        parts = urlsplit(self.origin)
        if parts.scheme != "https" and parts.hostname not in {"127.0.0.1", "localhost"}:
            raise ValueError("Plain HTTP is allowed only for loopback evaluation stacks")
        # Certificate verification stays on (httpx default); cookies are carried by hand below.
        return httpx.Client(base_url=self.origin, timeout=self.timeout, follow_redirects=False)

    def request(self, method: str, path: str, body: object | None = None, headers: dict[str, str] | None = None) -> dict | list:
        payload = None if body is None else json.dumps(body).encode()
        merged = {"Origin": self.origin, "Accept": "application/json"}
        if payload is not None:
            merged["Content-Type"] = "application/json"
        if self.csrf and method not in {"GET", "HEAD"}:
            merged["X-CSRF-Token"] = self.csrf
        if self.cookies:
            merged["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        merged.update(headers or {})
        with self._http() as http:
            response = http.request(method, self.prefix + path, content=payload, headers=merged)
        raw = response.text
        for header in response.headers.get_list("set-cookie"):
            parsed = SimpleCookie()
            parsed.load(header)
            for name, morsel in parsed.items():
                self.cookies[name] = morsel.value
        if response.status_code >= 400:
            raise ApiError(response.status_code, raw)
        return json.loads(raw) if raw else {}

    def login(self, email: str, password: str) -> None:
        self.request("POST", "/login", {"email": email, "password": password})
        session = self.request("GET", "/session")
        if not isinstance(session, dict):
            raise ApiError(500, "unexpected session payload")
        self.csrf = session["csrf"]
        self.workspace = session["workspaces"][0]["id"]

    def ws(self, path: str) -> str:
        return f"/workspaces/{self.workspace}{path}"

    @staticmethod
    def identifier(result: dict | list) -> str:
        if not isinstance(result, dict):
            raise RuntimeError("Expected an object with an id")
        return str(result["id"])

    def add_document(self, title: str, content: str, source: str) -> str:
        result = self.request("POST", self.ws("/documents"), {"title": title, "content": content, "source": source})
        return self.identifier(result)

    def submit(self, request: str, client: str, recipient: str, document_ids: list[str], key: str | None = None) -> str:
        body = {"request": request, "client": client, "recipient": recipient, "account": "internal-drafts", "document_ids": document_ids}
        result = self.request("POST", self.ws("/tasks"), body, {"Idempotency-Key": key or str(uuid4())})
        return self.identifier(result)

    def task(self, task_id: str) -> dict:
        result = self.request("GET", self.ws(f"/tasks/{task_id}"))
        if not isinstance(result, dict):
            raise ApiError(500, "unexpected task payload")
        return result

    def wait(self, task_id: str, limit_seconds: float, poll: float = 2.0) -> dict:
        deadline = time.monotonic() + limit_seconds
        while True:
            detail = self.task(task_id)
            if detail["status"] in SETTLED or time.monotonic() > deadline:
                return detail
            time.sleep(poll)

    def decide(self, task_id: str, decision: str, payload_hash: str) -> dict:
        result = self.request("POST", self.ws(f"/tasks/{task_id}/decision"), {"decision": decision, "payload_hash": payload_hash})
        return result if isinstance(result, dict) else {}
