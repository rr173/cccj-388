"""SQLite-backed service layer.

All state lives in one SQLite database so a restart can resume both the
controller domain and the synth command stream.  Every public method takes the
store lock, which makes presses, acknowledgements and swaps strictly
serializable: any concurrent mix of requests has a legal sequential
explanation (the lock-acquisition order).

The domain engine (``SlotMachine``) is in memory.  It is rebuilt deterministically
from the accepted-event log at start-up, and every rebuilt event effect is
compared with the persisted effect to catch divergence.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .engine import Effects, SlotMachine, Start, Stop

MAX_BODY = 1 << 20


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def payload(self) -> Dict[str, Any]:
        return {"accepted": False, "error": {"code": self.code, "message": self.message}}


SCHEMA = """
CREATE TABLE IF NOT EXISTS shows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    n_slots     INTEGER NOT NULL,
    generation  INTEGER NOT NULL,
    synth_id    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generations (
    show_id     INTEGER NOT NULL REFERENCES shows(id),
    generation  INTEGER NOT NULL,
    synth_id    TEXT NOT NULL,
    confirmed   INTEGER NOT NULL DEFAULT 0,
    retired     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (show_id, generation)
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id     INTEGER NOT NULL REFERENCES shows(id),
    keyboard    TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL,
    response    TEXT NOT NULL,
    effects     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (show_id, keyboard, seq)
);
CREATE TABLE IF NOT EXISTS commands (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id     INTEGER NOT NULL REFERENCES shows(id),
    generation  INTEGER NOT NULL,
    number      INTEGER NOT NULL,
    content     TEXT NOT NULL,
    event_id    INTEGER,
    restore     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    UNIQUE (show_id, generation, number)
);
CREATE TABLE IF NOT EXISTS swaps (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id         INTEGER NOT NULL REFERENCES shows(id),
    from_generation INTEGER NOT NULL,
    to_generation   INTEGER NOT NULL,
    new_synth_id    TEXT NOT NULL,
    at_event_id     INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_show ON events(show_id, id);
CREATE INDEX IF NOT EXISTS idx_commands_lookup
    ON commands(show_id, generation, number);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def canonical(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def effects_dict(fx: Effects) -> Dict[str, Any]:
    return {
        "stops": [
            {"slot": s.slot, "keyboard": s.keyboard, "key_id": s.key_id}
            for s in fx.stops
        ],
        "starts": [
            {"slot": s.slot, "keyboard": s.keyboard, "key_id": s.key_id,
             "pitch": s.pitch, "velocity": s.velocity}
            for s in fx.starts
        ],
        "captured": list(fx.captured),
        "released_captures": list(fx.released_captures),
    }


def _normalise_effects(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Round-trip stored effects so comparison uses plain JSON types."""
    return json.loads(canonical(raw))


@dataclass
class ShowRuntime:
    show_id: int
    n_slots: int
    generation: int
    synth_id: str
    engine: SlotMachine = field(init=False)
    last_seq: Dict[str, int] = field(default_factory=dict)
    accepted_events: int = 0
    last_event_id: int = 0
    issued: int = 0
    confirmed: int = 0

    def __post_init__(self) -> None:
        self.engine = SlotMachine(self.n_slots)


# ---------------------------------------------------------------------------
# request validation
# ---------------------------------------------------------------------------
ALLOWED = {
    "press": {"keyboard", "seq", "type", "key_id", "pitch", "velocity"},
    "release": {"keyboard", "seq", "type", "key_id"},
    "sustain": {"keyboard", "seq", "type", "down"},
    "sostenuto": {"keyboard", "seq", "type", "down"},
}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_event(body: Any) -> Tuple[str, str, int, Dict[str, Any], str]:
    """Validate an event envelope and return (type, kb, seq, params, payload)."""
    if not isinstance(body, dict):
        raise ApiError(400, "E_VALIDATION", "event body must be a JSON object")
    kind = body.get("type")
    if kind not in ALLOWED:
        raise ApiError(400, "E_VALIDATION",
                       "type must be one of press, release, sustain, sostenuto")
    extra = set(body) - ALLOWED[kind]
    if extra:
        raise ApiError(400, "E_VALIDATION",
                       f"unexpected field(s) for {kind}: {sorted(extra)}")
    kb = body.get("keyboard")
    if not isinstance(kb, str) or not kb:
        raise ApiError(400, "E_VALIDATION", "keyboard must be a non-empty string")
    seq = body.get("seq")
    if not _is_int(seq) or seq < 1:
        raise ApiError(400, "E_VALIDATION", "seq must be a positive integer")

    params: Dict[str, Any] = {}
    if kind == "press":
        key_id = body.get("key_id")
        pitch = body.get("pitch")
        velocity = body.get("velocity")
        if not _is_int(key_id) or key_id < 1:
            raise ApiError(400, "E_VALIDATION", "key_id must be a positive integer")
        if not _is_int(pitch) or not 0 <= pitch <= 127:
            raise ApiError(400, "E_VALIDATION", "pitch must be an integer 0..127")
        if not _is_int(velocity) or not 0 <= velocity <= 127:
            raise ApiError(400, "E_VALIDATION", "velocity must be an integer 0..127")
        params = {"key_id": key_id, "pitch": pitch, "velocity": velocity}
    elif kind == "release":
        key_id = body.get("key_id")
        if not _is_int(key_id) or key_id < 1:
            raise ApiError(400, "E_VALIDATION", "key_id must be a positive integer")
        params = {"key_id": key_id}
    else:
        down = body.get("down")
        if not isinstance(down, bool):
            raise ApiError(400, "E_VALIDATION", "down must be a boolean")
        params = {"down": down}

    payload = canonical({"type": kind, **params})
    return kind, kb, seq, params, payload


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------
class Store:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.shows: Dict[int, ShowRuntime] = {}
        self._load_all()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # -- transactions --------------------------------------------------------
    @contextmanager
    def _tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _show_runtime(self, show_id: int) -> ShowRuntime:
        runtime = self.shows.get(show_id)
        if runtime is None:
            raise ApiError(404, "E_UNKNOWN_SHOW", f"unknown show {show_id}")
        return runtime

    # -- startup -------------------------------------------------------------
    def _load_all(self) -> None:
        for row in self.conn.execute("SELECT * FROM shows ORDER BY id"):
            runtime = ShowRuntime(
                show_id=row["id"], n_slots=row["n_slots"],
                generation=row["generation"], synth_id=row["synth_id"])
            self._rebuild(runtime)
            self.shows[runtime.show_id] = runtime

    def _rebuild(self, runtime: ShowRuntime) -> None:
        engine = SlotMachine(runtime.n_slots)
        last_seq: Dict[str, int] = {}
        count = 0
        last_eid = 0
        rows = self.conn.execute(
            "SELECT * FROM events WHERE show_id=? ORDER BY id", (runtime.show_id,))
        for ev in rows:
            payload = json.loads(ev["payload"])
            kb = ev["keyboard"]
            kind = ev["kind"]
            if kind == "press":
                fx = engine.press(kb, payload["key_id"], payload["pitch"],
                                  payload["velocity"])
            elif kind == "release":
                _, fx = engine.release(kb, payload["key_id"])
            elif kind == "sustain":
                fx = engine.sustain_pedal(kb, payload["down"])
            elif kind == "sostenuto":
                fx = engine.sostenuto_pedal(kb, payload["down"])
            else:  # pragma: no cover - schema is internal
                raise RuntimeError(f"corrupt event kind {kind!r}")
            if _normalise_effects(effects_dict(fx)) != _normalise_effects(
                    json.loads(ev["effects"])):
                raise RuntimeError(
                    f"replay diverged at event {ev['id']} (show {runtime.show_id})")
            last_seq[kb] = max(last_seq.get(kb, 0), ev["seq"])
            count += 1
            last_eid = ev["id"]
        gen = self.conn.execute(
            "SELECT * FROM generations WHERE show_id=? AND generation=?",
            (runtime.show_id, runtime.generation)).fetchone()
        if gen is None:
            raise RuntimeError(f"missing generation row for show {runtime.show_id}")
        issued = self.conn.execute(
            "SELECT COUNT(*) FROM commands WHERE show_id=? AND generation=?",
            (runtime.show_id, runtime.generation)).fetchone()[0]
        runtime.engine = engine
        runtime.last_seq = last_seq
        runtime.accepted_events = count
        runtime.last_event_id = last_eid
        runtime.issued = issued
        runtime.confirmed = gen["confirmed"]
        if runtime.confirmed > runtime.issued:
            raise RuntimeError("confirmed prefix exceeds issued commands")

    def _reload_show(self, show_id: int) -> None:
        row = self.conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone()
        if row is None:  # pragma: no cover
            return
        runtime = ShowRuntime(show_id=row["id"], n_slots=row["n_slots"],
                              generation=row["generation"], synth_id=row["synth_id"])
        self._rebuild(runtime)
        self.shows[show_id] = runtime

    # -- shows ---------------------------------------------------------------
    def create_show(self, body: Any) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "E_VALIDATION", "body must be a JSON object")
        extra = set(body) - {"n_slots", "synth_id"}
        if extra:
            raise ApiError(400, "E_VALIDATION",
                           f"unexpected field(s): {sorted(extra)}")
        n_slots = body.get("n_slots")
        if not _is_int(n_slots) or n_slots < 1:
            raise ApiError(400, "E_VALIDATION", "n_slots must be a positive integer")
        synth_id = body.get("synth_id")
        if not isinstance(synth_id, str) or not synth_id:
            raise ApiError(400, "E_VALIDATION", "synth_id must be a non-empty string")
        with self.lock:
            with self._tx():
                cur = self.conn.execute(
                    "INSERT INTO shows(n_slots, generation, synth_id, created_at) "
                    "VALUES(?,?,?,?)", (n_slots, 1, synth_id, _now()))
                show_id = cur.lastrowid
                self.conn.execute(
                    "INSERT INTO generations(show_id, generation, synth_id, "
                    "confirmed, retired, created_at) VALUES(?,?,?,?,?,?)",
                    (show_id, 1, synth_id, 0, 0, _now()))
            self.shows[show_id] = ShowRuntime(
                show_id=show_id, n_slots=n_slots, generation=1, synth_id=synth_id)
        return {"show_id": show_id, "n_slots": n_slots, "generation": 1,
                "synth_id": synth_id}

    # -- events --------------------------------------------------------------
    def submit_event(self, show_id: int, body: Any) -> Tuple[str, bool]:
        """Return (response_json_text, replay_flag).  Raises ApiError."""
        kind, kb, seq, params, payload = parse_event(body)
        with self.lock:
            runtime = self._show_runtime(show_id)
            last = runtime.last_seq.get(kb, 0)
            if seq <= last:
                row = self.conn.execute(
                    "SELECT payload, response FROM events "
                    "WHERE show_id=? AND keyboard=? AND seq=?",
                    (show_id, kb, seq)).fetchone()
                if row is not None and row["payload"] == payload:
                    return row["response"], True
                raise ApiError(409, "E_SEQ_CONFLICT",
                               f"seq {seq} of keyboard {kb!r} was already accepted "
                               "with a different payload")
            if seq > last + 1:
                raise ApiError(409, "E_SEQ_JUMP",
                               f"seq {seq} of keyboard {kb!r} skips ahead; "
                               f"expected {last + 1}")

            engine = runtime.engine
            if kind == "press":
                if (kb, params["key_id"]) in engine.voices:
                    raise ApiError(409, "E_KEY_ID_REUSED",
                                   f"key_id {params['key_id']} was already used "
                                   f"on keyboard {kb!r}")
            elif kind == "release":
                voice = engine.voices.get((kb, params["key_id"]))
                if voice is None:
                    raise ApiError(422, "E_NO_SUCH_KEY",
                                   f"no keystroke {params['key_id']} on keyboard {kb!r}")
                if voice.state == "released":
                    raise ApiError(409, "E_ALREADY_RELEASED",
                                   f"keystroke {params['key_id']} on keyboard {kb!r} "
                                   "was already released")
            # pedals have no semantic precondition beyond a valid envelope

            try:
                with self._tx():
                    if kind == "press":
                        fx = engine.press(kb, params["key_id"], params["pitch"],
                                          params["velocity"])
                        status = "press"
                    elif kind == "release":
                        result, fx = engine.release(kb, params["key_id"])
                        status = ("release_stolen" if result == "stolen"
                                  else "release")
                    else:
                        was_changed = _pedal_changed(runtime, kb, kind, params["down"])
                        if kind == "sustain":
                            fx = engine.sustain_pedal(kb, params["down"])
                        else:
                            fx = engine.sostenuto_pedal(kb, params["down"])
                        if fx.stops or fx.captured or fx.released_captures:
                            status = "pedal"
                        elif was_changed:
                            status = "pedal"
                        else:
                            status = "pedal_unchanged"
                    contents: List[Dict[str, Any]] = []
                    number = runtime.issued
                    for stop in fx.stops:
                        number += 1
                        contents.append(self._stop_command(runtime, number, stop))
                    for start in fx.starts:
                        number += 1
                        contents.append(self._start_command(runtime, number, start))
                    eff = effects_dict(fx)
                    response: Dict[str, Any] = {
                        "accepted": True,
                        "show_id": show_id,
                        "keyboard": kb,
                        "seq": seq,
                        "event": kind,
                        "status": status,
                        "generation": runtime.generation,
                        "effects": eff,
                        "commands": [c["number"] for c in contents],
                    }
                    if fx.starts:
                        response["slot"] = fx.starts[0].slot
                    elif fx.stops:
                        response["slot"] = fx.stops[0].slot
                    text = json.dumps(response, ensure_ascii=False)
                    cur = self.conn.execute(
                        "INSERT INTO events(show_id, keyboard, seq, kind, payload, "
                        "response, effects, created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (show_id, kb, seq, kind, payload, text,
                         json.dumps(eff, ensure_ascii=False), _now()))
                    event_id = cur.lastrowid
                    for content in contents:
                        self.conn.execute(
                            "INSERT INTO commands(show_id, generation, number, "
                            "content, event_id, restore, created_at) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (show_id, content["generation"], content["number"],
                             json.dumps(content, ensure_ascii=False), event_id, 0,
                             _now()))
                    runtime.issued = number
                runtime.last_seq[kb] = seq
                runtime.accepted_events += 1
                runtime.last_event_id = event_id
                return text, False
            except Exception:
                self._reload_show(show_id)
                raise

    def _start_command(self, runtime: ShowRuntime, number: int,
                       start: Start) -> Dict[str, Any]:
        return {
            "generation": runtime.generation,
            "number": number,
            "kind": "start",
            "slot": start.slot,
            "keyboard": start.keyboard,
            "key_id": start.key_id,
            "pitch": start.pitch,
            "velocity": start.velocity,
        }

    def _stop_command(self, runtime: ShowRuntime, number: int,
                      stop: Stop) -> Dict[str, Any]:
        return {
            "generation": runtime.generation,
            "number": number,
            "kind": "stop",
            "slot": stop.slot,
            "keyboard": stop.keyboard,
            "key_id": stop.key_id,
        }

    # -- reads ---------------------------------------------------------------
    def get_state(self, show_id: int) -> Dict[str, Any]:
        with self.lock:
            runtime = self._show_runtime(show_id)
            engine = runtime.engine
            slots = []
            for sid in range(1, runtime.n_slots + 1):
                voice = engine.slots[sid].voice
                slots.append({
                    "slot": sid,
                    "occupied": voice is not None,
                    "voice": None if voice is None else {
                        "keyboard": voice.keyboard,
                        "key_id": voice.key_id,
                        "key_state": voice.state,
                        "pitch": voice.pitch,
                        "velocity": voice.velocity,
                        "captured": voice.captured,
                    },
                })
            pedals = {}
            captured = {}
            for kb in engine.sustain:
                pedals[kb] = {
                    "sustain": bool(engine.sustain.get(kb, False)),
                    "sostenuto": bool(engine.sostenuto.get(kb, False)),
                }
                captured[kb] = list(engine.captured.get(kb, []))
            keyboards = {
                kb: {"last_seq": seq}
                for kb, seq in sorted(runtime.last_seq.items())
            }
            last_cmd = self.conn.execute(
                "SELECT content FROM commands WHERE show_id=? AND generation=? "
                "ORDER BY number DESC LIMIT 1",
                (show_id, runtime.generation)).fetchone()
            return {
                "show_id": show_id,
                "n_slots": runtime.n_slots,
                "generation": runtime.generation,
                "synth_id": runtime.synth_id,
                "controller": {
                    "accepted_events": runtime.accepted_events,
                    "last_event_id": runtime.last_event_id,
                    "slots": slots,
                    "pedals": {kb: {**pedals[kb],
                                    "captured_key_ids": captured[kb]}
                               for kb in pedals},
                    "keyboards": keyboards,
                },
                "synth_confirmation": {
                    "generation": runtime.generation,
                    "synth_id": runtime.synth_id,
                    "issued": runtime.issued,
                    "confirmed": runtime.confirmed,
                    "unconfirmed": runtime.issued - runtime.confirmed,
                    "last_command": (json.loads(last_cmd["content"])
                                     if last_cmd else None),
                },
            }

    def synth_pull(self, show_id: int, synth_id: str,
                   generation: Optional[int]) -> Dict[str, Any]:
        with self.lock:
            runtime = self._show_runtime(show_id)
            self._check_binding(runtime, synth_id, generation)
            rows = self.conn.execute(
                "SELECT number, content FROM commands "
                "WHERE show_id=? AND generation=? AND number>? ORDER BY number",
                (show_id, runtime.generation, runtime.confirmed)).fetchall()
            return {
                "show_id": show_id,
                "generation": runtime.generation,
                "synth_id": runtime.synth_id,
                "confirmed": runtime.confirmed,
                "issued": runtime.issued,
                "commands": [json.loads(r["content"]) for r in rows],
            }

    def synth_ack(self, show_id: int, synth_id: str, body: Any) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "E_VALIDATION", "body must be a JSON object")
        extra = set(body) - {"generation", "through"}
        if extra:
            raise ApiError(400, "E_VALIDATION",
                           f"unexpected field(s): {sorted(extra)}")
        generation = body.get("generation")
        if not _is_int(generation):
            raise ApiError(400, "E_VALIDATION", "generation must be an integer")
        through = body.get("through")
        if not _is_int(through) or through < 0:
            raise ApiError(400, "E_VALIDATION",
                           "through must be a non-negative integer")
        with self.lock:
            runtime = self._show_runtime(show_id)
            self._check_binding(runtime, synth_id, generation)
            if through > runtime.issued:
                raise ApiError(409, "E_ACK_BEYOND_ISSUED",
                               f"through {through} exceeds issued {runtime.issued}")
            if through > runtime.confirmed:
                try:
                    with self._tx():
                        self.conn.execute(
                            "UPDATE generations SET confirmed=? "
                            "WHERE show_id=? AND generation=?",
                            (through, show_id, runtime.generation))
                        runtime.confirmed = through
                except Exception:
                    self._reload_show(show_id)
                    raise
            # A repeated ack of the same prefix is idempotent.
            return {"show_id": show_id, "generation": runtime.generation,
                    "synth_id": runtime.synth_id,
                    "confirmed": runtime.confirmed, "issued": runtime.issued}

    def swap(self, show_id: int, body: Any) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise ApiError(400, "E_VALIDATION", "body must be a JSON object")
        extra = set(body) - {"generation", "new_synth_id"}
        if extra:
            raise ApiError(400, "E_VALIDATION",
                           f"unexpected field(s): {sorted(extra)}")
        generation = body.get("generation")
        if not _is_int(generation):
            raise ApiError(400, "E_VALIDATION", "generation must be an integer")
        new_synth_id = body.get("new_synth_id")
        if not isinstance(new_synth_id, str) or not new_synth_id:
            raise ApiError(400, "E_VALIDATION",
                           "new_synth_id must be a non-empty string")
        with self.lock:
            runtime = self._show_runtime(show_id)
            if generation != runtime.generation:
                raise ApiError(409, "E_SWAP_GENERATION_MISMATCH",
                               f"expected current generation {runtime.generation}, "
                               f"got {generation}")
            if new_synth_id == runtime.synth_id:
                raise ApiError(409, "E_SWAP_SAME_SYNTH",
                               "new_synth_id must name a different machine")
            new_generation = runtime.generation + 1
            # Voices actually sounding right now, ascending slot order.
            sounding = [(sid, runtime.engine.slots[sid].voice)
                        for sid in range(1, runtime.n_slots + 1)
                        if runtime.engine.slots[sid].voice is not None]
            try:
                with self._tx():
                    self.conn.execute(
                        "INSERT INTO generations(show_id, generation, synth_id, "
                        "confirmed, retired, created_at) VALUES(?,?,?,?,?,?)",
                        (show_id, new_generation, new_synth_id, 0, 0, _now()))
                    self.conn.execute(
                        "UPDATE generations SET retired=1 "
                        "WHERE show_id=? AND generation=?",
                        (show_id, runtime.generation))
                    self.conn.execute(
                        "INSERT INTO swaps(show_id, from_generation, to_generation, "
                        "new_synth_id, at_event_id, created_at) VALUES(?,?,?,?,?,?)",
                        (show_id, runtime.generation, new_generation, new_synth_id,
                         runtime.last_event_id, _now()))
                    restore: List[Dict[str, Any]] = []
                    for number, (sid, voice) in enumerate(sounding, start=1):
                        assert voice is not None
                        content = {
                            "generation": new_generation,
                            "number": number,
                            "kind": "start",
                            "slot": sid,
                            "keyboard": voice.keyboard,
                            "key_id": voice.key_id,
                            "pitch": voice.pitch,
                            "velocity": voice.velocity,
                        }
                        restore.append(content)
                        self.conn.execute(
                            "INSERT INTO commands(show_id, generation, number, "
                            "content, event_id, restore, created_at) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (show_id, new_generation, number,
                             json.dumps(content, ensure_ascii=False), None, 1,
                             _now()))
                    self.conn.execute(
                        "UPDATE shows SET generation=?, synth_id=? WHERE id=?",
                        (new_generation, new_synth_id, show_id))
                    runtime.generation = new_generation
                runtime.synth_id = new_synth_id
                old_generation = new_generation - 1
                runtime.issued = len(restore)
                runtime.confirmed = 0
                return {
                    "show_id": show_id,
                    "previous_generation": old_generation,
                    "generation": new_generation,
                    "synth_id": new_synth_id,
                    "n_slots": runtime.n_slots,
                    "restored": restore,
                }
            except Exception:
                self._reload_show(show_id)
                raise

    def _check_binding(self, runtime: ShowRuntime, synth_id: str,
                       generation: Optional[int]) -> None:
        if generation != runtime.generation or synth_id != runtime.synth_id:
            raise ApiError(
                410, "E_STALE_SYNTH",
                f"synth {synth_id!r} generation {generation} is not the current "
                f"binding (generation {runtime.generation}, synth "
                f"{runtime.synth_id!r})")

    # -- controller-side inspection -----------------------------------------
    def list_commands(self, show_id: int, generation: int,
                      after: int) -> Dict[str, Any]:
        with self.lock:
            self._show_runtime(show_id)
            gen = self.conn.execute(
                "SELECT 1 FROM generations WHERE show_id=? AND generation=?",
                (show_id, generation)).fetchone()
            if gen is None:
                raise ApiError(404, "E_UNKNOWN_GENERATION",
                               f"show {show_id} has no generation {generation}")
            rows = self.conn.execute(
                "SELECT number, content FROM commands "
                "WHERE show_id=? AND generation=? AND number>? ORDER BY number",
                (show_id, generation, after)).fetchall()
            return {"show_id": show_id, "generation": generation,
                    "commands": [json.loads(r["content"]) for r in rows]}

    def list_events(self, show_id: int, after: int, limit: int) -> Dict[str, Any]:
        with self.lock:
            runtime = self._show_runtime(show_id)
            rows = self.conn.execute(
                "SELECT id, keyboard, seq, kind, payload, response, effects "
                "FROM events WHERE show_id=? AND id>? ORDER BY id LIMIT ?",
                (show_id, after, limit)).fetchall()
            return {
                "show_id": show_id,
                "events": [{
                    "id": r["id"], "keyboard": r["keyboard"], "seq": r["seq"],
                    "kind": r["kind"],
                    "payload": json.loads(r["payload"]),
                    "effects": json.loads(r["effects"]),
                } for r in rows],
            }

    def list_generations(self, show_id: int) -> Dict[str, Any]:
        with self.lock:
            runtime = self._show_runtime(show_id)
            rows = self.conn.execute(
                "SELECT * FROM generations WHERE show_id=? ORDER BY generation",
                (show_id,)).fetchall()
            return {"show_id": show_id,
                    "generations": [{
                        "generation": r["generation"],
                        "synth_id": r["synth_id"],
                        "confirmed": r["confirmed"],
                        "retired": bool(r["retired"]),
                        "issued": self.conn.execute(
                            "SELECT COUNT(*) FROM commands WHERE show_id=? "
                            "AND generation=?",
                            (show_id, r["generation"])).fetchone()[0],
                    } for r in rows]}


def _pedal_changed(runtime: ShowRuntime, kb: str, kind: str, down: bool) -> bool:
    """Whether this pedal event differs from the engine's current state.

    ``Engine`` ignores same-state pedal events; this helper lets the service
    label them without mutating anything.
    """
    if kind == "sustain":
        return bool(runtime.engine.sustain.get(kb, False)) != down
    return bool(runtime.engine.sostenuto.get(kb, False)) != down
