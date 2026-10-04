"""Rolling performance history (app/services/performance_history.py)."""

import datetime

from app.core.server_events import ServerEvent
from app.services.performance_history import SAMPLE_CAPACITY, PerformanceHistory, Sample, summarize
from tests.conftest import FakeEmitter

T0 = datetime.datetime(2026, 10, 5, 12, 0, 0)
MB = 1024 * 1024


class _Env:
    def __init__(self):
        self.events = FakeEmitter()
        self.server = "srv"
        self.memory = 1000 * MB
        self.players = 0
        self.now = T0
        self.history = PerformanceHistory(
            self.events, lambda: self.server, lambda: self.memory, lambda: self.players, clock=lambda: self.now)

    def tick(self, seconds=30, memory_mb=None, players=None):
        self.now += datetime.timedelta(seconds=seconds)
        if memory_mb is not None:
            self.memory = memory_mb * MB
        if players is not None:
            self.players = players
        return self.history.sample()


def test_samples_record_memory_and_players():
    env = _Env()
    env.tick(memory_mb=1200, players=3)
    env.tick(memory_mb=1500, players=5)
    samples = env.history.snapshot()["samples"]
    assert [(s.memory_bytes // MB, s.players) for s in samples] == [(1200, 3), (1500, 5)]


def test_no_sample_while_the_server_is_not_running():
    env = _Env()
    env.memory = None
    assert env.tick() is None
    assert env.history.snapshot()["samples"] == []


def test_ready_takes_a_first_sample_immediately():
    env = _Env()
    env.events.emit(ServerEvent.READY)
    assert len(env.history.snapshot()["samples"]) == 1


def test_lag_spikes_are_recorded():
    env = _Env()
    env.tick()
    env.events.emit(ServerEvent.LAG_SPIKE, {"count": 5})
    assert env.history.snapshot()["lag_spikes"] == [env.now]


def test_another_server_starts_a_fresh_history():
    env = _Env()
    env.tick()
    env.events.emit(ServerEvent.LAG_SPIKE, {})
    env.server = "other"
    env.tick()
    snap = env.history.snapshot()
    assert snap["server"] == "other" and len(snap["samples"]) == 1 and snap["lag_spikes"] == []


def test_restart_of_the_same_server_keeps_history():
    env = _Env()
    env.tick()
    env.memory = None
    env.tick()
    env.memory = 800 * MB
    env.events.emit(ServerEvent.READY)
    assert len(env.history.snapshot()["samples"]) == 2


def test_window_limits_the_snapshot():
    env = _Env()
    for _ in range(10):
        env.tick(seconds=60)
    env.events.emit(ServerEvent.LAG_SPIKE, {})
    recent = env.history.snapshot(datetime.timedelta(minutes=3))
    assert len(recent["samples"]) == 4 and len(recent["lag_spikes"]) == 1
    assert len(env.history.snapshot()["samples"]) == 10


def test_history_is_bounded():
    env = _Env()
    for _ in range(SAMPLE_CAPACITY + 50):
        env.tick(seconds=1)
    assert len(env.history.snapshot()["samples"]) == SAMPLE_CAPACITY


def test_stop_unsubscribes():
    env = _Env()
    env.history.stop()
    env.events.emit(ServerEvent.READY)
    env.events.emit(ServerEvent.LAG_SPIKE, {})
    snap = env.history.snapshot()
    assert snap["samples"] == [] and snap["lag_spikes"] == []


def test_summarize():
    samples = [Sample(T0, 1000 * MB, 1), Sample(T0, 3000 * MB, 7), Sample(T0, 2000 * MB, 2)]
    assert summarize(samples) == {
        "current_memory": 2000 * MB, "peak_memory": 3000 * MB, "average_memory": 2000 * MB, "peak_players": 7}
    assert summarize([]) == {
        "current_memory": None, "peak_memory": None, "average_memory": None, "peak_players": 0}
