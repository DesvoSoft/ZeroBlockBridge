"""Per-server player history: first/last seen and total playtime.

Stored as servers/<name>/zbb_player_history.json:
    {"Steve": {"first_seen": iso, "last_seen": iso, "playtime_seconds": int}}

PlayerHistoryTracker listens to PLAYER_LIST snapshots (joins and leaves are
the diff between consecutive snapshots) and closes every open session when
the server stops, so playtime survives crashes and "stop" without a logged
"left the game" line.
"""

import datetime
import json
import logging
import os
import threading
from typing import Callable, Optional

from app.core.constants import SERVERS_DIR, atomic_write_json
from app.core.server_events import ServerEvent

logger = logging.getLogger(__name__)

HISTORY_FILE = "zbb_player_history.json"


def _iso(ts: datetime.datetime) -> str:
    return ts.replace(microsecond=0).isoformat()


def history_path(server_name: str) -> str:
    return os.path.join(SERVERS_DIR, server_name, HISTORY_FILE)


def _read_history(server_name: str) -> tuple[dict, bool]:
    """(records, readable). `readable` is False only when the file exists
    but cannot be read right now (a lock): saving then would replace the
    whole history with this session's records."""
    path = history_path(server_name)
    if not os.path.exists(path):
        return {}, True
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except OSError as exc:
        logger.warning("Player history for %s is unreadable right now: %s", server_name, exc)
        return {}, False
    except json.JSONDecodeError as exc:
        logger.warning("Player history for %s is corrupt, starting over: %s", server_name, exc)
        return {}, True
    if not isinstance(data, dict):
        return {}, True
    # Hand-edited files: keep only well-formed records.
    return {name: record for name, record in data.items() if isinstance(record, dict)}, True


def load_history(server_name: str) -> dict:
    return _read_history(server_name)[0]


class PlayerHistory:
    """Session bookkeeping for one server; not thread-safe on its own
    (the tracker serializes access)."""

    def __init__(self, server_name: str):
        self.server_name = server_name
        self.records, self._readable = _read_history(server_name)
        self._open: dict[str, datetime.datetime] = {}

    def join(self, name: str, now: datetime.datetime) -> None:
        record = self.records.setdefault(name, {"first_seen": _iso(now), "playtime_seconds": 0})
        record["last_seen"] = _iso(now)
        self._open.setdefault(name, now)

    def leave(self, name: str, now: datetime.datetime) -> None:
        started = self._open.pop(name, None)
        record = self.records.get(name)
        if record is None:
            return
        record["last_seen"] = _iso(now)
        if started is not None:
            # max(0): a clock change (DST fall-back) must not subtract playtime.
            elapsed = max(0.0, (now - started).total_seconds())
            record["playtime_seconds"] = int(record.get("playtime_seconds", 0) + elapsed)

    def checkpoint(self, now: datetime.datetime) -> bool:
        """Bank the playtime of sessions still open and restart their clocks.
        True when something was banked. Without this an app kill (or a power
        cut) lost the whole session of everyone online."""
        if not self._open:
            return False
        for name, started in list(self._open.items()):
            record = self.records.get(name)
            if record is None:
                continue
            elapsed = max(0.0, (now - started).total_seconds())
            record["playtime_seconds"] = int(record.get("playtime_seconds", 0) + elapsed)
            record["last_seen"] = _iso(now)
            self._open[name] = now
        return True

    def leave_all(self, now: datetime.datetime) -> None:
        for name in list(self._open):
            self.leave(name, now)

    def _merge_stored(self) -> bool:
        """The file was locked when this session started: read it now and
        fold the stored records under this session's. False while still locked."""
        stored, readable = _read_history(self.server_name)
        if not readable:
            return False
        for name, old in stored.items():
            new = self.records.get(name)
            if new is None:
                self.records[name] = old
                continue
            new["first_seen"] = old.get("first_seen") or new.get("first_seen")
            new["playtime_seconds"] = int(new.get("playtime_seconds", 0)) + int(old.get("playtime_seconds", 0) or 0)
        self._readable = True
        return True

    def save(self) -> None:
        if not self._readable and not self._merge_stored():
            return
        try:
            atomic_write_json(history_path(self.server_name), self.records, indent=2)
        except OSError as exc:
            logger.warning("Failed to save player history for %s: %s", self.server_name, exc)


class PlayerHistoryTracker:
    def __init__(self, event_bus, get_server_name: Callable[[], Optional[str]],
                 clock: Callable[[], datetime.datetime] = datetime.datetime.now):
        # Init all state before subscribing (events may arrive immediately).
        self._events = event_bus
        self._get_server_name = get_server_name
        self._clock = clock
        self._lock = threading.Lock()
        self._history: Optional[PlayerHistory] = None
        self._online: set[str] = set()
        self._last_checkpoint: Optional[datetime.datetime] = None
        event_bus.subscribe(ServerEvent.PLAYER_LIST, self._on_player_list)
        event_bus.subscribe(ServerEvent.STOPPED, self._on_stopped)

    def stop(self) -> None:
        self._events.unsubscribe(ServerEvent.PLAYER_LIST, self._on_player_list)
        self._events.unsubscribe(ServerEvent.STOPPED, self._on_stopped)
        self._on_stopped()

    CHECKPOINT_SECONDS = 300

    def checkpoint(self) -> None:
        """Called from the scheduler tick; saves at most every CHECKPOINT_SECONDS."""
        with self._lock:
            if self._history is None or not self._online:
                return
            now = self._clock()
            if (self._last_checkpoint is not None
                    and (now - self._last_checkpoint).total_seconds() < self.CHECKPOINT_SECONDS):
                return
            self._last_checkpoint = now
            if self._history.checkpoint(now):
                self._history.save()

    def _history_for_current(self) -> Optional[PlayerHistory]:
        server = self._get_server_name()
        if not server:
            return None
        if self._history is None or self._history.server_name != server:
            self._history = PlayerHistory(server)
            self._online = set()
        return self._history

    def _on_player_list(self, players) -> None:
        with self._lock:
            history = self._history_for_current()
            if history is None:
                return
            now = self._clock()
            current = set(players or [])
            for name in current - self._online:
                history.join(name, now)
            for name in self._online - current:
                history.leave(name, now)
            self._online = current
            history.save()

    def _on_stopped(self, _data=None) -> None:
        with self._lock:
            if self._history is None or not self._online:
                self._online = set()
                return
            self._history.leave_all(self._clock())
            self._online = set()
            self._history.save()
