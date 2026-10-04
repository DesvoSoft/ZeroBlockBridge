"""Scheduled console commands (app/core/scheduled_commands.py)."""

import datetime
from unittest.mock import MagicMock, patch

import pytest

from app.core import scheduled_commands as sc
from app.core.scheduled_commands import (
    ScheduledCommandError, ScheduledCommandRunner, describe_schedule, is_due, load_tasks, normalize_task, save_tasks,
)
from app.core.server_events import ServerEvent
from tests.conftest import FakeEmitter

T0 = datetime.datetime(2026, 10, 5, 12, 0, 0)


def minutes(n):
    return datetime.timedelta(minutes=n)


class TestNormalize:
    def test_interval_task(self):
        task = normalize_task({"command": "  /say   Hello  world ", "type": "interval", "interval_minutes": "30"})
        assert task["command"] == "say Hello world"
        assert task["type"] == "interval" and task["interval_minutes"] == 30
        assert task["enabled"] is True and len(task["id"]) == 8

    def test_time_task_is_normalised(self):
        task = normalize_task({"id": "keep", "command": "save-all", "type": "time", "time": "3:05", "enabled": False})
        assert task == {"id": "keep", "command": "save-all", "enabled": False, "type": "time", "time": "03:05"}

    @pytest.mark.parametrize("raw,fragment", [
        ({"command": "", "interval_minutes": 5}, "Enter a command"),
        ({"command": "say hi; stop", "interval_minutes": 5}, "Blocked"),
        ({"command": "say hi\rstop", "interval_minutes": 5}, "Enter"),  # whitespace collapses the break
        ({"command": "say hi", "interval_minutes": 0}, "between"),
        ({"command": "say hi", "interval_minutes": "abc"}, "whole number"),
        ({"command": "say hi", "interval_minutes": 999999}, "between"),
        ({"command": "say hi", "type": "time", "time": "25:00"}, "HH:MM"),
        ({"command": "x" * 300, "interval_minutes": 5}, "too long"),
        ("junk", "Invalid"),
    ])
    def test_rejections(self, raw, fragment):
        if raw != "junk" and raw.get("command") == "say hi\rstop":
            # A line break collapses to a space: one harmless command, not two.
            assert normalize_task(raw)["command"] == "say hi stop"
            return
        with pytest.raises(ScheduledCommandError, match=fragment):
            normalize_task(raw)


@pytest.mark.parametrize("task,text", [
    ({"type": "interval", "interval_minutes": 30}, "Every 30 min"),
    ({"type": "interval", "interval_minutes": 120}, "Every 2 h"),
    ({"type": "interval", "interval_minutes": 90}, "Every 90 min"),
    ({"type": "time", "time": "18:30"}, "Daily at 18:30"),
])
def test_describe_schedule(task, text):
    assert describe_schedule(task) == text


class TestPersistence:
    def test_round_trip(self):
        store = {}
        with patch.object(sc, "update_server_meta", side_effect=lambda name, updates: store.update(updates) or True), \
                patch.object(sc, "get_server_meta", side_effect=lambda name: store):
            saved = save_tasks("srv", [{"command": "say hi", "interval_minutes": 10}])
            assert load_tasks("srv") == saved

    def test_invalid_task_blocks_the_whole_save(self):
        with patch.object(sc, "update_server_meta") as update:
            with pytest.raises(ScheduledCommandError):
                save_tasks("srv", [{"command": "say ok", "interval_minutes": 10}, {"command": "", "interval_minutes": 1}])
        update.assert_not_called()

    def test_hand_edited_junk_is_skipped_on_load(self):
        stored = {sc.META_KEY: [{"command": "say ok", "interval_minutes": 10}, "junk", {"command": "x; y"}, None]}
        with patch.object(sc, "get_server_meta", return_value=stored):
            assert [t["command"] for t in load_tasks("srv")] == ["say ok"]

    def test_non_list_storage_reads_as_empty(self):
        with patch.object(sc, "get_server_meta", return_value={sc.META_KEY: {"a": 1}}):
            assert load_tasks("srv") == []

    def test_failed_write_is_reported(self):
        with patch.object(sc, "update_server_meta", return_value=False):
            with pytest.raises(ScheduledCommandError, match="Could not save"):
                save_tasks("srv", [{"command": "say hi", "interval_minutes": 10}])


