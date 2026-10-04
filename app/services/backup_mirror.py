"""Copy finished backups to a second folder the user chose.

Backups live next to the servers; a dead disk takes both. The mirror folder
is typically another drive, a USB disk, or the local folder of a sync client
(OneDrive, Google Drive, Dropbox), which then uploads the copy on its own.

Layout: <mirror>/<server name>/<backup file name>, same names as the source.
"""

import datetime
import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from app.services.settings_manager import SettingsManager

logger = logging.getLogger(__name__)

SETTING_DIR = "backup_mirror_dir"
SETTING_KEEP = "backup_mirror_keep"
DEFAULT_KEEP = 10
_PART_SUFFIX = ".part"
_TIMESTAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"


def mirror_settings() -> tuple[Optional[Path], int]:
    """(mirror folder or None when the feature is off, copies to keep per server)."""
    settings = SettingsManager()
    raw = str(settings.get(SETTING_DIR, "") or "").strip()
    try:
        keep = int(settings.get(SETTING_KEEP, DEFAULT_KEEP))
    except (TypeError, ValueError):
        keep = DEFAULT_KEEP
    return (Path(raw) if raw else None), max(1, keep)


def _is_backup_name(path: Path) -> bool:
    if path.suffix != ".zip":
        return False
    try:
        datetime.datetime.strptime(path.stem.partition("__")[0], _TIMESTAMP_FORMAT)
    except ValueError:
        return False
    return True


def validate_mirror_dir(mirror_dir: Path, backups_root: Path) -> Optional[str]:
    """Why `mirror_dir` cannot be used, or None when it can."""
    try:
        mirror = mirror_dir.resolve()
        source = backups_root.resolve()
    except OSError as e:
        return f"That folder cannot be used: {e}"
    if mirror == source or source in mirror.parents or mirror in source.parents:
        return "Choose a folder outside ZBB's own backups folder, ideally on another drive."
    return None


def mirror_backup(backup_path: Path, server_name: str, mirror_dir: Path, keep: int = DEFAULT_KEEP) -> Path:
    """Copy one backup into the mirror and prune the oldest copies of that
    server beyond `keep`. Returns the copy's path. Raises OSError."""
    backup_path = Path(backup_path)
    dest_dir = Path(mirror_dir) / server_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / backup_path.name
    part = dest_dir / f"{backup_path.name}{_PART_SUFFIX}"
    try:
        # Copied aside and renamed: a sync client must never see (and upload)
        # a half-written archive under its final name.
        shutil.copyfile(backup_path, part)
        os.replace(part, dest)
    except OSError:
        try:
            part.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.warning("Could not remove partial mirror copy %s: %s", part, cleanup_error)
        raise
    _prune(dest_dir, keep)
    return dest


def _prune(dest_dir: Path, keep: int) -> None:
    # Only archives named like ZBB backups: the user may keep other files there.
    copies = sorted((p for p in dest_dir.iterdir() if p.is_file() and _is_backup_name(p)),
                    key=lambda p: p.name, reverse=True)
    for old in copies[max(1, keep):]:
        try:
            old.unlink()
            logger.info("Removed old mirrored backup: %s", old.name)
        except OSError as e:
            logger.warning("Could not remove old mirrored backup %s: %s", old.name, e)
