"""Tiny stdlib JSON-over-HTTP helper used by both simulators."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional


class ClientError(Exception):
    """A simulator-side invariant violation (not an HTTP-level error)."""


def request_json(url: str, method: str = "GET",
                 body: Optional[Any] = None) -> Dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"error": {"code": "E_HTTP", "message": raw}}
        raise HttpApiError(err.code, payload) from None


class HttpApiError(Exception):
    def __init__(self, status: int, payload: Dict[str, Any]):
        self.status = status
        self.payload = payload
        err = payload.get("error", {}) if isinstance(payload, dict) else {}
        super().__init__(f"HTTP {status} {err.get('code', '')}: "
                         f"{err.get('message', payload)}")
