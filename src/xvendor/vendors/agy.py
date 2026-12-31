import json
import sqlite3

from xvendor.events import Event
from xvendor.isolation import state_dir


def _load(line: str) -> dict | None:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        value |= (buf[i] & 0x7F) << shift
        i += 1
        if buf[i - 1] < 0x80:
            return value, i
        shift += 7


def _field(buf: bytes, number: int) -> bytes:
    """The first length-delimited field with this number in a protobuf message; IndexError when there is none."""
    i = 0
    while True:
        key, i = _varint(buf, i)
        wire = key & 7
        if wire == 0:
            _, i = _varint(buf, i)
            continue
        if wire == 2:
            size, i = _varint(buf, i)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError(f"unexpected wire type {wire}")
        if wire == 2 and key >> 3 == number:
            return buf[i : i + size]
        i += size


def _generations(session: str, after: int) -> list[tuple[int, bytes]]:
    """(idx, data) of the answers agy recorded in the conversation's database past row `after`; [] when unreadable."""
    db = state_dir("agy") / "conversations" / f"{session}.db"
    # without a -wal file agy has the database closed: immutable keeps sqlite from leaving -wal and -shm files behind
    mode = "mode=ro" if db.with_name(f"{db.name}-wal").exists() else "immutable=1"
    try:
        con = sqlite3.connect(f"{db.as_uri()}?{mode}", uri=True)
        try:
            return con.execute("SELECT idx, data FROM gen_metadata WHERE idx > ? ORDER BY idx", (after,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []


class AgyVendor:
    name = "agy"

    def __init__(self):
        self._last_idx = -1  # last answer recorded before this round

    def build(
        self,
        round: int,
        session: str | None,
        prompt: str,
        profile: str | None,
        mode: str = "read",
        model: str | None = None,
    ) -> list[str]:
        if profile:
            raise ValueError("--profile is only supported for codex")
        argv = ["agy", "-p", prompt, "--output-format", "stream-json", "--dangerously-skip-permissions"]
        if model:
            # every round: a resumed conversation without it runs settings.json's model (1.6.7, 2026-12-31)
            argv += ["--model", model]
        if round > 1:
            self._last_idx = max((idx for idx, _ in _generations(session, -1)), default=-1)
            argv += ["--conversation", session]
        return argv

    def parse(self, line: str) -> Event | None:
        ev = _load(line)
        if ev is None:
            return None
        step = ev.get("step_update") or {}
        if ev.get("event") == "step_update" and step.get("step_type") == "tool" and step.get("state") == "ACTIVE":
            params = (step.get("tool_info") or {}).get("parameters") or {}
            text = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
            return Event("action", f"{step.get('tool_name')}  {text}")
        if ev.get("event") == "result":
            return Event("done", "")
        return None

    def model(self, session: str, since: int) -> str | None:
        """Model of the round's first answer (effort is part of the name), from agy's conversation database.
        The init event only repeats the --model argument, which can be an alias. The record is written when the
        answer ends, before the tool calls it asked for start; None until then."""
        for _, data in _generations(session, self._last_idx):
            try:
                return _field(_field(data, 1), 21).decode("utf-8") or None
            except (IndexError, ValueError):
                return None
        return None

    def result(self, lines: list[str]) -> tuple[str | None, str, bool]:
        session, response, ok = None, "", False
        for line in lines:
            ev = _load(line)
            if ev is None:
                continue
            if ev.get("event") == "init" and session is None:
                session = ev.get("conversation_id")
            elif ev.get("event") == "result":
                res = ev.get("result") or {}
                response = res.get("response") or ""
                ok = ok or res.get("status") == "SUCCESS"
        return session, response, ok

    def error(self, lines: list[str]) -> str | None:
        """The failure agy reports in its last result event (quota, 503, output token limit); its stderr is often empty."""
        error = None
        for line in lines:
            ev = _load(line)
            if ev is not None and ev.get("event") == "result":
                res = ev.get("result") or {}
                error = res.get("error") if res.get("status") != "SUCCESS" else None
        return error or None
