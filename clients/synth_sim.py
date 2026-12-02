"""Simulated synth client.

The synth pulls commands from the controller, applies them locally into its own
slot table, and acknowledges the confirmed contiguous prefix.  It never makes
audio; it only reports what it believes each slot is playing.

Usage as a program:

    python -m clients.synth_sim --base http://127.0.0.1:8080 \
        --show 1 --synth-id synth-a --generation 1 [--once] [--poll 0.05]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from clients.http_util import ClientError, request_json


class SynthSim:
    def __init__(self, base: str, show_id: int, synth_id: str, generation: int):
        self.base = base.rstrip("/")
        self.show_id = show_id
        self.synth_id = synth_id
        self.generation = generation
        self.slots: Dict[int, Optional[Dict[str, Any]]] = {}
        self.applied: List[int] = []
        self.last_confirmed = 0
        self.issued = 0

    # -- HTTP ----------------------------------------------------------------
    def pull(self) -> Dict[str, Any]:
        q = f"synth_id={self.synth_id}&generation={self.generation}"
        return request_json(
            f"{self.base}/shows/{self.show_id}/synth/commands?{q}")

    def ack(self, through: int) -> Dict[str, Any]:
        q = f"synth_id={self.synth_id}"
        return request_json(
            f"{self.base}/shows/{self.show_id}/synth/ack?{q}", method="POST",
            body={"generation": self.generation, "through": through})

    # -- application ---------------------------------------------------------
    def apply(self, command: Dict[str, Any]) -> None:
        if command["generation"] != self.generation:
            raise ClientError(
                f"command generation {command['generation']} != binding "
                f"{self.generation}")
        number = command["number"]
        if number <= self.last_confirmed:
            # Already applied; the pull only returns the unconfirmed tail,
            # but a redundant command is a no-op here.
            return
        if number != self.last_confirmed + 1:
            raise ClientError(f"out-of-order command {number} after "
                              f"{self.last_confirmed}")
        if command["kind"] == "start":
            self.slots[command["slot"]] = {
                "keyboard": command["keyboard"],
                "key_id": command["key_id"],
                "pitch": command["pitch"],
                "velocity": command["velocity"],
            }
        elif command["kind"] == "stop":
            current = self.slots.get(command["slot"])
            if current is None:
                raise ClientError(
                    f"stop of silent slot {command['slot']} (command {number})")
            # A stop must name the owner currently in the slot.
            if (current["keyboard"], current["key_id"]) != (
                    command["keyboard"], command["key_id"]):
                raise ClientError(
                    f"stop {command['slot']} names {command['keyboard']}/"
                    f"{command['key_id']} but slot plays "
                    f"{current['keyboard']}/{current['key_id']}")
            self.slots[command["slot"]] = None
        else:
            raise ClientError(f"unknown command kind {command['kind']!r}")
        self.applied.append(number)
        self.last_confirmed = number

    def poll_once(self) -> int:
        """Pull, apply everything, acknowledge.  Returns commands applied."""
        rep = self.pull()
        self.issued = rep["issued"]
        n = 0
        for command in rep["commands"]:
            self.apply(command)
            n += 1
        if self.last_confirmed:
            self.ack(self.last_confirmed)
        return n

    def drain(self, max_polls: int = 20) -> int:
        """Apply everything currently available and acknowledge it."""
        total = 0
        for _ in range(max_polls):
            got = self.poll_once()
            total += got
            if got == 0:
                break
        return total

    def sounding(self) -> Dict[int, Dict[str, Any]]:
        return {sid: v for sid, v in self.slots.items() if v is not None}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="simulated synth")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--show", type=int, required=True)
    parser.add_argument("--synth-id", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--poll", type=float, default=0.1)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    sim = SynthSim(args.base, args.show, args.synth_id, args.generation)
    try:
        while True:
            n = sim.poll_once()
            print(json.dumps({"applied": n, "confirmed": sim.last_confirmed,
                              "issued": sim.issued,
                              "slots": sim.slots}, ensure_ascii=False))
            if args.once:
                return 0
            time.sleep(args.poll)
    except (ClientError, urllib.error.HTTPError) as err:
        print(f"synth error: {err}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
