"""Regression tests for the QA follow-up fixes."""

import datetime
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.core.logic import Scheduler
from app.core.orchestrators import ServerOrchestrator
from app.core.server_events import ServerEvent
from app.services import player_heads, player_history
from tests.conftest import FakeEmitter


class TestRestartWarnings:
    @pytest.mark.parametrize("remaining,key", [
        (3630, "1h"), (3600, "1h"), (3545, "1h"), (1800, "30m"), (1745, "30m"), (905, "15m"), (62, "1m"), (5, "1m"),
    ])
    def test_a_late_tick_still_gets_the_warning(self, remaining, key):
        assert Scheduler.get_warning_message(remaining, set())[0] == key

    @pytest.mark.parametrize("remaining", [3700, 3500, 1700, 1000, 300, 0, -5, None])
    def test_nothing_outside_the_windows(self, remaining):
        assert Scheduler.get_warning_message(remaining, set()) == (None, None)

    def test_each_warning_is_sent_once(self):
        assert Scheduler.get_warning_message(3600, {"1h"}) == (None, None)


class TestPlaytimeCheckpoint:
    T0 = datetime.datetime(2026, 10, 5, 12, 0, 0)

    def _tracker(self, tmp_path):
        (tmp_path / "srv").mkdir()
        clock = {"now": self.T0}
        events = FakeEmitter()
        with patch.object(player_history, "SERVERS_DIR", str(tmp_path)):
            tracker = player_history.PlayerHistoryTracker(events, lambda: "srv", clock=lambda: clock["now"])
        return tracker, events, clock

    def test_open_session_is_banked_without_a_leave(self, tmp_path):
        with patch.object(player_history, "SERVERS_DIR", str(tmp_path)):
            tracker, events, clock = self._tracker(tmp_path)
            events.emit(ServerEvent.PLAYER_LIST, ["Alex"])
            clock["now"] = self.T0 + datetime.timedelta(minutes=10)
            tracker.checkpoint()
            # What a relaunch after a hard kill reads from disk:
            assert player_history.load_history("srv")["Alex"]["playtime_seconds"] == 600

    def test_checkpoint_does_not_double_count_on_leave(self, tmp_path):
        with patch.object(player_history, "SERVERS_DIR", str(tmp_path)):
            tracker, events, clock = self._tracker(tmp_path)
            events.emit(ServerEvent.PLAYER_LIST, ["Alex"])
            clock["now"] = self.T0 + datetime.timedelta(minutes=10)
            tracker.checkpoint()
            clock["now"] = self.T0 + datetime.timedelta(minutes=15)
            events.emit(ServerEvent.PLAYER_LIST, [])
            assert player_history.load_history("srv")["Alex"]["playtime_seconds"] == 900

    def test_checkpoints_are_rate_limited(self, tmp_path):
        with patch.object(player_history, "SERVERS_DIR", str(tmp_path)):
            tracker, events, clock = self._tracker(tmp_path)
            events.emit(ServerEvent.PLAYER_LIST, ["Alex"])
            clock["now"] = self.T0 + datetime.timedelta(minutes=6)
            tracker.checkpoint()
            clock["now"] = self.T0 + datetime.timedelta(minutes=7)
            with patch.object(player_history.PlayerHistory, "save") as save:
                tracker.checkpoint()
            save.assert_not_called()

    def test_nobody_online_writes_nothing(self, tmp_path):
        with patch.object(player_history, "SERVERS_DIR", str(tmp_path)):
            tracker, _events, _clock = self._tracker(tmp_path)
            tracker.checkpoint()
            assert not (tmp_path / "srv" / player_history.HISTORY_FILE).exists()


