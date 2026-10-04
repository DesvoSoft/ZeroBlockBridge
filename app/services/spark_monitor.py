"""spark integration: real TPS, tick duration and CPU of the running server.

spark (https://spark.lucko.me) is a profiler mod/plugin: bundled with Paper
and Purpur since 1.21, installed as a jar on Fabric/Forge. When it is there,
ZBB sends `spark tps` once a minute and reads the reply from the console:

    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡] TPS from last 5s, 10s, 1m, 5m, 15m:
    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡]  20.0, 20.0, *20.0, *20.0, *20.0
    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡] Tick durations (min/med/95%ile/max ms) from last 10s, 1m:
    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡]  0.0/0.1/0.3/0.7;  0.0/0.1/0.5/52.2
    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡] CPU usage from last 10s, 1m, 15m:
    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡]  15%, 20%, 18%  (system)
    [12:00:00] [spark-worker-pool-1-thread-2/INFO]: [⚡]  0%, 0%, 0%  (process)

The polled exchange is hidden from the console panel (it still reaches the
server's own log). Without spark nothing is sent and nothing changes.
"""

import datetime
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from app.core.constants import SERVERS_DIR
from app.core.server_events import ServerEvent

logger = logging.getLogger(__name__)

SPARK_MARKER = "[⚡]"
POLL_COMMAND = "spark tps"
POLL_SECONDS = 60
# How long after a poll its echo and reply lines are kept out of the console.
REPLY_WINDOW_SECONDS = 6
# No parsed reply this long after the first poll: spark is not there.
PROBE_TIMEOUT_SECONDS = 20
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_REPORT_URL_RE = re.compile(r"https://spark\.lucko\.me/[A-Za-z0-9]+")
_BUNDLED_ENGINES = ("paper", "purpur")


@dataclass(frozen=True)
class SparkSample:
    time: datetime.datetime
    tps: float            # last 10 s
    tps_1m: float
    mspt_median: float    # last 10 s
    mspt_p95: float
    mspt_max: float
    cpu_process: float    # percent, last 10 s
    cpu_system: float


def _payload(line: str) -> str:
    """The part of a console line spark wrote (after its marker), stripped."""
    if SPARK_MARKER in line:
        line = line.split(SPARK_MARKER, 1)[1]
    line = line.strip()
    return line[2:].strip() if line.startswith("> ") else line


class SparkParser:
    """Feeds on console lines; returns a SparkSample when a `spark tps`
    reply has been read completely."""

    def __init__(self, clock: Callable[[], datetime.datetime] = datetime.datetime.now):
        self._clock = clock
        self._expect = None
        self._data: dict = {}

    def feed(self, line: str) -> Optional[SparkSample]:
        text = _payload(line)
        if not text:
            return None
        if text.startswith("TPS from last"):
            self._data, self._expect = {}, "tps"
        elif text.startswith("Tick durations"):
            self._expect = "mspt"
        elif text.startswith("CPU usage"):
            self._expect = "cpu"
        elif self._expect == "tps":
            numbers = [float(n) for n in _NUMBER_RE.findall(text)]
            if len(numbers) >= 3:
                self._data["tps"], self._data["tps_1m"] = numbers[1], numbers[2]
            self._expect = None
        elif self._expect == "mspt":
            numbers = [float(n) for n in _NUMBER_RE.findall(text.split(";")[0])]
            if len(numbers) >= 4:
                self._data["mspt_median"], self._data["mspt_p95"], self._data["mspt_max"] = numbers[1:4]
            self._expect = None
        elif self._expect == "cpu":
            numbers = [float(n) for n in _NUMBER_RE.findall(text)]
            if numbers and "(system)" in text:
                self._data["cpu_system"] = numbers[0]
            elif numbers and "(process)" in text:
                self._data["cpu_process"] = numbers[0]
                self._expect = None
                return self._finish()
        return None

    def _finish(self) -> Optional[SparkSample]:
        data, self._data = self._data, {}
        if "tps" not in data:
            return None
        return SparkSample(
            time=self._clock(), tps=data["tps"], tps_1m=data["tps_1m"],
            mspt_median=data.get("mspt_median", 0.0), mspt_p95=data.get("mspt_p95", 0.0),
            mspt_max=data.get("mspt_max", 0.0), cpu_process=data.get("cpu_process", 0.0),
            cpu_system=data.get("cpu_system", 0.0))


