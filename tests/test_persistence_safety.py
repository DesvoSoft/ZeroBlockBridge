"""A file that exists but cannot be read must never be rewritten as empty."""

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest

from app.core.players import PlayerOrchestrator
from app.services import mod_install_tracker, player_files, player_history
from app.services.player_files import PlayerFileError, add_entry, load_json_list, remove_entry
from app.services.player_identity import is_valid_player_name


@pytest.fixture
def server(tmp_path):
    (tmp_path / "srv").mkdir()
    with patch.object(player_files, "SERVERS_DIR", str(tmp_path)), \
            patch.object(player_history, "SERVERS_DIR", str(tmp_path)), \
            patch.object(mod_install_tracker, "SERVERS_DIR", str(tmp_path)):
        yield tmp_path / "srv"


TWO_PLAYERS = [{"uuid": "u1", "name": "Alex"}, {"uuid": "u2", "name": "Steve"}]


class TestPlayerFiles:
    def test_bom_file_keeps_its_entries(self, server):
        path = server / "whitelist.json"
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps(TWO_PLAYERS).encode())
        add_entry("srv", "whitelist.json", {"uuid": "u3", "name": "Notch"})
        assert [e["name"] for e in json.loads(path.read_text(encoding="utf-8"))] == ["Alex", "Steve", "Notch"]

    def test_corrupt_file_is_not_overwritten(self, server):
        path = server / "ops.json"
        path.write_text('[{"name": "Alex"', encoding="utf-8")
        with pytest.raises(PlayerFileError):
            add_entry("srv", "ops.json", {"uuid": "u3", "name": "Notch"})
        with pytest.raises(PlayerFileError):
            remove_entry("srv", "ops.json", "Alex")
        assert path.read_text(encoding="utf-8") == '[{"name": "Alex"'

    def test_locked_file_is_not_overwritten(self, server):
        path = server / "banned-players.json"
        path.write_text(json.dumps(TWO_PLAYERS), encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError("locked")):
            with pytest.raises(PlayerFileError):
                add_entry("srv", "banned-players.json", {"uuid": "u3", "name": "Notch"})
        assert json.loads(path.read_text(encoding="utf-8")) == TWO_PLAYERS

    def test_display_read_of_a_bad_file_is_empty_not_an_error(self, server):
        (server / "ops.json").write_text("{}", encoding="utf-8")
        assert load_json_list("srv", "ops.json") == []

    def test_non_dict_entries_are_ignored(self, server):
        (server / "ops.json").write_text('["junk", {"name": "Alex"}]', encoding="utf-8")
        remove_entry("srv", "ops.json", "Nobody")
        assert json.loads((server / "ops.json").read_text(encoding="utf-8")) == [{"name": "Alex"}]


class TestPlayerOrchestratorSafety:
    def _orch(self, live):
        manager = MagicMock()
        manager.current_server = "srv"
        manager.is_running.return_value = live
        return PlayerOrchestrator(manager), manager

    def test_unreadable_file_reports_failure(self, server):
        (server / "whitelist.json").write_text("not json", encoding="utf-8")
        orch, _ = self._orch(live=False)
        result = orch.whitelist_remove("srv", "Alex")
        assert not result.ok and "left unchanged" in result.message

    def test_dropped_command_is_not_reported_as_success(self, server):
        orch, manager = self._orch(live=True)
        manager.send_command.return_value = False
        assert not orch.deop("srv", "Alex").ok

    @pytest.mark.parametrize("action", ["whitelist_remove", "deop", "pardon", "kick"])
    def test_live_actions_reject_names_that_are_not_player_names(self, server, action):
        orch, manager = self._orch(live=True)
        result = getattr(orch, action)("srv", "Alex stop")
        assert not result.ok
        manager.send_command.assert_not_called()


