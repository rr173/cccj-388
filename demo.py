#!/usr/bin/env python3
"""Live demo: start the server, drive two keyboards and a synth, swap the
machine, and print the controller and synth views side by side.

Run:  python3 demo.py
"""

from __future__ import annotations

import json
import os
import tempfile
import threading

from clients.keyboard_sim import KeyboardSim
from clients.synth_sim import SynthSim
from slotsynth.server import make_server


def banner(text: str) -> None:
    print("\n==", text, "==")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="slotsynth-demo-")
    db = os.path.join(tmp, "demo.db")
    server = make_server(db, "127.0.0.1", 0, quiet=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://{server.server_address[0]}:{server.server_address[1]}"

    from clients.http_util import request_json
    show = request_json(base + "/shows", "POST", {"n_slots": 3, "synth_id": "A"})
    sid = show["show_id"]
    print("created show", json.dumps(show))

    a = KeyboardSim(base, sid, "kb-A")
    b = KeyboardSim(base, sid, "kb-B")
    synth = SynthSim(base, sid, "A", 1)

    banner("kb-A plays a three-note chord on a 3-slot synth")
    for i, pitch in enumerate((60, 64, 67), start=1):
        a.press(i, pitch, 90)
    synth.drain()
    print("synth slots:", synth.sounding())

    banner("kb-B presses a fourth note: the earliest held press is stolen")
    r = b.press(1, 72, 100)
    print("effects:", json.dumps(r["effects"]))
    synth.drain()
    print("synth slots:", synth.sounding())

    banner("kb-A releases its stolen key: synth keeps playing")
    print("response status:", a.release(1)["status"])
    synth.drain()
    print("synth slots:", synth.sounding())

    banner("sustain holds kb-A's remaining chord, then the pedal lifts")
    a.sustain(True)
    a.release(2)
    a.release(3)
    print("after releases, sounding:", synth.sounding())
    synth.drain()
    print("synth slots:", synth.sounding())
    r = a.sustain(False)
    print("stops on pedal-up:", [s["slot"] for s in r["effects"]["stops"]])
    synth.drain()
    print("synth slots:", synth.sounding())

    banner("operations swaps A for B; still-sounding voice is restored")
    swap = request_json(base + f"/shows/{sid}/swap", "POST",
                        {"generation": 1, "new_synth_id": "B"})
    print("restored:", json.dumps(swap["restored"]))
    b2 = SynthSim(base, sid, "B", 2)
    b2.drain()
    print("new synth slots:", b2.sounding())

    banner("controller view")
    print(json.dumps(request_json(base + f"/shows/{sid}/state"), indent=2))

    server.shutdown()
    server.server_close()
    server.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