def spark_expected(server_name: str, meta: dict) -> bool:
    """Whether this server probably has spark: a spark jar in mods/ or
    plugins/, or an engine that bundles it (Paper/Purpur 1.21+)."""
    server_dir = os.path.join(SERVERS_DIR, server_name)
    for folder in ("mods", "plugins"):
        try:
            names = os.listdir(os.path.join(server_dir, folder))
        except OSError:
            continue
        if any(name.lower().startswith("spark") and name.lower().endswith(".jar") for name in names):
            return True
    engine = str(meta.get("type") or "").lower()
    if engine in _BUNDLED_ENGINES:
        parts = [int(n) for n in re.findall(r"\d+", str(meta.get("version") or ""))[:2]]
        return len(parts) == 2 and (parts[0] > 1 or parts[1] >= 21)
    return False


class SparkMonitor:
    def __init__(self, manager, get_meta: Callable[[str], dict], on_sample: Callable[[SparkSample], None],
                 clock: Callable[[], float] = time.time):
        # All state before subscribing: events can arrive immediately.
        self._manager = manager
        self._get_meta = get_meta
        self._on_sample = on_sample
        self._clock = clock
        self._lock = threading.Lock()
        self._parser = SparkParser()
        self._active: Optional[bool] = False    # None while probing
        self._first_poll = 0.0
        self._last_poll = 0.0
        self._hide_until = 0.0
        self.latest: Optional[SparkSample] = None
        self.profiling = False
        self.report_url: Optional[str] = None
        manager.events.subscribe(ServerEvent.READY, self._on_ready)
        manager.events.subscribe(ServerEvent.STOPPED, self._on_stopped)
        manager.events.subscribe(ServerEvent.CONSOLE_LINE, self._on_line)

    def stop(self) -> None:
        events = self._manager.events
        events.unsubscribe(ServerEvent.READY, self._on_ready)
        events.unsubscribe(ServerEvent.STOPPED, self._on_stopped)
        events.unsubscribe(ServerEvent.CONSOLE_LINE, self._on_line)

    # ------------------------------------------------------------------
    @property
    def active(self) -> bool:
        """spark answered on this run of the server."""
        return self._active is True

    def _on_ready(self, _data=None) -> None:
        server = self._manager.current_server
        expected = False
        if server:
            try:
                expected = spark_expected(server, self._get_meta(server) or {})
            except Exception as e:
                logger.debug("spark detection failed for %s: %s", server, e)
        with self._lock:
            self._parser = SparkParser()
            self._active = None if expected else False
            self._first_poll = self._last_poll = 0.0
            self.latest = None
            self.profiling = False
            self.report_url = None
        if expected:
            self._poll()

    def _on_stopped(self, _data=None) -> None:
        with self._lock:
            self._active = False
            self.profiling = False

    def _poll(self) -> None:
        now = self._clock()
        with self._lock:
            self._last_poll = now
            self._first_poll = self._first_poll or now
            self._hide_until = now + REPLY_WINDOW_SECONDS
        self._manager.send_command(POLL_COMMAND)

    def tick(self) -> None:
        """Called from the scheduler loop while the server runs."""
        now = self._clock()
        with self._lock:
            if self._active is False:
                return
            if self._active is None and now - self._first_poll > PROBE_TIMEOUT_SECONDS:
                logger.info("spark did not answer; TPS monitoring is off for this run")
                self._active = False
                return
            due = now - self._last_poll >= POLL_SECONDS
        if due:
            self._poll()

    def _on_line(self, line) -> None:
        if not isinstance(line, str):
            return
        if self.profiling or "spark.lucko.me" in line:
            match = _REPORT_URL_RE.search(line)
            if match:
                self.report_url = match.group(0)
                self.profiling = False
        if SPARK_MARKER not in line:
            return
        with self._lock:
            if self._active is False:
                return
            sample = self._parser.feed(line)
            if sample is not None:
                self._active = True
                self.latest = sample
        if sample is not None:
            self._on_sample(sample)

    def is_poll_noise(self, line: str) -> bool:
        """True for the echo and reply lines of ZBB's own `spark tps` poll,
        which the console panel leaves out. A `spark tps` the user types is
        shown: it falls outside the short window after a poll."""
        if not isinstance(line, str) or self._clock() > self._hide_until:
            return False
        return line == f"> {POLL_COMMAND}" or SPARK_MARKER in line

    # ------------------------------------------------------------------
    def start_profiler(self) -> bool:
        if not self.active or not self._manager.send_command("spark profiler start"):
            return False
        self.profiling, self.report_url = True, None
        return True

    def stop_profiler(self) -> bool:
        """Ends the profiler; spark uploads the report and prints its link."""
        return self.active and self._manager.send_command("spark profiler stop") is not False

    def health_report(self) -> bool:
        return self.active and self._manager.send_command("spark health") is not False