@pytest.mark.parametrize("name,ok", [
    ("Alex", True), ("a_b", True), (".Bedrock_1", True),
    ("Bob\n", False), ("ab", False), ("has space", False), ("x" * 17, False), ("", False), (None, False),
])
def test_is_valid_player_name(name, ok):
    assert is_valid_player_name(name) is ok


class TestPlayerHistory:
    def test_null_record_does_not_break_a_join(self, server):
        (server / player_history.HISTORY_FILE).write_text('{"Steve": null, "Alex": {"playtime_seconds": 5}}',
                                                         encoding="utf-8")
        history = player_history.PlayerHistory("srv")
        history.join("Steve", datetime.datetime(2026, 1, 1, 12, 0))
        assert history.records["Alex"]["playtime_seconds"] == 5

    def test_locked_history_is_merged_later_not_replaced(self, server):
        path = server / player_history.HISTORY_FILE
        path.write_text(json.dumps({"Alex": {"first_seen": "2025-01-01T00:00:00", "playtime_seconds": 100},
                                    "Old": {"first_seen": "2024-01-01T00:00:00", "playtime_seconds": 7}}),
                        encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError("locked")):
            history = player_history.PlayerHistory("srv")
            start = datetime.datetime(2026, 1, 1, 12, 0)
            history.join("Alex", start)
            history.leave("Alex", start + datetime.timedelta(seconds=60))
            history.save()  # still locked: nothing may be written
        assert json.loads(path.read_text(encoding="utf-8"))["Old"]["playtime_seconds"] == 7

        history.save()  # readable again
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["Alex"]["playtime_seconds"] == 160
        assert stored["Alex"]["first_seen"] == "2025-01-01T00:00:00"
        assert stored["Old"]["playtime_seconds"] == 7

    def test_clock_going_backwards_never_subtracts_playtime(self, server):
        history = player_history.PlayerHistory("srv")
        start = datetime.datetime(2026, 10, 25, 2, 30)
        history.join("Alex", start)
        history.leave("Alex", start - datetime.timedelta(minutes=45))
        assert history.records["Alex"]["playtime_seconds"] == 0


class TestModInstallTracker:
    def test_locked_tracker_is_not_replaced(self, server):
        path = server / "installed_mods.json"
        path.write_text(json.dumps({"lithium": "lithium.jar", "spark": "spark.jar"}), encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError("locked")):
            mod_install_tracker.record_install("srv", "krypton", "krypton.jar")
        assert json.loads(path.read_text(encoding="utf-8")) == {"lithium": "lithium.jar", "spark": "spark.jar"}

    def test_list_shaped_tracker_reads_as_empty(self, server):
        (server / "installed_mods.json").write_text("[]", encoding="utf-8")
        assert mod_install_tracker.get_installed_slugs("srv") == set()
        mod_install_tracker.record_install("srv", "spark", "spark.jar")
        assert mod_install_tracker.get_installed_filename("srv", "spark") == "spark.jar"


class TestSettingsManager:
    def _fresh(self, tmp_path):
        from app.services.settings_manager import SettingsManager
        manager = object.__new__(SettingsManager)
        manager._init()
        manager.set_config_dir(str(tmp_path))
        return manager

    def test_unreadable_settings_are_never_overwritten(self, tmp_path):
        path = tmp_path / "zbb_settings.json"
        path.write_text(json.dumps({"theme": "Light", "discord_webhook_url": "keep-me"}), encoding="utf-8")
        manager = self._fresh(tmp_path)
        with patch("builtins.open", side_effect=PermissionError("locked")):
            assert manager.get("theme") == "Dark"  # defaults for this session
        manager._settings["theme"] = "Dark"
        manager._dirty = True
        manager.save()
        assert json.loads(path.read_text(encoding="utf-8"))["discord_webhook_url"] == "keep-me"

    def test_list_shaped_settings_fall_back_to_defaults(self, tmp_path):
        (tmp_path / "zbb_settings.json").write_text("[]", encoding="utf-8")
        assert self._fresh(tmp_path).get("theme") == "Dark"
