import atexit
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _process_start_time(pid: int):
    """Creation time of a process, or None when it cannot be read."""
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception as e:  # psutil missing, process gone, access denied
        logger.debug("Process start time unavailable for pid %s: %s", pid, e)
        return None


class SingleInstanceLock:
    """Single-instance lock using atomic PID lockfile creation.

    Uses O_CREAT | O_EXCL on both Unix and Windows (Python 3) for
    atomic create-or-fail semantics, eliminating the TOCTOU race.
    """

    def __init__(self, lockfile_path: Path):
        self._lockfile = lockfile_path
        self._is_owner = False

    def try_acquire(self, _retry: bool = True) -> bool:
        try:
            self._lockfile.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._lockfile), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            try:
                # "<pid> <process start time>": the start time tells this
                # process apart from an unrelated one that later got the
                # same pid (after a hard kill or a power loss).
                os.write(fd, f"{os.getpid()} {_process_start_time(os.getpid()) or ''}".strip().encode())
            finally:
                os.close(fd)
            self._is_owner = True
            atexit.register(self.release)
            return True
        except FileExistsError:
            # One retry only: a stale file that cannot be removed used to
            # bounce between the two methods until RecursionError.
            return self._check_existing() if _retry else False
        except OSError:
            return False

    def release(self) -> None:
        if self._is_owner and self._lockfile.exists():
            try:
                self._lockfile.unlink(missing_ok=True)
            except OSError as e:
                logger.debug("Lockfile unlink ignored: %s", e)
            self._is_owner = False

    def _check_existing(self) -> bool:
        try:
            fields = self._lockfile.read_text().split()
            if fields and self._is_pid_alive(int(fields[0])) and self._is_same_process(fields):
                return False
        except (ValueError, OSError):
            logger.debug("Stale lockfile detected, removing")
        try:
            self._lockfile.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Failed to remove stale lockfile: %s", e)
            return False
        return self.try_acquire(_retry=False)

    @staticmethod
    def _is_same_process(fields: list) -> bool:
        """Whether the live process with that pid is the one that wrote the
        lock. Unknown (old lock format, no start time available) counts as
        the same process: better a rare false "already running" than two
        instances sharing one data folder."""
        if len(fields) < 2:
            return True
        current = _process_start_time(int(fields[0]))
        if current is None:
            return True
        try:
            return abs(current - float(fields[1])) < 2.0
        except ValueError:
            return True

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if sys.platform == "win32":
            try:
                import ctypes
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.OpenProcess(0x400, False, pid)
                if not handle:
                    return False
                try:
                    exit_code = ctypes.c_uint32()
                    result = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                    return bool(result) and exit_code.value == 259
                finally:
                    kernel32.CloseHandle(handle)
            except Exception as e:
                logger.debug("PID check error: %s", e)
                return False
        else:
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False
