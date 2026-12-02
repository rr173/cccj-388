"""Local HTTP control backend.

Run:  python -m slotsynth.server --db <path> --host 127.0.0.1 --port 8080

The server is intentionally thin: request routing and JSON encoding only.  All
ordering and state lives in ``Store`` behind a single lock.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .store import ApiError, MAX_BODY, Store


SHOW_RE = re.compile(r"^/shows/(\d+)(?:/(events|state|commands|generations|swap|"
                     r"synth/commands|synth/ack))?$")


class Handler(BaseHTTPRequestHandler):
    server_version = "SlotSynth/1.0"
    store: Store  # injected by make_server

    # -- plumbing ------------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", True):
            return
        sys.stderr.write("slotsynth: " + (fmt % args) + "\n")

    def _send(self, status: int, payload: Any, headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Any:
        length = self.headers.get("Content-Length")
        if length is None:
            raise ApiError(411, "E_LENGTH_REQUIRED", "Content-Length is required")
        try:
            n = int(length)
        except ValueError:
            raise ApiError(400, "E_VALIDATION", "invalid Content-Length")
        if n <= 0 or n > MAX_BODY:
            raise ApiError(400, "E_VALIDATION", "body must be 1..1 MiB")
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "E_VALIDATION", "body must be valid JSON")

    def _int_query(self, q: Dict[str, str], name: str, default: Optional[int],
                   minimum: int = 0) -> int:
        if name not in q:
            if default is None:
                raise ApiError(400, "E_VALIDATION", f"query parameter {name!r} is required")
            return default
        try:
            value = int(q[name])
        except ValueError:
            raise ApiError(400, "E_VALIDATION", f"query parameter {name!r} must be an integer")
        if value < minimum:
            raise ApiError(400, "E_VALIDATION", f"query parameter {name!r} must be >= {minimum}")
        return value

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path == "/health":
            if method != "GET":
                raise ApiError(405, "E_METHOD", "health is GET only")
            self._send(200, {"ok": True})
            return
        match = SHOW_RE.match(path)
        if match is None:
            raise ApiError(404, "E_NOT_FOUND", f"unknown path {path}")
        show_id = int(match.group(1))
        tail = match.group(2) or ""

        if tail == "":
            raise ApiError(405, "E_METHOD", "use POST /shows to create a show")
        if method == "GET":
            if tail == "state":
                self._send(200, self.store.get_state(show_id))
                return
            if tail == "events":
                after = self._int_query(query, "after", 0)
                limit = self._int_query(query, "limit", 100, 1)
                if limit > 500:
                    raise ApiError(400, "E_VALIDATION", "limit must be <= 500")
                self._send(200, self.store.list_events(show_id, after, limit))
                return
            if tail == "commands":
                generation = self._int_query(query, "generation", None, 1)
                after = self._int_query(query, "after", 0)
                self._send(200, self.store.list_commands(show_id, generation, after))
                return
            if tail == "generations":
                self._send(200, self.store.list_generations(show_id))
                return
            if tail == "synth/commands":
                synth_id = query.get("synth_id")
                if not synth_id:
                    raise ApiError(400, "E_VALIDATION", "synth_id is required")
                generation = self._int_query(query, "generation", None, 1)
                self._send(200, self.store.synth_pull(show_id, synth_id, generation))
                return
            raise ApiError(405, "E_METHOD", f"GET {path} is not supported")

        if method == "POST":
            if tail == "events":
                text, replayed = self.store.submit_event(show_id, self._read_json())
                self._send(200, json.loads(text),
                           {"Idempotent-Replayed": "true" if replayed else "false"})
                return
            if tail == "swap":
                self._send(200, self.store.swap(show_id, self._read_json()))
                return
            if tail == "synth/ack":
                synth_id = query.get("synth_id")
                if not synth_id:
                    raise ApiError(400, "E_VALIDATION", "synth_id is required")
                self._send(200, self.store.synth_ack(show_id, synth_id, self._read_json()))
                return
            raise ApiError(405, "E_METHOD", f"POST {path} is not supported")
        raise ApiError(405, "E_METHOD", f"{method} {path} is not supported")

    # -- verbs ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def _handle(self, method: str) -> None:
        try:
            if method == "POST" and urlparse(self.path).path.rstrip("/") == "/shows":
                self._send(201, self.store.create_show(self._read_json()))
                return
            self._dispatch(method)
        except ApiError as err:
            self._send(err.status, err.payload())
        except Exception as err:  # pragma: no cover - defensive
            self._send(500, {"accepted": False,
                             "error": {"code": "E_INTERNAL", "message": str(err)}})


def make_server(db_path: str, host: str = "127.0.0.1", port: int = 0,
                quiet: bool = True) -> ThreadingHTTPServer:
    store = Store(db_path)
    handler = type("BoundHandler", (Handler,), {"store": store})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    server.quiet = quiet  # type: ignore[attr-defined]
    server.store = store  # type: ignore[attr-defined]
    return server


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="fixed-slot synth control backend")
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--verbose", action="store_true", help="log requests")
    args = parser.parse_args(argv)
    server = make_server(args.db, args.host, args.port, quiet=not args.verbose)
    host, port = server.server_address[:2]
    print(f"listening on http://{host}:{port} (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        server.store.close()  # type: ignore[attr-defined]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