class TestIsDue:
    INTERVAL = {"id": "i", "command": "say hi", "type": "interval", "interval_minutes": 30, "enabled": True}
    DAILY = {"id": "d", "command": "save-all", "type": "time", "time": "12:30", "enabled": True}

    def test_interval_counts_from_server_ready(self):
        assert not is_due(self.INTERVAL, T0 + minutes(29), None, T0)
        assert is_due(self.INTERVAL, T0 + minutes(30), None, T0)

    def test_interval_counts_from_last_run(self):
        last = T0 + minutes(30)
        assert not is_due(self.INTERVAL, T0 + minutes(45), last, T0)
        assert is_due(self.INTERVAL, T0 + minutes(60), last, T0)

    def test_disabled_never_runs(self):
        assert not is_due({**self.INTERVAL, "enabled": False}, T0 + minutes(999), None, T0)

    def test_daily_runs_once_inside_its_window(self):
        at = T0.replace(minute=30)
        assert not is_due(self.DAILY, at - datetime.timedelta(seconds=1), None, T0)
        assert is_due(self.DAILY, at, None, T0)
        assert is_due(self.DAILY, at + datetime.timedelta(seconds=90), None, T0)
        assert not is_due(self.DAILY, at + datetime.timedelta(seconds=30), at, T0)  # already ran
        assert not is_due(self.DAILY, at + minutes(5), None, T0)  # window missed

    def test_daily_runs_again_the_next_day(self):
        yesterday = T0.replace(minute=30) - datetime.timedelta(days=1)
        assert is_due(self.DAILY, T0.replace(minute=30), yesterday, T0)


class TestRunner:
    def _runner(self, tasks):
        manager = MagicMock()
        manager.events = FakeEmitter()
        manager.current_server = "srv"
        manager.send_command.return_value = True
        clock = {"now": T0}
        runner = ScheduledCommandRunner(manager, clock=lambda: clock["now"])
        patcher = patch.object(sc, "load_tasks", return_value=tasks)
        patcher.start()
        self._patcher = patcher
        return runner, manager, clock

    def teardown_method(self):
        if getattr(self, "_patcher", None):
            self._patcher.stop()

    def test_nothing_runs_before_the_server_is_ready(self):
        runner, manager, clock = self._runner([TestIsDue.INTERVAL])
        clock["now"] = T0 + minutes(120)
        assert runner.tick() == []
        manager.send_command.assert_not_called()

    def test_interval_task_runs_on_schedule_and_not_twice(self):
        runner, manager, clock = self._runner([TestIsDue.INTERVAL])
        manager.events.emit(ServerEvent.READY)
        clock["now"] = T0 + minutes(30)
        assert runner.tick() == ["say hi"]
        clock["now"] = T0 + minutes(31)
        assert runner.tick() == []
        clock["now"] = T0 + minutes(60)
        assert runner.tick() == ["say hi"]
        assert manager.send_command.call_count == 2

    def test_a_restart_resets_the_interval(self):
        runner, manager, clock = self._runner([TestIsDue.INTERVAL])
        manager.events.emit(ServerEvent.READY)
        clock["now"] = T0 + minutes(25)
        manager.events.emit(ServerEvent.STOPPED, {})
        assert runner.tick() == []
        manager.events.emit(ServerEvent.READY)  # baseline = T0 + 25
        clock["now"] = T0 + minutes(40)
        assert runner.tick() == []
        clock["now"] = T0 + minutes(55)
        assert runner.tick() == ["say hi"]

    def test_tasks_of_another_server_are_not_run(self):
        runner, manager, clock = self._runner([TestIsDue.INTERVAL])
        manager.events.emit(ServerEvent.READY)
        manager.current_server = "other"
        clock["now"] = T0 + minutes(60)
        assert runner.tick() == []

    def test_rejected_command_is_not_retried_every_tick(self):
        runner, manager, clock = self._runner([TestIsDue.INTERVAL])
        manager.send_command.return_value = False
        manager.events.emit(ServerEvent.READY)
        clock["now"] = T0 + minutes(30)
        assert runner.tick() == []
        clock["now"] = T0 + minutes(31)
        runner.tick()
        assert manager.send_command.call_count == 1
