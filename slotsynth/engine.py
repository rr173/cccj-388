"""In-memory domain engine for a fixed-slot polyphonic performance.

The engine performs no I/O.  Every accepted event produces an ordered
``Effects`` record; the service layer persists those effects and turns them
into synth commands.  Tests assert on effects, so the rules are verifiable in
isolation.

Terminology
-----------
slot      A sounding position on the synth, numbered 1..N.
press     One discrete key-down event; ``(keyboard, key_id)`` identifies it.
voice     Runtime state created by an accepted press.
          ``state`` is ``held`` until the matching release is accepted,
          then ``released`` forever.
sounding  The voice is currently bound to a slot (``voice.slot is not None``).
retained  Some pedal or the held key keeps the voice alive after release.
captured  A press held by that keyboard's sostenuto pedal at pedal-down.

The decisive rule set, restated from the specification:

* A press takes the lowest free slot.  With no free slot it steals: first
  among released voices that still sound (sustain- or sostenuto-retained),
  otherwise among still-held voices; within a group the earliest accepted
  press loses.  The victim's stop is emitted first, then the new start in the
  same slot.  A stolen voice is removed from its sostenuto capture set.
* A stolen voice is irrevocably orphaned.  Its later release is accepted at
  the event layer but produces no effect, and it never sounds again.
* A released voice stays sounding until every retainer is gone (pedals up,
  or it was stolen).  Losing the last retainer stops it in its current slot.
* Sustain retains all of that keyboard's still-sounding voices.  Sostenuto
  captures only held-and-sounding voices at pedal-down; voices pressed later
  are not captured.  Pedal-up releases exactly this press's captures.
* Pedals start up; setting the same state again is a no-op with no capture.
* Multi-stop events are ordered by ascending slot id.  Pedals are per
  keyboard.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

Key = Tuple[str, int]


@dataclass
class Start:
    slot: int
    keyboard: str
    key_id: int
    pitch: int
    velocity: int


@dataclass
class Stop:
    slot: int
    keyboard: str
    key_id: int


@dataclass
class Effects:
    stops: List[Stop] = field(default_factory=list)
    starts: List[Start] = field(default_factory=list)
    captured: List[int] = field(default_factory=list)  # key_ids captured now
    released_captures: List[int] = field(default_factory=list)  # key_ids freed


@dataclass
class Voice:
    keyboard: str
    key_id: int
    pitch: int
    velocity: int
    state: str  # 'held' | 'released'
    start_seq: int  # acceptance order of the press; earliest loses
    slot: Optional[int] = None
    stolen: bool = False
    captured: bool = False

    @property
    def sounding(self) -> bool:
        return self.slot is not None

    def retained_by_pedal(self, sustain_on: bool) -> bool:
        return self.captured or sustain_on


@dataclass
class Slot:
    slot_id: int
    voice: Optional[Voice] = None
    playing: bool = False  # between the start effect and the next stop


class SlotMachine:
    def __init__(self, n_slots: int, next_start_seq: int = 1):
        if n_slots < 1:
            raise ValueError("n_slots must be a positive integer")
        self.n_slots = n_slots
        self.voices: Dict[Key, Voice] = {}
        self.slots: Dict[int, Slot] = {i: Slot(i) for i in range(1, n_slots + 1)}
        self.sustain: Dict[str, bool] = {}
        self.sostenuto: Dict[str, bool] = {}
        self.captured: Dict[str, List[int]] = {}
        self._next_start_seq = next_start_seq

    # ------------------------------------------------------------------ state
    def ensure_keyboard(self, kb: str) -> None:
        self.sustain.setdefault(kb, False)
        self.sostenuto.setdefault(kb, False)
        self.captured.setdefault(kb, [])

    def voices_of(self, kb: str) -> List[Voice]:
        return [v for (k, _), v in self.voices.items() if k == kb]

    def sounding_of(self, kb: str) -> List[Voice]:
        return [v for v in self.voices_of(kb) if v.sounding]

    def owner(self, slot: int) -> Optional[Voice]:
        return self.slots[slot].voice

    # --------------------------------------------------------------- internals
    def _slot_of(self, voice: Voice) -> int:
        for sid, slot in self.slots.items():
            if slot.voice is voice:
                return sid
        raise AssertionError("voice claims a slot but has no binding")

    def _bind(self, sid: int, voice: Voice) -> None:
        self.slots[sid].voice = voice
        self.slots[sid].playing = True
        voice.slot = sid
        voice.stolen = False

    def _stop(self, sid: int, fx: Effects) -> None:
        slot = self.slots[sid]
        voice = slot.voice
        assert voice is not None, "stop of an unbound slot"
        fx.stops.append(Stop(sid, voice.keyboard, voice.key_id))
        voice.slot = None
        slot.voice = None
        slot.playing = False

    def _stop_idle_of(self, kb: str, fx: Effects) -> None:
        """Stop this keyboard's fully-released voices, ascending slot order."""
        for sid in range(1, self.n_slots + 1):
            self._stop_if_idle(sid, kb, fx)

    def _stop_if_idle(self, sid: int, kb: str, fx: Effects) -> None:
        voice = self.slots[sid].voice
        if voice is None or voice.keyboard != kb:
            return
        if voice.state != "released" or voice.captured:
            return
        if not self.sustain.get(kb, False):
            self._stop(sid, fx)

    def _choose_victim(self) -> Optional[Voice]:
        # "Already released but still sounding" wins over "still held"; within
        # a group the earliest *press* loses.  "Earliest press" is the order in
        # which key-down events were accepted, which excludes the presses that
        # arrived earlier on the owning keyboard but are ordered by seq and
        # were rejected and then resubmitted -- those were never accepted.
        # Sostenuto retention does not move a released voice back into the
        # held group.
        sounding = self._sounding_voices()
        released = [v for v in sounding if v.state == "released"]
        pool = released or [v for v in sounding if v.state == "held"]
        if not pool:
            return None
        return min(pool, key=lambda v: v.start_seq)

    def _sounding_voices(self) -> List[Voice]:
        return [s.voice for s in self.slots.values() if s.voice is not None]

    def _steal(self, victim: Voice, fx: Effects) -> int:
        sid = self._slot_of(victim)
        # The victim was sounding, so the synth is told to stop first.  Even
        # if its start is queued but unconfirmed, commands are ordered, which
        # keeps the stop-then-start pair consistent.
        self._stop(sid, fx)
        victim.stolen = True
        victim.captured = False
        held = self.captured.get(victim.keyboard)
        if held is not None and victim.key_id in held:
            held.remove(victim.key_id)
        return sid

    def _take_slot(self, fx: Effects) -> int:
        free = [sid for sid, s in self.slots.items() if s.voice is None]
        if free:
            return free[0]
        victim = self._choose_victim()
        if victim is None:  # pragma: no cover - guarded by n_slots >= 1
            raise AssertionError("no slot and no victim")
        return self._steal(victim, fx)

    # ---------------------------------------------------------------- events
    def press(self, kb: str, key_id: int, pitch: int, velocity: int,
              start_seq: Optional[int] = None) -> Effects:
        self.ensure_keyboard(kb)
        if (kb, key_id) in self.voices:
            raise AssertionError("duplicate press identity reached engine")
        fx = Effects()
        sid = self._take_slot(fx)
        seq = self._next_start_seq if start_seq is None else start_seq
        voice = Voice(keyboard=kb, key_id=key_id, pitch=pitch,
                      velocity=velocity, state="held", start_seq=seq)
        self._next_start_seq = max(self._next_start_seq, seq + 1)
        self.voices[(kb, key_id)] = voice
        self._bind(sid, voice)
        fx.starts.append(Start(sid, kb, key_id, pitch, velocity))
        return fx

    def release(self, kb: str, key_id: int) -> Tuple[str, Effects]:
        self.ensure_keyboard(kb)
        voice = self.voices.get((kb, key_id))
        if voice is None:
            return "not_found", Effects()
        if voice.state == "released":
            # Includes a stolen voice whose (late) release was already
            # accepted: a keystroke can be released exactly once.
            return "already", Effects()
        voice.state = "released"
        if voice.stolen:
            # The slot was lost to a newer press; the late release is
            # accepted but must never stop the new owner.
            return "stolen", Effects()
        fx = Effects()
        if not voice.retained_by_pedal(self.sustain.get(kb, False)) \
                and voice.sounding:
            self._stop(voice.slot, fx)
        return "ok", fx

    def sustain_pedal(self, kb: str, down: bool) -> Effects:
        self.ensure_keyboard(kb)
        fx = Effects()
        if self.sustain.get(kb, False) == down:
            return fx
        self.sustain[kb] = down
        if not down:
            self._stop_idle_of(kb, fx)
        return fx

    def sostenuto_pedal(self, kb: str, down: bool) -> Effects:
        self.ensure_keyboard(kb)
        fx = Effects()
        if self.sostenuto.get(kb, False) == down:
            return fx  # idempotent: no action, and no fresh capture
        self.sostenuto[kb] = down
        if down:
            # Capture exactly the keystrokes held *and* sounding at this
            # instant.  Later presses are not captured; already-released
            # voices are not captured either.
            keys = [v.key_id for v in self.sounding_of(kb) if v.state == "held"]
            for key in keys:
                self.voices[(kb, key)].captured = True
            self.captured[kb] = list(keys)
            fx.captured = list(keys)
        else:
            # Release exactly this pedal-down's captures.  A voice stolen in
            # the meantime was already dropped from the set, so nothing of
            # the new slot owner is touched.
            freed = list(self.captured.get(kb, []))
            for key in freed:
                voice = self.voices.get((kb, key))
                if voice is not None:
                    voice.captured = False
            self.captured[kb] = []
            fx.released_captures = freed
            self._stop_idle_of(kb, fx)
        return fx