class TestCancelStart:
    def _manager(self):
        manager = MagicMock()
        manager.events = FakeEmitter()
        manager.current_server = "srv"
        manager.server_runner = None
        manager._start_lock = threading.Lock()
        manager._restart_warnings_lock = threading.Lock()
        manager.restart_warnings_sent = {"1h"}
        manager._shutting_down = threading.Event()
        manager.get_server_port.return_value = 25565
        return manager

    def test_stop_during_java_resolution_abandons_the_launch(self):
        manager = self._manager()
        orch = ServerOrchestrator(manager)

        def resolve(*_args):
            orch.stop_server()  # the user clicks Stop while Java is being resolved
            return ("java", 21)
        manager._resolve_java_bin.side_effect = resolve

        with patch("app.core.orchestrators.check_disk_space", return_value=True), \
                patch("app.core.orchestrators.get_server_meta", return_value={"version": "1.21.1"}), \
                patch("app.core.orchestrators.pre_boot_scaffold"):
            assert orch.start_server() is False
        manager._launch_server.assert_not_called()
        lines = [e[1] for e in manager.events.events if e[0] == ServerEvent.CONSOLE_LINE]
        assert any("Start cancelled" in line for line in lines)

    def test_a_previous_cancel_does_not_block_the_next_start(self):
        manager = self._manager()
        orch = ServerOrchestrator(manager)
        orch._cancel_start.set()
        manager._resolve_java_bin.return_value = ("java", 21)
        manager._launch_server.return_value = True
        with patch("app.core.orchestrators.check_disk_space", return_value=True), \
                patch("app.core.orchestrators.get_server_meta", return_value={"version": "1.21.1"}), \
                patch("app.core.orchestrators.pre_boot_scaffold"):
            assert orch.start_server() is True

    def test_stop_forgets_restart_warnings_already_sent(self):
        manager = self._manager()
        ServerOrchestrator(manager).stop_server()
        assert manager.restart_warnings_sent == set()


class TestPlayerHeads:
    def test_failed_download_is_not_retried_right_away(self, tmp_path):
        player_heads._failed_at.clear()
        with patch.object(player_heads, "HEAD_CACHE_DIR", tmp_path), \
                patch.object(player_heads, "stream_to_file", side_effect=requests.ConnectionError("down")) as dl:
            assert player_heads.fetch_head("11111111-2222-3333-4444-555555555555") is None
            assert player_heads.fetch_head("11111111-2222-3333-4444-555555555555") is None
        assert dl.call_count == 1

    def test_retry_after_the_cooldown(self, tmp_path):
        player_heads._failed_at.clear()
        with patch.object(player_heads, "HEAD_CACHE_DIR", tmp_path), \
                patch.object(player_heads, "stream_to_file", side_effect=requests.ConnectionError("down")) as dl:
            player_heads.fetch_head("abc")
            for key in player_heads._failed_at:  # age the failure past the cooldown
                player_heads._failed_at[key] -= player_heads.RETRY_AFTER_SECONDS + 1
            player_heads.fetch_head("abc")
        assert dl.call_count == 2


class TestPlayitTunnelForPort:
    def _client(self, tunnels):
        from app.services.playit_api import PlayitApiClient
        client = PlayitApiClient.__new__(PlayitApiClient)
        client.list_tunnels = lambda: tunnels
        return client

    def test_picks_the_tunnel_of_that_port(self):
        client = self._client([
            {"assigned_domain": "a.ply.gg", "local_port": 25565},
            {"assigned_domain": "b.ply.gg", "local_port": 25570},
        ])
        assert client.tunnel_address_for_port(25570) == "b.ply.gg:25570"

    def test_port_under_origin_data(self):
        client = self._client([{"assigned_domain": "c.ply.gg", "origin": {"data": {"local_port": "25580"}}}])
        assert client.tunnel_address_for_port(25580) == "c.ply.gg"

    def test_unknown_port_or_shape_is_none(self):
        assert self._client([{"assigned_domain": "a.ply.gg"}, "junk"]).tunnel_address_for_port(25565) is None

    def test_manager_falls_back_to_the_first_address(self):
        from app.core.playit_manager import PlayitManager
        manager = PlayitManager.__new__(PlayitManager)
        manager._current_port = 25570
        manager.api_client = MagicMock()
        manager.api_client.tunnel_address_for_port.return_value = None
        assert manager._address_for_current_port(["a:1", "b:2"]) == "a:1"
        manager.api_client.tunnel_address_for_port.return_value = "b:2"
        assert manager._address_for_current_port(["a:1", "b:2"]) == "b:2"
        manager.api_client.tunnel_address_for_port.return_value = "not-listed:9"
        assert manager._address_for_current_port(["a:1", "b:2"]) == "a:1"
        manager.api_client.tunnel_address_for_port.reset_mock()
        assert manager._address_for_current_port(["only:1"]) == "only:1"
        manager.api_client.tunnel_address_for_port.assert_not_called()


class TestDataDriveMarker:
    def test_missing_drive_is_detected(self):
        from app.core.bootstrap import _drive_missing
        assert _drive_missing(None) is False
        assert _drive_missing(Path(__file__)) is False
        with patch("app.core.bootstrap.Path.exists", return_value=False):
            assert _drive_missing(Path("Q:/ZBB")) is True
