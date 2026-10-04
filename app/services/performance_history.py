"""Rolling performance history of the running server: memory, players online
and lag warnings.

Built only from what ZBB already observes (process memory, the player set,
the lag monitor's LAG_SPIKE event). Nothing is sent to the server and the
console stays clean, so it works on every Minecraft version and engine.

Kept in memory for the app session: SAMPLE_CAPACITY samples at the scheduler
cadence (30 s) is 24 hours.
"""

import datetime
import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

from app.core.server_events import ServerEvent

SAMPLE_CAPACITY = 2880
LAG_CAPACITY = 500
# spark is polled once a minute: 24 hours.
TPS_CAPACITY = 1440


@dataclass(frozen=True)
class Sample:
    time: datetime.datetime
    memory_bytes: int
    players: int


class PerformanceHistory:
    def __init__(self, event_bus, get_server_name: Callable[[], Optional[str]],
                 get_memory_bytes: Callable[[], Optional[int]], get_player_count: Callable[[], int],
                 clock: Callable[[], datetime.datetime] = datetime.datetime.now):
        # All state before subscribing: events can arrive immediately.
        self._events = event_bus
        self._get_server_name = get_server_name
        self._get_memory_bytes = get_memory_bytes
        self._get_player_count = get_player_count
        self._clock = clock
        self._lock = threading.Lock()
        self._server: Optional[str] = None
        self._samples: deque = deque(maxlen=SAMPLE_CAPACITY)
        self._lag_spikes: deque = deque(maxlen=LAG_CAPACITY)
        # SparkSample objects (TPS / tick duration / CPU), only when the
        # server runs spark; see services/spark_monitor.
        self._tps: deque = deque(maxlen=TPS_CAPACITY)
        event_bus.subscribe(ServerEvent.READY, self._on_ready)
        event_bus.subscribe(ServerEvent.LAG_SPIKE, self._on_lag_spike)

    def stop(self) -> None:
        self._events.unsubscribe(ServerEvent.READY, self._on_ready)
        self._events.unsubscribe(ServerEvent.LAG_SPIKE, self._on_lag_spike)

    def _switch_server_locked(self, server: Optional[str]) -> None:
        # History belongs to one server: starting another starts over. A
        # restart of the same server keeps it (the dip is worth seeing).
        if server != self._server:
            self._server = server
            self._samples.clear()
            self._lag_spikes.clear()
            self._tps.clear()

    def _on_ready(self, _data=None) -> None:
        self.sample()

    def _on_lag_spike(self, _data=None) -> None:
        with self._lock:
            self._switch_server_locked(self._get_server_name())
            self._lag_spikes.append(self._clock())

    def record_tps(self, spark_sample) -> None:
        with self._lock:
            self._switch_server_locked(self._get_server_name())
            self._tps.append(spark_sample)

    def sample(self) -> Optional[Sample]:
        """Record one sample of the running server. None when it is not
        running (no memory reading), so gaps stay gaps."""
        memory = self._get_memory_bytes()
        if not memory:
            return None
        sample = Sample(self._clock(), int(memory), int(self._get_player_count() or 0))
        with self._lock:
            self._switch_server_locked(self._get_server_name())
            self._samples.append(sample)
        return sample

    def snapshot(self, window: Optional[datetime.timedelta] = None) -> dict:
        """{"server", "samples", "lag_spikes", "tps"} limited to the last `window`."""
        with self._lock:
            samples = list(self._samples)
            lag_spikes = list(self._lag_spikes)
            tps = list(self._tps)
            server = self._server
        if window is not None:
            since = self._clock() - window
            samples = [s for s in samples if s.time >= since]
            lag_spikes = [t for t in lag_spikes if t >= since]
            tps = [s for s in tps if s.time >= since]
        return {"server": server, "samples": samples, "lag_spikes": lag_spikes, "tps": tps}


def summarize(samples: list) -> dict:
    """Headline numbers for a list of samples (all None/0 when empty)."""
    if not samples:
        return {"current_memory": None, "peak_memory": None, "average_memory": None, "peak_players": 0}
    memory = [s.memory_bytes for s in samples]
    return {
        "current_memory": memory[-1],
        "peak_memory": max(memory),
        "average_memory": int(sum(memory) / len(memory)),
        "peak_players": max(s.players for s in samples),
    }
