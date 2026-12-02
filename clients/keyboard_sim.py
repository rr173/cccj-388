"""Simulated keyboard client.

Every keyboard keeps its own strictly increasing ``seq``.  Failed submissions
never consume a seq.  The client can also resend an accepted event verbatim to
show idempotent replay.

Usage as a program:

    python -m clients.keyboard_sim --base http://127.0.0.1:8080 \
        --show 1 --keyboard kb-a \
        --script 'press 1 60 100; release 1; sustain on; sustain off' [--replay]
"""

from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List, Optional, Tuple

from clients.http_util import HttpApiError, request_json


class KeyboardSim:
    def __init__(self, base: str, show_id: int, keyboard: str):
        self.base = base.rstrip("/")
        self.show_id = show_id
        self.keyboard = keyboard
        self.seq = 0
        self.accepted: Dict[int, Dict[str, Any]] = {}
        self.rejected: List[Tuple[Dict[str, Any], str]] = []

    def submit_raw(self, kind: str, **params: Any) -> Dict[str, Any]:
        """Submit and raise ``HttpApiError`` on rejection (for tests)."""
        seq = self.seq + 1
        body = {"keyboard": self.keyboard, "seq": seq, "type": kind, **params}
        try:
            response = request_json(
                f"{self.base}/shows/{self.show_id}/events", "POST", body)
        except HttpApiError:
            raise
        self.seq = seq
        self.accepted[seq] = body
        return response

    def submit(self, kind: str, **params: Any) -> Optional[Dict[str, Any]]:
        """Submit the next event.  On success the seq is consumed; on failure
        it is not, and the rejection is recorded."""
        seq = self.seq + 1
        body = {"keyboard": self.keyboard, "seq": seq, "type": kind, **params}
        try:
            response = request_json(
                f"{self.base}/shows/{self.show_id}/events", "POST", body)
        except HttpApiError as err:
            self.rejected.append((body, str(err), err.status))
            return None
        self.seq = seq
        self.accepted[seq] = body
        return response

    def replay(self, seq: int) -> Optional[Dict[str, Any]]:
        """Resend an accepted event verbatim."""
        body = self.accepted[seq]
        try:
            return request_json(
                f"{self.base}/shows/{self.show_id}/events", "POST", body)
        except HttpApiError as err:
            self.rejected.append((body, str(err), err.status))
            return None

    # -- scripted helpers ----------------------------------------------------
    def press(self, key_id: int, pitch: int, velocity: int) -> Optional[Dict[str, Any]]:
        return self.submit("press", key_id=key_id, pitch=pitch, velocity=velocity)

    def release(self, key_id: int) -> Optional[Dict[str, Any]]:
        return self.submit("release", key_id=key_id)

    def sustain(self, down: bool) -> Optional[Dict[str, Any]]:
        return self.submit("sustain", down=down)

    def sostenuto(self, down: bool) -> Optional[Dict[str, Any]]:
        return self.submit("sostenuto", down=down)


def run_script(kb: KeyboardSim, script: str) -> List[Optional[Dict[str, Any]]]:
    """Run ``press <id> <pitch> <vel>; release <id>; sustain on; ...``."""
    results: List[Optional[Dict[str, Any]]] = []
    for raw in script.split(";"):
        parts = raw.strip().split()
        if not parts:
            continue
        verb = parts[0]
        if verb == "press":
            results.append(kb.press(int(parts[1]), int(parts[2]), int(parts[3])))
        elif verb == "release":
            results.append(kb.release(int(parts[1]))
                           )
        elif verb == "sustain":
            results.append(kb.sustain(parts[1] == "on"))
        elif verb == "sostenuto":
            results.append(kb.sostenuto(parts[1] == "on"))
        elif verb == "replay":
            results.append(kb.replay(int(parts[1])))
        else:
            raise ValueError(f"unknown script verb {verb!r}")
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="simulated keyboard")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--show", type=int, required=True)
    parser.add_argument("--keyboard", required=True)
    parser.add_argument("--script", required=True)
    args = parser.parse_args(argv)
    kb = KeyboardSim(args.base, args.show, args.keyboard)
    for result in run_script(kb, args.script):
        print(json.dumps(result if result is not None else
                         {"accepted": False, "rejected": kb.rejected[-1][1]},
                         ensure_ascii=False))
    return 0 if not kb.rejected else 1


if __name__ == "__main__":
    raise SystemExit(main())
