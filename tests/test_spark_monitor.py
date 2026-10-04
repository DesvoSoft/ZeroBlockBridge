"""spark integration (app/services/spark_monitor.py). The console lines are
copied from a real Fabric 26.2 server running spark 1.10.173."""

from unittest.mock import MagicMock, patch

import pytest

from app.core.server_events import ServerEvent
from app.services import spark_monitor
from app.services.spark_monitor import SparkMonitor, SparkParser, spark_expected
from tests.conftest import FakeEmitter

P = "[13:07:55] [spark-worker-pool-1-thread-2/INFO]: [⚡]"
TPS_REPLY = [
    f"{P} TPS from last 5s, 10s, 1m, 5m, 15m:",
    f"{P}  20.0, 19.5, *18.2, *20.0, *20.0",
    f"{P}",
    f"{P} Tick durations (min/med/95%ile/max ms) from last 10s, 1m:",
    f"{P}  0.0/0.1/0.3/0.7;  0.0/0.1/0.5/52.2",
    f"{P}",
    f"{P} CPU usage from last 10s, 1m, 15m:",
    f"{P}  15%, 20%, 18%  (system)",
    f"{P}  3%, 0%, 0%  (process)",
]
# `spark health` prints the same block as continuation lines of one log entry.
HEALTH_REPLY = [
    "[13:06:22] [spark-worker-pool-1-thread-3/INFO]: [⚡] Generating server health report...",
    "> TPS from last 5s, 10s, 1m, 5m, 15m:",
    "*20.0, *20.0, *20.0, *20.0, *20.0",
    "> Tick durations (min/med/95%ile/max ms) from last 10s, 1m:",
    "0.1/0.3/1.1/37.6; 0.1/0.3/1.1/37.6",
    "> CPU usage from last 10s, 1m, 15m:",
    "12%, 12%, 12%  (system)",
    "0%, 0%, 0%  (process)",
]


class TestParser:
    def _feed(self, lines):
        parser = SparkParser()
        return [s for s in (parser.feed(line) for line in lines) if s is not None]

    def test_tps_reply(self):
        (sample,) = self._feed(TPS_REPLY)
        assert (sample.tps, sample.tps_1m) == (19.5, 18.2)
        assert (sample.mspt_median, sample.mspt_p95, sample.mspt_max) == (0.1, 0.3, 0.7)
        assert (sample.cpu_process, sample.cpu_system) == (3.0, 15.0)

    def test_health_report_lines(self):
        (sample,) = self._feed(HEALTH_REPLY)
        assert sample.tps == 20.0 and sample.mspt_median == 0.3 and sample.cpu_system == 12.0

    def test_two_replies_give_two_samples(self):
        assert len(self._feed(TPS_REPLY + TPS_REPLY)) == 2

    def test_truncated_reply_gives_nothing(self):
        assert self._feed(TPS_REPLY[:5]) == []

    @pytest.mark.parametrize("lines", [
        ["[12:00:00] [Server thread/INFO]: <Steve> TPS from last night was 20.0, 20.0, 20.0"],
        [f"{P} CPU usage from last 10s, 1m, 15m:", f"{P}  0%, 0%, 0%  (process)"],
        ["", "garbage", f"{P} Tick durations (min/med/95%ile/max ms) from last 10s, 1m:", f"{P} nonsense"],
    ])
    def test_unrelated_or_partial_lines_never_produce_a_sample(self, lines):
        assert self._feed(lines) == []


class TestSparkExpected:
    def test_jar_in_mods(self, tmp_path):
        (tmp_path / "srv" / "mods").mkdir(parents=True)
        (tmp_path / "srv" / "mods" / "spark-1.10.173-fabric.jar").write_bytes(b"")
        with patch.object(spark_monitor, "SERVERS_DIR", str(tmp_path)):
            assert spark_expected("srv", {"type": "Fabric", "version": "26.2"})

    @pytest.mark.parametrize("meta,expected", [
        ({"type": "Paper", "version": "1.21.4"}, True),
        ({"type": "Purpur", "version": "26.2"}, True),
        ({"type": "Paper", "version": "1.20.4"}, False),
        ({"type": "Vanilla", "version": "26.2"}, False),
        ({"type": "Fabric", "version": "26.2"}, False),
        ({}, False),
    ])
    def test_bundled_engines(self, tmp_path, meta, expected):
        (tmp_path / "srv").mkdir()
        with patch.object(spark_monitor, "SERVERS_DIR", str(tmp_path)):
            assert spark_expected("srv", meta) is expected


