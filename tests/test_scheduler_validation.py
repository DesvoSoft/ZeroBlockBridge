"""Schedules are free text in the UI and hand-editable on disk: bad values
must degrade to "no schedule" or a sane default, never loop or raise."""

import datetime
import threading
from unittest.mock import MagicMock, patch

import pytest

from app.core.logic import BackupScheduler, Scheduler, parse_restart_time
from app.core.orchestrators import BackupOrchestrator, SchedulerOrchestrator
from app.core.server_events import ServerEvent
from tests.conftest import FakeEmitter


@pytest.mark.parametrize("value,expected", [
    ("03:00", (3, 0)), ("3:05", (3, 5)), (" 23:59 ", (23, 59)),
    ("24:00", None), ("12:60", None), ("3am", None), ("", None), (None, None), ("12:5", None), ("ab:cd", None),
])
def test_parse_restart_time(value, expected):
    assert parse_restart_time(value) == expected


def _meta(scheduler=None, auto_backup=None):
    return {"scheduler": scheduler, "auto_backup": auto_backup or {}}


class TestRestartSchedule:
    def test_invalid_time_is_rejected_on_save(self):
        with patch("app.core.logic.update_server_meta") as update:
            with pytest.raises(ValueError):
                Scheduler("srv").set_restart_schedule(True, restart_time="25:00")
        update.assert_not_called()

    def test_time_is_normalised_on_save(self):
        with patch("app.core.logic.update_server_meta") as update:
            Scheduler("srv").set_restart_schedule(True, restart_time="3:05")
        assert update.call_args[0][1]["scheduler"]["restart_time"] == "03:05"

    @pytest.mark.parametrize("bad", [0, -2, None, "x"])
    def test_zero_interval_never_means_always_due(self, bad):
        last_run = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
        meta = _meta({"type": "interval", "interval_hours": bad, "last_run": last_run})
        with patch("app.core.logic.get_server_meta", return_value=meta):
            status = Scheduler("srv").get_status()
        assert status["is_due"] is False and status["remaining_seconds"] > 0

    @pytest.mark.parametrize("bad_time", ["abc", "25:00", "", None])
    def test_stored_invalid_time_is_ignored_not_raised(self, bad_time):
        meta = _meta({"type": "time", "restart_time": bad_time, "last_run": None})
        with patch("app.core.logic.get_server_meta", return_value=meta):
            sched = Scheduler("srv")
            assert sched.get_status() is None and sched.check_due() is False

    def test_corrupt_last_run_does_not_raise(self):
        meta = _meta({"type": "interval", "interval_hours": 6, "last_run": "not-a-date"})
        with patch("app.core.logic.get_server_meta", return_value=meta), \
                patch("app.core.logic.update_server_meta"):
            assert Scheduler("srv").check_due() is False


class TestBackupSchedule:
    @pytest.mark.parametrize("stored", [0, -1, "x", None])
    def test_bad_interval_and_retention_fall_back_to_defaults(self, stored):
        meta = _meta(auto_backup={"enabled": True, "interval_hours": stored, "retention_count": stored,
                                  "last_run": datetime.datetime.now().isoformat()})
        with patch("app.core.logic.get_server_meta", return_value=meta):
            sched = BackupScheduler("srv")
            config = sched.get_config()
            assert config["interval_hours"] == 4 and config["retention_count"] == 10
            assert sched.is_due() is False

    def test_set_config_clamps(self):
        with patch("app.core.logic.get_server_meta", return_value={}), \
                patch("app.core.logic.update_server_meta") as update:
            BackupScheduler("srv").set_config(True, interval_hours=0, retention_count=0)
        saved = update.call_args[0][1]["auto_backup"]
        assert saved["interval_hours"] == 4 and saved["retention_count"] == 10


def _manager(running=True):
    m = MagicMock()
    m.events = FakeEmitter()
    m.current_server = "srv"
    m.is_running.return_value = running
    m._restart_warnings_lock = threading.Lock()
    m.restart_warnings_sent = set()
    return m


class TestTickIsolation:
    def test_failing_restart_check_does_not_skip_auto_backup(self):
        mgr = _manager()
        mgr._tick_running = False
        mgr._heartbeat = None
        mgr.server_runner = MagicMock(running=True, player_count=0)
        orch = SchedulerOrchestrator(mgr)

        def stop_after_backup_check():
            mgr._tick_running = False
        mgr.backup_orchestrator._check_auto_backup.side_effect = stop_after_backup_check

        with patch.object(orch, "_check_scheduled_restart", side_effect=RuntimeError("bad schedule")), \
                patch("app.core.orchestrators.AppConfig.SCHEDULER_CHECK_INTERVAL", 0):
            orch._start_tick_loop()
            mgr._tick_thread.join(5)

        mgr.backup_orchestrator._check_auto_backup.assert_called()


class TestLiveWorldBackup:
    def test_running_server_is_flushed_and_saving_re_enabled(self):
        mgr = _manager(running=True)
        orch = BackupOrchestrator(mgr)
        sent = []

        def send(cmd):
            sent.append(cmd)
            if cmd == "save-all flush":
                mgr.events.emit(ServerEvent.CONSOLE_LINE, "[Server thread/INFO]: Saved the game")
        mgr.send_command.side_effect = send

        with patch("app.core.orchestrators.BackupManager") as MockBM:
            MockBM.return_value.create_backup.side_effect = lambda **kw: (sent.append("zip"), ("path", None))[1]
            assert orch.backup_live_world("srv", retention_count=3) == ("path", None)

        assert sent == ["save-off", "save-all flush", "zip", "save-on"]

    def test_saving_is_re_enabled_even_when_the_backup_raises(self):
        mgr = _manager(running=True)
        orch = BackupOrchestrator(mgr)
        orch._SAVE_FLUSH_TIMEOUT = 0.01
        with patch("app.core.orchestrators.BackupManager") as MockBM:
            MockBM.return_value.create_backup.side_effect = RuntimeError("disk")
            with pytest.raises(RuntimeError):
                orch.backup_live_world("srv")
        assert mgr.send_command.call_args_list[-1][0][0] == "save-on"

    def test_stopped_server_gets_no_console_commands(self):
        mgr = _manager(running=False)
        orch = BackupOrchestrator(mgr)
        with patch("app.core.orchestrators.BackupManager") as MockBM:
            MockBM.return_value.create_backup.return_value = ("path", None)
            orch.backup_live_world("srv")
        mgr.send_command.assert_not_called()
