"""Copying backups to a second folder (app/services/backup_mirror.py)."""

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.orchestrators import BackupOrchestrator
from app.core.server_events import ServerEvent
from app.services import backup_mirror
from app.services.backup_mirror import mirror_backup, validate_mirror_dir
from tests.conftest import FakeEmitter


def _backup(folder: Path, name: str, content: bytes = b"zip") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    return path


class TestMirrorBackup:
    def test_copy_lands_under_the_server_name(self, tmp_path):
        src = _backup(tmp_path / "backups" / "srv", "2026-10-04_12-00-00__auto.zip", b"data")
        copy = mirror_backup(src, "srv", tmp_path / "mirror")
        assert copy == tmp_path / "mirror" / "srv" / "2026-10-04_12-00-00__auto.zip"
        assert copy.read_bytes() == b"data"
        assert [p.name for p in copy.parent.iterdir()] == [copy.name]  # no .part left

    def test_oldest_copies_are_pruned_per_server(self, tmp_path):
        mirror = tmp_path / "mirror"
        for day in range(1, 5):
            src = _backup(tmp_path / "backups" / "srv", f"2026-10-0{day}_00-00-00.zip")
            mirror_backup(src, "srv", mirror, keep=2)
        other = _backup(tmp_path / "backups" / "other", "2026-01-01_00-00-00.zip")
        mirror_backup(other, "other", mirror, keep=2)
        assert sorted(p.name for p in (mirror / "srv").iterdir()) == [
            "2026-10-03_00-00-00.zip", "2026-10-04_00-00-00.zip"]
        assert [p.name for p in (mirror / "other").iterdir()] == ["2026-01-01_00-00-00.zip"]

    def test_files_that_are_not_backups_are_never_deleted(self, tmp_path):
        mirror = tmp_path / "mirror"
        (mirror / "srv").mkdir(parents=True)
        (mirror / "srv" / "my-notes.zip").write_text("mine")
        (mirror / "srv" / "readme.txt").write_text("mine")
        for day in range(1, 4):
            mirror_backup(_backup(tmp_path / "b", f"2026-10-0{day}_00-00-00.zip"), "srv", mirror, keep=1)
        assert sorted(p.name for p in (mirror / "srv").iterdir()) == [
            "2026-10-03_00-00-00.zip", "my-notes.zip", "readme.txt"]

    def test_failed_copy_leaves_nothing_behind(self, tmp_path):
        src = _backup(tmp_path / "b", "2026-10-04_12-00-00.zip")
        with patch.object(backup_mirror.shutil, "copyfile", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                mirror_backup(src, "srv", tmp_path / "mirror")
        assert list((tmp_path / "mirror" / "srv").iterdir()) == []


class TestValidateMirrorDir:
    def test_another_folder_is_fine(self, tmp_path):
        assert validate_mirror_dir(tmp_path / "usb", tmp_path / "zbb" / "backups") is None

    @pytest.mark.parametrize("relative", ["zbb/backups", "zbb/backups/srv", "zbb"])
    def test_folders_overlapping_the_source_are_rejected(self, tmp_path, relative):
        assert validate_mirror_dir(tmp_path / relative, tmp_path / "zbb" / "backups")


class TestSettings:
    def _settings(self, values):
        fake = MagicMock()
        fake.get.side_effect = lambda key, default=None: values.get(key, default)
        return patch.object(backup_mirror, "SettingsManager", return_value=fake)

    def test_off_by_default(self):
        with self._settings({}):
            assert backup_mirror.mirror_settings() == (None, 10)

    def test_configured(self):
        with self._settings({"backup_mirror_dir": " D:/Copies ", "backup_mirror_keep": "3"}):
            assert backup_mirror.mirror_settings() == (Path("D:/Copies"), 3)

    @pytest.mark.parametrize("bad", [0, -4, "x", None])
    def test_bad_keep_value_never_means_delete_everything(self, bad):
        with self._settings({"backup_mirror_dir": "D:/Copies", "backup_mirror_keep": bad}):
            assert backup_mirror.mirror_settings()[1] >= 1


class TestOrchestratorHook:
    def _orch(self):
        manager = MagicMock()
        manager.events = FakeEmitter()
        manager.current_server = "srv"
        manager.is_running.return_value = False
        manager._backup_lock = threading.Lock()
        manager._backup_in_progress = False
        return BackupOrchestrator(manager), manager

    def test_backup_is_mirrored_when_a_folder_is_set(self, tmp_path):
        orch, manager = self._orch()
        src = _backup(tmp_path / "b", "2026-10-04_12-00-00.zip")
        with patch("app.core.orchestrators.BackupManager") as MockBM, \
                patch("app.core.orchestrators.mirror_settings", return_value=(tmp_path / "mirror", 5)):
            MockBM.return_value.create_backup.return_value = (src, None)
            assert orch.backup_live_world("srv") == (src, None)
        assert (tmp_path / "mirror" / "srv" / src.name).exists()

    def test_nothing_happens_when_the_feature_is_off(self, tmp_path):
        orch, manager = self._orch()
        src = _backup(tmp_path / "b", "2026-10-04_12-00-00.zip")
        with patch("app.core.orchestrators.BackupManager") as MockBM, \
                patch("app.core.orchestrators.mirror_settings", return_value=(None, 10)), \
                patch("app.core.orchestrators.mirror_backup") as mirror:
            MockBM.return_value.create_backup.return_value = (src, None)
            orch.backup_live_world("srv")
        mirror.assert_not_called()

    def test_mirror_failure_keeps_the_backup_and_warns(self, tmp_path):
        orch, manager = self._orch()
        src = _backup(tmp_path / "b", "2026-10-04_12-00-00.zip")
        with patch("app.core.orchestrators.BackupManager") as MockBM, \
                patch("app.core.orchestrators.mirror_settings", return_value=(tmp_path / "mirror", 5)), \
                patch("app.core.orchestrators.mirror_backup", side_effect=OSError("drive unplugged")):
            MockBM.return_value.create_backup.return_value = (src, None)
            assert orch.backup_live_world("srv") == (src, None)
        notes = [e[1] for e in manager.events.events if e[0] == ServerEvent.NOTIFICATION]
        assert notes and notes[0]["type"] == "warning" and "drive unplugged" in notes[0]["msg"]

    def test_failed_backup_is_not_mirrored(self, tmp_path):
        orch, manager = self._orch()
        with patch("app.core.orchestrators.BackupManager") as MockBM, \
                patch("app.core.orchestrators.mirror_settings", return_value=(tmp_path / "mirror", 5)), \
                patch("app.core.orchestrators.mirror_backup") as mirror:
            MockBM.return_value.create_backup.return_value = (None, "disk full")
            orch.backup_live_world("srv")
        mirror.assert_not_called()
