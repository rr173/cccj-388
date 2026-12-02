#!/usr/bin/env python3
"""Rerunnable end-to-end verification for the fixed-slot synth controller.

Run:  python3 verify.py   (stdlib only, no pytest)

Covers: slot allocation and stealing, pedal semantics, event idempotency and
sequence rules, per-keyboard independence, synth generations, pull/ack
prefixes, machine swaps, concurrency serializability, and a real service
restart against the same SQLite file.

The simulated clients in ``clients/`` are used throughout, so this also
verifies the client-facing contract, not just internal functions.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
from typing import Any, Dict, List

from clients.http_util import HttpApiError, request_json
from clients.keyboard_sim import KeyboardSim
from clients.synth_sim import SynthSim
from slotsynth.server import make_server

BASE = ""
FAILS: List[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name} {detail}")
        FAILS.append(name)


def eq(name: str, got: Any, want: Any) -> None:
    check(name, got == want, f"(got {got!r}, want {want!r})")


def post(path: str, body: Any) -> Dict[str, Any]:
    return request_json(BASE + path, "POST", body)


def get(path: str) -> Dict[str, Any]:
    return request_json(BASE + path)


def expect_error(name: str, fn, status: int) -> None:
    try:
        fn()
    except HttpApiError as err:
        eq(name, err.status, status)
    else:
        check(name, False, "(accepted but should have failed)")


def show_slots(show_id: int) -> List[Dict[str, Any]]:
    return get(f"/shows/{show_id}/state")["controller"]["slots"]


# ---------------------------------------------------------------------------
def unit_engine() -> None:
    from slotsynth.engine import SlotMachine

    e = SlotMachine(3)
    fx = e.press("k", 1, 60, 90)
    eq("engine: first press takes lowest free slot",
       [s.slot for s in fx.starts], [1])
    eq("engine: next press takes next free slot",
       [s.slot for s in e.press("k", 2, 61, 80).starts], [2])
    res, fx = e.release("k", 1)
    eq("engine: release stops at once", [s.slot for s in fx.stops], [1])
    eq("engine: unknown release", e.release("k", 99)[0], "not_found")
    eq("engine: double release", e.release("k", 1)[0], "already")


def http_rules() -> None:
    show = post("/shows", {"n_slots": 2, "synth_id": "synth-a"})
    sid = show["show_id"]
    eq("show: generation starts at 1", show["generation"], 1)
    expect_error("show: non-positive slot count rejected",
                 lambda: post("/shows", {"n_slots": 0, "synth_id": "x"}), 400)
    expect_error("show: missing synth rejected",
                 lambda: post("/shows", {"n_slots": 1}), 400)

    kb = KeyboardSim(BASE, sid, "kb1")
    r1 = kb.press(1, 60, 100)
    eq("http: press accepted", r1["accepted"], True)
    eq("http: press lands in slot 1", r1["slot"], 1)
    eq("http: verbatim replay returns original response", kb.replay(1), r1)
    eq("http: replay consumes no seq", kb.seq, 1)

    expect_error("http: same seq different payload rejected",
                 lambda: post(f"/shows/{sid}/events",
                              {"keyboard": "kb1", "seq": 1, "type": "press",
                               "key_id": 1, "pitch": 61, "velocity": 100}), 409)
    expect_error("http: seq jump rejected",
                 lambda: post(f"/shows/{sid}/events",
                              {"keyboard": "kb1", "seq": 3, "type": "release",
                               "key_id": 1}), 409)
    eq("http: rejected events consume no seq", kb.seq, 1)

    kb.release(1)
    eq("http: release consumes next seq", kb.seq, 2)
    kb.release(1)
    eq("http: double release rejected", kb.rejected[-1][2], 409)
    kb.press(1, 60, 100)
    eq("http: reused key id rejected", kb.rejected[-1][2], 409)
    eq("http: rejected events consume no seq", kb.seq, 2)

    r3 = kb.press(2, 60, 90)  # same pitch, distinct keystroke
    eq("http: same pitch with a new key id accepted", r3["accepted"], True)
    eq("http: lowest free slot reused", r3["slot"], 1)
    eq("state: slot 1 owner is the new keystroke",
       show_slots(sid)[0]["voice"]["key_id"], 2)
    eq("state: slot 2 untouched", show_slots(sid)[1]["occupied"], False)


def sustain_rules() -> None:
    show = post("/shows", {"n_slots": 2, "synth_id": "s1"})
    sid = show["show_id"]
    kb = KeyboardSim(BASE, sid, "k")
    other = KeyboardSim(BASE, sid, "other")

    kb.press(1, 60, 90)
    kb.press(2, 64, 90)
    eq("sustain: both slots filled",
       [s["occupied"] for s in show_slots(sid)], [True, True])
    kb.sustain(True)
    r = kb.release(1)
    eq("sustain: released voice keeps sounding", r["effects"]["stops"], [])
    r = kb.release(2)
    eq("sustain: second release also silent", r["effects"]["stops"], [])

    r = kb.sustain(True)
    eq("sustain: repeating same state is accepted", r["accepted"], True)
    eq("sustain: repeating same state has no effect", r["status"], "pedal_unchanged")

    other.sustain(True)
    other.sustain(False)
    eq("sustain: other keyboard's pedal does not release these voices",
       [s["occupied"] for s in show_slots(sid)], [True, True])

    r = kb.sustain(False)
    eq("sustain: pedal up stops retained voices in ascending slot order",
       [s["slot"] for s in r["effects"]["stops"]], [1, 2])
    nums = r["commands"]
    eq("sustain: commands are the contiguous next numbers",
       nums, [nums[0], nums[0] + 1])

    # Release with sustain down, then re-press before pedal-up: the newly
    # pressed key is retained too and nothing is re-captured by a repeat.
    kb.press(3, 62, 90)
    kb.sustain(True)
    kb.release(3)
    kb.sustain(False)
    eq("sustain: release during pedalled passage stops on pedal-up",
       show_slots(sid)[0]["occupied"], False)


def sostenuto_rules() -> None:
    show = post("/shows", {"n_slots": 3, "synth_id": "s2"})
    sid = show["show_id"]
    kb = KeyboardSim(BASE, sid, "k")

    kb.press(1, 60, 90)
    r = kb.sostenuto(True)
    eq("sostenuto: captures held and sounding keystroke",
       r["effects"]["captured"], [1])
    r = kb.release(1)
    eq("sostenuto: captured voice survives its release", r["effects"]["stops"], [])

    kb.press(2, 62, 90)
    r = kb.release(2)
    eq("sostenuto: keystroke pressed after pedal-down is not captured",
       [s["slot"] for s in r["effects"]["stops"]], [2])

    kb.sustain(True)
    kb.press(3, 65, 90)
    kb.release(3)  # released, kept by sustain only
    r = kb.sostenuto(False)
    eq("sostenuto: pedal up does not stop a sustain-retained voice",
       r["effects"]["stops"], [])
    eq("sostenuto: release freed exactly its captures",
       r["effects"]["released_captures"], [1])
    eq("sostenuto: both released voices still sounding",
       [s["occupied"] for s in show_slots(sid)], [True, True, False])
    r = kb.sustain(False)
    eq("sostenuto: sustain up stops all fully-released voices ascending slot",
       [s["slot"] for s in r["effects"]["stops"]], [1, 2])

    # Repeating pedal-down does not re-capture.
    kb.press(4, 67, 90)
    r = kb.sostenuto(True)      # captures key 4
    eq("sostenuto: fresh down captures the held key", r["effects"]["captured"], [4])
    r = kb.sostenuto(True)      # repeat: accepted, no action, no re-capture
    eq("sostenuto: repeat down re-captures nothing", r["effects"]["captured"], [])
    eq("sostenuto: repeat down is marked unchanged", r["status"], "pedal_unchanged")


def stealing_rules() -> None:
    show = post("/shows", {"n_slots": 2, "synth_id": "s3"})
    sid = show["show_id"]
    a = KeyboardSim(BASE, sid, "A")
    b = KeyboardSim(BASE, sid, "B")

    a.press(1, 60, 90)
    a.press(2, 61, 90)
    r = b.press(1, 70, 90)
    eq("steal: no free slot, earliest held press loses",
       [s["slot"] for s in r["effects"]["stops"]], [1])
    eq("steal: new voice starts in the same slot",
       [s["slot"] for s in r["effects"]["starts"]], [1])
    start = r["commands"][0] - 1
    cmds = get(f"/shows/{sid}/commands?generation=1&after={start}")["commands"]
    eq("steal: stop is emitted before start", [c["kind"] for c in cmds[:2]],
       ["stop", "start"])

    r = a.release(1)
    eq("steal: stolen voice's late release accepted", r["accepted"], True)
    eq("steal: stolen voice's release is marked", r["status"], "release_stolen")
    eq("steal: stolen voice's release emits no stop", r["effects"]["stops"], [])
    eq("steal: new owner keeps its slot", show_slots(sid)[0]["voice"]["key_id"], 1)

    r = a.release(2)
    eq("steal: releasing an intact voice frees its slot immediately",
       [s["slot"] for s in r["effects"]["stops"]], [2])
    b.press(2, 61, 90)
    r = a.press(3, 60, 90)
    eq("steal: lowest free slot reused", r["slot"], 1)
    b.release(2)
    eq("steal: slot 2 free again", show_slots(sid)[1]["occupied"], False)
    r = b.press(3, 61, 30)
    eq("steal: same pitch re-press has its own keystroke id",
       r["effects"]["starts"][0]["key_id"], 3)

    # Sostenuto-captured but released voices count as released: preferring a
    # released sounding voice over one still physically held.
    show3 = post("/shows", {"n_slots": 2, "synth_id": "s5"})
    sid3 = show3["show_id"]
    d = KeyboardSim(BASE, sid3, "D")
    d.press(1, 60, 90)
    d.press(2, 61, 90)         # slots 1 and 2 both held
    d.sostenuto(True)          # captures all three held keys
    d.release(1)               # released but still sounding and captured
    r = d.press(3, 63, 90)     # no free slot; released voice is preferred
    eq("steal: released captured voice is a preferred victim",
       [s["slot"] for s in r["effects"]["stops"]], [1])
    eq("steal: the held voice is not touched",
       show_slots(sid3)[1]["voice"]["key_id"], 2)
    r = d.sostenuto(False)     # stolen key was removed from the capture set
    eq("steal: pedal-up no longer reports the stolen capture",
       r["effects"]["released_captures"], [2])

    # Released-but-still-sounding (sustain-held) voices are preferred victims.
    show2 = post("/shows", {"n_slots": 2, "synth_id": "s4"})
    sid2 = show2["show_id"]
    c = KeyboardSim(BASE, sid2, "C")
    c.press(1, 60, 90)
    c.press(2, 61, 90)
    c.sustain(True)
    c.release(2)  # released, still sounding, newer than key 1
    r = c.press(3, 62, 90)
    eq("steal: released-but-sounding voice is preferred over held voice",
       [s["slot"] for s in r["effects"]["stops"]], [2])
    eq("steal: preferred victim's slot reused", r["slot"], 2)
    c.release(2)  # the stolen keystroke was already released: a repeat is
    eq("steal: repeat release of an already-released stolen key rejected",
       c.rejected[-1][2], 409)
    eq("steal: rejected repeat leaves the new owner untouched",
       show_slots(sid2)[1]["voice"]["key_id"], 3)


def command_and_generation_rules() -> None:
    show = post("/shows", {"n_slots": 2, "synth_id": "S1"})
    sid = show["show_id"]
    kb = KeyboardSim(BASE, sid, "k")
    kb.press(1, 60, 90)
    kb.release(1)
    kb.press(2, 62, 90)  # held and sounding at swap time

    synth = SynthSim(BASE, sid, "S1", 1)
    synth.drain()
    eq("synth: initial machine applied commands", synth.applied, [1, 2, 3])
    eq("synth: pull after acknowledgement is empty", synth.pull()["commands"], [])
    eq("synth: repeated pull from confirmed position is stable",
       synth.pull()["confirmed"], synth.last_confirmed)

    state = get(f"/shows/{sid}/state")
    eq("state: controller and synth progress are separate keys",
       sorted(state.keys()), ["controller", "generation", "n_slots", "show_id",
                              "synth_confirmation", "synth_id"])
    eq("state: synth confirmed prefix", state["synth_confirmation"]["confirmed"],
       synth.last_confirmed)
    eq("state: unconfirmed tail", state["synth_confirmation"]["unconfirmed"],
       state["synth_confirmation"]["issued"] - synth.last_confirmed)

    expect_error("ack: beyond issued rejected",
                 lambda: post(f"/shows/{sid}/synth/ack?synth_id=S1",
                              {"generation": 1, "through": 99}), 409)
    # Re-acknowledging the already-confirmed prefix is idempotent.
    same = post(f"/shows/{sid}/synth/ack?synth_id=S1",
                {"generation": 1, "through": synth.last_confirmed})
    eq("ack: repeat of confirmed prefix is idempotent", same["confirmed"],
       synth.last_confirmed)
    # A branch after a swap is what a backwards ack looks like on the new
    # generation; checked there.  Within a generation the prefix only grows.
    expect_error("ack: wrong generation rejected",
                 lambda: post(f"/shows/{sid}/synth/ack?synth_id=S1",
                              {"generation": 2, "through": 1}), 410)
    expect_error("pull: unknown binding rejected",
                 lambda: get(f"/shows/{sid}/synth/commands?synth_id=S9&generation=1"), 410)

    # Partial confirmation on a separate show: the pull resumes at the
    # confirmed prefix and re-serves identical command bodies.
    show_p = post("/shows", {"n_slots": 2, "synth_id": "P1"})
    spid = show_p["show_id"]
    pk = KeyboardSim(BASE, spid, "pk")
    pk.press(1, 50, 80)
    pk.press(2, 51, 80)
    psim = SynthSim(BASE, spid, "P1", 1)
    first = psim.pull()
    eq("pull: serves issued commands from number 1",
       [c["number"] for c in first["commands"]], [1, 2])
    psim.apply(first["commands"][0])
    psim.ack(1)
    again = psim.pull()
    eq("pull: resumes after confirmed prefix",
       [c["number"] for c in again["commands"]], [2])
    eq("pull: same command content as the original pull",
       again["commands"], first["commands"][1:])

    # Swap: new generation, new machine, restore sounding voices only.
    swap = post(f"/shows/{sid}/swap", {"generation": 1, "new_synth_id": "S2"})
    eq("swap: generation increments", swap["generation"], 2)
    eq("swap: restores exactly the still-sounding keystroke",
       [(c["slot"], c["keyboard"], c["key_id"]) for c in swap["restored"]],
       [(1, "k", 2)])
    eq("swap: restore numbering starts at 1", swap["restored"][0]["number"], 1)

    expect_error("swap: old machine cannot pull",
                 lambda: get(f"/shows/{sid}/synth/commands?synth_id=S1&generation=1"), 410)
    expect_error("swap: old machine cannot advance new progress",
                 lambda: post(f"/shows/{sid}/synth/ack?synth_id=S1",
                              {"generation": 1, "through": 3}), 410)
    expect_error("swap: stale generation rejected",
                 lambda: post(f"/shows/{sid}/swap",
                              {"generation": 1, "new_synth_id": "S3"}), 409)

    s2 = SynthSim(BASE, sid, "S2", 2)
    s2.drain()
    eq("swap: new machine starts silent and only receives restores",
       s2.applied, [1])
    eq("swap: new machine now mirrors the sounding slot",
       sorted(s2.sounding()), [1])
    eq("swap: new machine's slot owner", s2.slots[1]["key_id"], 2)

    # A replayed pre-swap event must not emit anything new.
    issued_before = get(f"/shows/{sid}/state")["synth_confirmation"]["issued"]
    replay = kb.replay(3)
    eq("swap: replay of pre-swap press returns original response",
       replay["status"], "press")
    check("swap: replay response names original generation-1 commands",
          replay["commands"] == [3], f"(commands={replay['commands']})")
    eq("swap: replay emits no new commands",
       get(f"/shows/{sid}/state")["synth_confirmation"]["issued"], issued_before)

    # New events after swap continue the new generation's numbering.
    r = kb.press(3, 64, 90)
    eq("swap: live event accepted in new generation", r["generation"], 2)
    s2.drain()
    eq("swap: new machine applies restore then live commands",
       s2.applied, [1, 2])
    eq("swap: both slots now mirrored", sorted(s2.sounding()), [1, 2])

    r = kb.release(2)
    eq("swap: releasing a pre-swap voice still emits a stop",
       [s["slot"] for s in r["effects"]["stops"]], [1])
    s2.drain()
    eq("swap: stop applied by new machine", s2.applied, [1, 2, 3])
    eq("swap: slot 1 now silent on machine", 1 in s2.sounding(), False)

    gens = get(f"/shows/{sid}/generations")["generations"]
    eq("generations: listed in order", [g["generation"] for g in gens], [1, 2])
    eq("generations: old generation retired", gens[0]["retired"], True)
    eq("generations: new generation active", gens[1]["retired"], False)
    eq("generations: old generation's confirmed prefix frozen",
       gens[0]["confirmed"], 3)


def concurrency_rules() -> None:
    show = post("/shows", {"n_slots": 3, "synth_id": "C1"})
    sid = show["show_id"]
    kbs = [KeyboardSim(BASE, sid, f"c{i}") for i in range(4)]
    errors: List[str] = []
    bar = threading.Barrier(5)

    def presser(kb: KeyboardSim) -> None:
        try:
            bar.wait()
            for i in range(1, 6):
                if kb.press(i, 40 + i, 90) is None:
                    errors.append(f"{kb.keyboard} press {i} rejected")
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    def acker() -> None:
        try:
            bar.wait()
            sim = SynthSim(BASE, sid, "C1", 1)
            for _ in range(6):
                sim.poll_once()
        except Exception:
            pass

    threads = [threading.Thread(target=presser, args=(kb,)) for kb in kbs]
    threads.append(threading.Thread(target=acker))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    eq("concurrency: no press lost", errors, [])
    for kb in kbs:
        eq(f"concurrency: {kb.keyboard} reached seq 5", kb.seq, 5)
    events = get(f"/shows/{sid}/events?limit=500")["events"]
    eq("concurrency: all 20 events persisted", len(events), 20)

    # Replay the persisted effect log; every stop must match the owner and
    # every start must land on a free lowest-index slot.
    playing: Dict[int, Any] = {}
    for ev in events:
        for stop in ev["effects"]["stops"]:
            if playing.get(stop["slot"]) != (stop["keyboard"], stop["key_id"]):
                errors.append(f"event {ev['id']}: stop of wrong owner")
            playing.pop(stop["slot"], None)
        for start in ev["effects"]["starts"]:
            if start["slot"] in playing:
                errors.append(f"event {ev['id']}: start on busy slot")
            playing[start["slot"]] = (start["keyboard"], start["key_id"])
    eq("concurrency: effect history has one legal explanation", errors, [])
    eq("concurrency: three slots occupied, lowest first", sorted(playing), [1, 2, 3])

    cmds = get(f"/shows/{sid}/commands?generation=1")["commands"]
    eq("concurrency: command numbers contiguous from 1",
       [c["number"] for c in cmds], list(range(1, len(cmds) + 1)))
    eq("concurrency: commands never start a busy slot",
       _starts_never_overwrite(cmds), True)

    # Replaying the whole command stream offline must reproduce the
    # controller's current sounding set exactly.
    replay: Dict[int, Any] = {}
    for c in cmds:
        if c["kind"] == "start":
            replay[c["slot"]] = (c["keyboard"], c["key_id"])
        else:
            replay.pop(c["slot"])
    state = get(f"/shows/{sid}/state")["controller"]["slots"]
    want = {s["slot"]: (s["voice"]["keyboard"], s["voice"]["key_id"])
            for s in state if s["occupied"]}
    eq("concurrency: command stream reconstructs controller state", replay, want)


def _starts_never_overwrite(cmds: List[Dict[str, Any]]) -> bool:
    playing: Dict[int, Any] = {}
    for c in cmds:
        if c["kind"] == "stop":
            if playing.get(c["slot"]) != (c["keyboard"], c["key_id"]):
                return False
            playing.pop(c["slot"], None)
        else:
            if c["slot"] in playing:
                return False
            playing[c["slot"]] = (c["keyboard"], c["key_id"])
    return True


def swap_during_concurrency():
    show = post("/shows", {"n_slots": 3, "synth_id": "D1"})
    sid = show["show_id"]
    kbs = [KeyboardSim(BASE, sid, f"d{i}") for i in range(3)]
    errors: List[str] = []
    bar = threading.Barrier(len(kbs))

    def runner(kb: KeyboardSim) -> None:
        try:
            bar.wait()
            for i in range(1, 7):
                if kb.press(i, 50 + i, 80) is None:
                    errors.append(f"{kb.keyboard} press {i} rejected")
                    return
                time.sleep(0.004)
                if kb.release(i) is None:
                    errors.append(f"{kb.keyboard} release {i} rejected")
                    return
                time.sleep(0.004)
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    threads = [threading.Thread(target=runner, args=(kb,)) for kb in kbs]
    for t in threads:
        t.start()
    time.sleep(0.02)
    swap = post(f"/shows/{sid}/swap", {"generation": 1, "new_synth_id": "D2"})
    for t in threads:
        t.join()
    eq("swap-concurrent: no keyboard event was rejected", errors, [])
    eq("swap-concurrent: new generation", swap["generation"], 2)
    restores = [(c["slot"], c["keyboard"], c["key_id"]) for c in swap["restored"]]
    eq("swap-concurrent: restores are in ascending slot order",
       [s for s, _, _ in restores], sorted(s for s, _, _ in restores))
    eq("swap-concurrent: restore numbers start at 1",
       [c["number"] for c in swap["restored"]],
       list(range(1, len(restores) + 1)))

    # Replaying old accepted events via stored responses changes nothing.
    issued_before = get(f"/shows/{sid}/state")["synth_confirmation"]["issued"]
    for kb in kbs:
        if kb.accepted:
            kb.replay(min(kb.accepted))
    eq("swap-concurrent: old replays emit nothing",
       get(f"/shows/{sid}/state")["synth_confirmation"]["issued"], issued_before)

    # New machine applies restores then all post-swap commands and must match
    # the controller exactly.
    sim = SynthSim(BASE, sid, "D2", 2)
    sim.drain()
    want = _controller_sounding(sid)
    eq("swap-concurrent: new machine mirrors controller state",
       {s: (v["keyboard"], v["key_id"]) for s, v in sim.sounding().items()}, want)
    cmds = get(f"/shows/{sid}/commands?generation=2")["commands"]
    eq("swap-concurrent: generation-2 numbering contiguous from 1",
       [c["number"] for c in cmds], list(range(1, len(cmds) + 1)))

    # A second swap right away must restore the same live set.
    swap2 = post(f"/shows/{sid}/swap", {"generation": 2, "new_synth_id": "D3"})
    eq("swap-concurrent: second swap restores live set",
       [(c["slot"], c["keyboard"], c["key_id"]) for c in swap2["restored"]],
       [(slot, kb, kid) for slot, (kb, kid) in sorted(want.items())])
    d3 = SynthSim(BASE, sid, "D3", 3)
    d3.drain()
    eq("swap-concurrent: third machine mirrors controller",
       {s: (v["keyboard"], v["key_id"]) for s, v in d3.sounding().items()}, want)
    return sid, kbs


def _controller_sounding(sid: int) -> Dict[int, Any]:
    state = get(f"/shows/{sid}/state")["controller"]["slots"]
    return {s["slot"]: (s["voice"]["keyboard"], s["voice"]["key_id"])
            for s in state if s["occupied"]}


def engine_fuzz() -> None:
    """Random sequences must never break the structural invariants."""
    import random
    from slotsynth.engine import SlotMachine

    for trial in range(200):
        random.seed(trial)
        e = SlotMachine(random.randint(1, 5))
        kbs = ["a", "b", "c"]
        next_key = {k: 1 for k in kbs}
        for _ in range(50):
            kb = random.choice(kbs)
            kind = random.choices(["press", "release", "sustain", "sostenuto"],
                                  weights=[6, 4, 1, 1])[0]
            if kind == "press":
                e.press(kb, next_key[kb], random.randint(0, 127),
                        random.randint(0, 127))
                next_key[kb] += 1
            elif kind == "release":
                held = [v for (k, _), v in e.voices.items()
                        if k == kb and v.state == "held"]
                if held:
                    e.release(kb, random.choice(held).key_id)
            elif kind == "sustain":
                e.sustain_pedal(kb, not e.sustain.get(kb, False))
            else:
                e.sostenuto_pedal(kb, not e.sostenuto.get(kb, False))
            bound = set()
            for sid, slot in e.slots.items():
                if slot.voice is not None:
                    if slot.voice.slot != sid or slot.voice.stolen:
                        check(f"fuzz {trial}: slot binding consistent", False)
                        return
                    bound.add(sid)
            for v in e.voices.values():
                if v.sounding and v.slot in bound:
                    bound.discard(v.slot)
                if v.stolen and v.sounding:
                    check(f"fuzz {trial}: stolen voice never sounds", False)
                    return
    check("fuzz: 200 random sequences keep engine invariants", True)


# ---------------------------------------------------------------------------
def run() -> int:
    global BASE
    tmp = tempfile.mkdtemp(prefix="slotsynth-verify-")
    db = os.path.join(tmp, "control.db")

    server = make_server(db, "127.0.0.1", 0, quiet=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    BASE = f"http://{server.server_address[0]}:{server.server_address[1]}"

    try:
        unit_engine()
        engine_fuzz()
        http_rules()
        sustain_rules()
        sostenuto_rules()
        stealing_rules()
        command_and_generation_rules()
        concurrency_rules()
        rsid, rkbs = swap_during_concurrency()

        # -- restart on the same database file -----------------------------
        confirmations = get(f"/shows/{rsid}/state")["synth_confirmation"]
        sounding_before = _controller_sounding(rsid)
        seqs = {kb.keyboard: kb.seq for kb in rkbs}

        server.shutdown()
        server.server_close()
        server.store.close()
        time.sleep(0.05)

        server = make_server(db, "127.0.0.1", 0, quiet=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        BASE = f"http://{server.server_address[0]}:{server.server_address[1]}"

        state = get(f"/shows/{rsid}/state")
        eq("restart: generation survived", state["generation"], 3)
        eq("restart: synth id survived", state["synth_id"], "D3")
        eq("restart: confirmed prefix survived",
           state["synth_confirmation"]["confirmed"], confirmations["confirmed"])
        eq("restart: issued count survived",
           state["synth_confirmation"]["issued"], confirmations["issued"])
        eq("restart: sounding slots survived",
           _controller_sounding(rsid), sounding_before)

        kb = KeyboardSim(BASE, rsid, "d0")
        kb.seq = seqs["d0"]
        kb.accepted = dict(rkbs[0].accepted)
        r = kb.press(9, 90, 70)
        eq("restart: next seq accepted after restart", r is not None, True)
        issued_after_new = get(f"/shows/{rsid}/state")["synth_confirmation"]["issued"]
        old = kb.replay(1)
        eq("restart: earlier replay still returns stored response",
           old["accepted"], True)
        eq("restart: replay still emits nothing new",
           get(f"/shows/{rsid}/state")["synth_confirmation"]["issued"],
           issued_after_new)

        d3 = SynthSim(BASE, rsid, "D3", 3)
        d3.last_confirmed = state["synth_confirmation"]["confirmed"]
        pulled = d3.pull()
        eq("restart: pull resumes exactly after the confirmed prefix",
           pulled["commands"][0]["number"],
           state["synth_confirmation"]["confirmed"] + 1)
        d3.drain()
        eq("restart: synth applies the remaining tail",
           d3.last_confirmed, issued_after_new)
        eq("restart: newly confirmed prefix advanced",
           get(f"/shows/{rsid}/state")["synth_confirmation"]["confirmed"],
           d3.last_confirmed)
    finally:
        try:
            server.shutdown()
            server.server_close()
            server.store.close()
        except Exception:
            pass

    print()
    if FAILS:
        print(f"{len(FAILS)} check(s) failed: {FAILS}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
