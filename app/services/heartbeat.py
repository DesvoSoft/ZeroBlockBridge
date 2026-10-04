import logging
import re
import time
import threading
from collections.abc import Callable
from typing import Optional

from app.core.server_events import ServerEvent
from app.core.protocols import EventEmitterProtocol, ServerRunnerProtocol

logger = logging.getLogger(__name__)

# Reply to the `list` probe across vanilla/Paper/Bukkit formats:
#   "There are 0 of a max of 20 players online:"   (1.13+)
#   "There are 0/20 players online:"                (older / Bukkit)
#   "There are 0 out of maximum 20 players online." (legacy Paper)
# A loose substring like "There are" also matched unrelated output (plugin
# and chat lines) and could mark an unanswered probe as answered.
PLAYER_LIST_REPLY_RE = re.compile(r"There are \d+\D.*players online")

# Console lines ZBB writes itself (the echo of a sent command, watchdog and
# system notices). They are not output of the server process: counting them
# as such let the probe's own "> list" echo reset the silence timer.
_MAIN_THREAD_TAG = "[Server thread/"
_SPARK_MARKER = "[\u26a1]"
_OWN_LINE_PREFIXES = ("> ", "[Watchdog]", "[System]", "[ZBBManager]", "[Security]", "[Error]",
                      "[Warning]", "[UI]", "[ModInstall]")


class HeartbeatMonitor:
    """Periodically checks server responsiveness by sending `list` and awaiting a reply.

    If the server is silent for `suspect_after` seconds, sends a probe.
    If the probe gets no response within `probe_timeout` seconds, classifies the
    server as a zombie and emits ZOMBIE_DETECTED.

    Call observe_line(line) from the console callback to feed lines in.
    """

    def __init__(self, event_emitter: EventEmitterProtocol, server_runner_getter: Callable[[], Optional[ServerRunnerProtocol]],
                 check_interval: int = 60, suspect_after: int = 300, probe_timeout: int = 15):
        self._events = event_emitter
        self._get_runner = server_runner_getter
        self._check_interval = check_interval
        self._suspect_after = suspect_after
        self._probe_timeout = probe_timeout
        self._lock = threading.Lock()
        self._last_output = time.time()
        self._last_probe = 0.0
        self._last_response = 0.0
        self._last_check = 0.0
        self._running = False
        self._waiting_for_probe = False

        self._events.subscribe(ServerEvent.CONSOLE_LINE, self.observe_line)

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False
        self._events.unsubscribe(ServerEvent.CONSOLE_LINE, self.observe_line)

    def observe_line(self, line: str) -> None:
        if not isinstance(line, str) or line.startswith(_OWN_LINE_PREFIXES) or _SPARK_MARKER in line:
            # spark answers ZBB's once-a-minute poll from its own worker
            # thread, hung server or not: counting those lines as output
            # would keep the silence timer from ever reaching a probe.
            return
        with self._lock:
            if not self._running: return
            now = time.time()
            self._last_output = now
            # A probe is answered by the `list` reply, or by any line the
            # server's main thread logs while it is pending: that thread is
            # the one a zombie has stuck. Requiring the English reply alone
            # killed healthy servers whose plugin or locale rewords it. Lines
            # from other threads (async chat, netty) prove nothing.
            if PLAYER_LIST_REPLY_RE.search(line) or (self._waiting_for_probe and _MAIN_THREAD_TAG in line):
                self._last_response = now
                self._waiting_for_probe = False

    def tick(self, now: float) -> None:
        # Decide under the lock; emit/send_command outside it. send_command echoes
        # the command as CONSOLE_LINE, which re-enters observe_line -> self._lock
        # (non-reentrant) and deadlocks the tick thread, then freezes any thread
        # that later emits CONSOLE_LINE (e.g. UI stop button).
        probe_silence = None
        zombie_silence = None
        runner = None
        with self._lock:
            if not self._running:
                return

            runner = self._get_runner()
            if not runner or not runner.running:
                return

            if self._waiting_for_probe:
                if now - self._last_probe >= self._probe_timeout:
                    if self._last_response < self._last_probe:
                        zombie_silence = now - self._last_output
                    self._waiting_for_probe = False
            elif now - self._last_check >= self._check_interval:
                self._last_check = now
                silence = now - self._last_output
                if silence >= self._suspect_after:
                    probe_silence = silence
                    self._last_probe = now
                    self._waiting_for_probe = True

        if zombie_silence is not None:
            logger.warning("Heartbeat: zombie detected (no response to probe)")
            self._events.emit(ServerEvent.ZOMBIE_DETECTED, {"silence_seconds": zombie_silence})
        if probe_silence is not None:
            logger.info("Heartbeat: server silent for %.0fs, sending probe", probe_silence)
            runner.send_command("list")
