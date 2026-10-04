"""Scheduled console commands: announcements, save-all, anything a server
admin would otherwise type on a timer.

Definitions live in the server's metadata.json under "scheduled_commands":

    {"id": "a1b2c3d4", "command": "say Restart at 03:00", "type": "interval",
     "interval_minutes": 30, "enabled": true}
    {"id": "e5f6a7b8", "command": "save-all", "type": "time",
     "time": "02:55", "enabled": true}

Only the definitions are persisted. When a task last ran is kept in memory
by ScheduledCommandRunner and counted from the moment the server became
ready: an "every 30 minutes" announcement must not fire the instant a
server that was off for two days starts.
"""

import datetime
import logging
import threading
import uuid
from typing import Optional

from app.core.logic import get_server_meta, parse_restart_time, update_server_meta
from app.core.server_events import ServerEvent
from app.services.sanitizer import describe_blocked, is_safe_command

logger = logging.getLogger(__name__)

META_KEY = "scheduled_commands"
MAX_TASKS = 50
MAX_COMMAND_LENGTH = 256
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 7 * 24 * 60
# A daily task fires when a check lands in this window after its time. The
# scheduler checks every AppConfig.SCHEDULER_CHECK_INTERVAL (30 s).
TIME_WINDOW_SECONDS = 120


class ScheduledCommandError(ValueError):
    """A task definition is not valid (message is user-facing)."""


def normalize_task(raw: dict) -> dict:
    """A clean task dict from user input. Raises ScheduledCommandError."""
    if not isinstance(raw, dict):
        raise ScheduledCommandError("Invalid task.")
    command = " ".join(str(raw.get("command", "")).split())
    if command.startswith("/"):
        command = command[1:].lstrip()
    if not command:
        raise ScheduledCommandError("Enter a command.")
    if len(command) > MAX_COMMAND_LENGTH:
        raise ScheduledCommandError(f"The command is too long (max {MAX_COMMAND_LENGTH} characters).")
    safe, reason = is_safe_command(command)
    if not safe:
        raise ScheduledCommandError(describe_blocked(command, reason))

    task = {
        "id": str(raw.get("id") or uuid.uuid4().hex[:8]),
        "command": command,
        "enabled": bool(raw.get("enabled", True)),
    }
    if raw.get("type") == "time":
        parsed = parse_restart_time(raw.get("time"))
        if parsed is None:
            raise ScheduledCommandError("Use a time of day in 24-hour HH:MM format, e.g. 18:30.")
        task.update(type="time", time=f"{parsed[0]:02d}:{parsed[1]:02d}")
    else:
        try:
            minutes = int(str(raw.get("interval_minutes", "")).strip())
        except ValueError:
            raise ScheduledCommandError("The interval must be a whole number of minutes.") from None
        if not MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
            raise ScheduledCommandError(
                f"The interval must be between {MIN_INTERVAL_MINUTES} minute and 7 days.")
        task.update(type="interval", interval_minutes=minutes)
    return task


def describe_schedule(task: dict) -> str:
    """"Every 30 min" / "Every 2 h" / "Daily at 18:30"."""
    if task.get("type") == "time":
        return f"Daily at {task.get('time', '?')}"
    minutes = int(task.get("interval_minutes", 0) or 0)
    if minutes and minutes % 60 == 0:
        return f"Every {minutes // 60} h"
    return f"Every {minutes} min"


def load_tasks(server_name: str) -> list[dict]:
    """Valid stored tasks; anything malformed (hand-edited file) is skipped."""
    stored = get_server_meta(server_name).get(META_KEY)
    if not isinstance(stored, list):
        return []
    tasks = []
    for raw in stored[:MAX_TASKS]:
        try:
            tasks.append(normalize_task(raw))
        except ScheduledCommandError as e:
            logger.warning("Ignoring invalid scheduled command for %s: %s", server_name, e)
    return tasks


def save_tasks(server_name: str, tasks: list[dict]) -> list[dict]:
    """Validate and persist the full task list. Raises ScheduledCommandError."""
    if len(tasks) > MAX_TASKS:
        raise ScheduledCommandError(f"At most {MAX_TASKS} scheduled commands per server.")
    clean = [normalize_task(task) for task in tasks]
    if not update_server_meta(server_name, {META_KEY: clean}):
        raise ScheduledCommandError("Could not save the scheduled commands.")
    return clean


def is_due(task: dict, now: datetime.datetime, last_run: Optional[datetime.datetime],
           baseline: datetime.datetime) -> bool:
    """Whether `task` should run at `now`. `baseline` is when the server
    became ready; `last_run` is this session's last run of the task."""
    if not task.get("enabled", True):
        return False
    if task["type"] == "interval":
        since = last_run or baseline
        return (now - since).total_seconds() >= task["interval_minutes"] * 60
    hour, minute = parse_restart_time(task["time"])
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    late = (now - target).total_seconds()
    if not 0 <= late < TIME_WINDOW_SECONDS:
        return False
    return last_run is None or last_run < target


class ScheduledCommandRunner:
    """Runs the due tasks of the running server. tick() is called from the
    scheduler loop; everything else is bookkeeping."""

    def __init__(self, manager, clock=datetime.datetime.now):
        # All state before subscribing: events can arrive immediately.
        self._manager = manager
        self._clock = clock
        self._lock = threading.Lock()
        self._server: Optional[str] = None
        self._baseline: Optional[datetime.datetime] = None
        self._last_run: dict[str, datetime.datetime] = {}
        manager.events.subscribe(ServerEvent.READY, self._on_ready)
        manager.events.subscribe(ServerEvent.STOPPED, self._on_stopped)

    def stop(self) -> None:
        self._manager.events.unsubscribe(ServerEvent.READY, self._on_ready)
        self._manager.events.unsubscribe(ServerEvent.STOPPED, self._on_stopped)

    def _on_ready(self, _data=None) -> None:
        with self._lock:
            self._server = self._manager.current_server
            self._baseline = self._clock()
            self._last_run = {}

    def _on_stopped(self, _data=None) -> None:
        with self._lock:
            self._baseline = None
            self._last_run = {}

    def tick(self) -> list[str]:
        """Send every due command. Returns the commands sent."""
        manager = self._manager
        server = manager.current_server
        with self._lock:
            # Not before READY: commands typed into a booting server are lost
            # or queue up behind world loading.
            if not server or self._baseline is None or server != self._server:
                return []
            baseline = self._baseline
            last_run = dict(self._last_run)
        now = self._clock()
        sent = []
        for task in load_tasks(server):
            if not is_due(task, now, last_run.get(task["id"]), baseline):
                continue
            with self._lock:
                self._last_run[task["id"]] = now
            if manager.send_command(task["command"]) is False:
                logger.warning("Scheduled command not accepted by %s: %s", server, task["command"])
                continue
            logger.info("Scheduled command sent to %s: %s", server, task["command"])
            manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Scheduled command ({describe_schedule(task)}).")
            sent.append(task["command"])
        return sent