class _Env:
    def __init__(self, expected=True):
        self.manager = MagicMock()
        self.manager.events = FakeEmitter()
        self.manager.current_server = "srv"
        self.manager.send_command.return_value = True
        self.now = 1000.0
        self.samples = []
        self._patch = patch.object(spark_monitor, "spark_expected", return_value=expected)
        self._patch.start()
        self.monitor = SparkMonitor(self.manager, lambda name: {}, self.samples.append, clock=lambda: self.now)

    def close(self):
        self._patch.stop()

    def emit(self, lines):
        for line in lines:
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, line)

    def sent(self):
        return [call.args[0] for call in self.manager.send_command.call_args_list]


@pytest.fixture
def env():
    e = _Env()
    yield e
    e.close()


class TestMonitor:
    def test_probes_on_ready_and_becomes_active_on_a_reply(self, env):
        env.manager.events.emit(ServerEvent.READY)
        assert env.sent() == ["spark tps"] and not env.monitor.active
        env.emit(TPS_REPLY)
        assert env.monitor.active and len(env.samples) == 1 and env.monitor.latest.tps == 19.5

    def test_polls_once_a_minute_while_active(self, env):
        env.manager.events.emit(ServerEvent.READY)
        env.emit(TPS_REPLY)
        env.now += 30
        env.monitor.tick()
        assert len(env.sent()) == 1
        env.now += 31
        env.monitor.tick()
        assert env.sent() == ["spark tps", "spark tps"]

    def test_gives_up_when_spark_never_answers(self, env):
        env.manager.events.emit(ServerEvent.READY)
        env.now += 61
        env.monitor.tick()
        env.now += 120
        env.monitor.tick()
        assert env.sent() == ["spark tps"] and not env.monitor.active

    def test_nothing_is_sent_without_spark(self):
        e = _Env(expected=False)
        try:
            e.manager.events.emit(ServerEvent.READY)
            e.now += 300
            e.monitor.tick()
            e.emit(TPS_REPLY)
            assert e.sent() == [] and e.samples == [] and not e.monitor.active
        finally:
            e.close()

    def test_stopped_server_is_not_polled(self, env):
        env.manager.events.emit(ServerEvent.READY)
        env.emit(TPS_REPLY)
        env.manager.events.emit(ServerEvent.STOPPED, {})
        env.now += 120
        env.monitor.tick()
        assert len(env.sent()) == 1

    def test_only_the_polled_exchange_is_hidden_from_the_console(self, env):
        env.manager.events.emit(ServerEvent.READY)
        assert env.monitor.is_poll_noise("> spark tps")
        assert env.monitor.is_poll_noise(TPS_REPLY[1])
        assert not env.monitor.is_poll_noise("[13:00:00] [Server thread/INFO]: Steve joined the game")
        env.now += 30  # the user types `spark tps` later: shown
        assert not env.monitor.is_poll_noise("> spark tps")
        assert not env.monitor.is_poll_noise(TPS_REPLY[1])

    def test_profiler_link_is_captured(self, env):
        env.manager.events.emit(ServerEvent.READY)
        env.emit(TPS_REPLY)
        assert env.monitor.start_profiler() and env.monitor.profiling
        assert env.monitor.stop_profiler()
        env.emit([f"{P} Profiler stopped & upload complete!", f"{P} https://spark.lucko.me/AbC123xyz"])
        assert env.monitor.report_url == "https://spark.lucko.me/AbC123xyz" and not env.monitor.profiling
        assert env.sent()[-2:] == ["spark profiler start", "spark profiler stop"]

    def test_actions_are_refused_while_spark_is_not_active(self, env):
        assert not env.monitor.start_profiler()
        assert not env.monitor.health_report()
        assert env.sent() == []
