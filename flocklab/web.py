"""HTTP plumbing shared by the work-order and device processes."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlparse


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class JsonHTTPHandler(BaseHTTPRequestHandler):
    server_version = "FlockLab/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep subprocess logs concise; the demo captures stderr anyway.
        print(f"[{self.server.role}] {self.address_string()} {fmt % args}", flush=True)

    def send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ApiError(400, "BAD_JSON", f"invalid JSON: {exc}") from exc

    def parsed(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urlparse(self.path)
        return parsed.path, parse_qs(parsed.query)

    def q(self, query: dict[str, list[str]], name: str, default: str | None = None) -> str | None:
        values = query.get(name)
        return values[0] if values else default

    def qint(self, query: dict[str, list[str]], name: str, default: int) -> int:
        value = self.q(query, name)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError as exc:
            raise ApiError(400, "BAD_QUERY", f"query {name} must be integer") from exc

    def handle_one_request(self) -> None:  # pragma: no cover - base behavior
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            pass
