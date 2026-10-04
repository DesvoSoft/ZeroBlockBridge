import datetime
import logging
import time
import os
import threading
from pathlib import Path
from typing import Optional
from app.core.server_events import ServerEvent
from app.core.logic import Scheduler, BackupScheduler, get_server_meta, invalidate_meta_cache
from app.services.backup_manager import BackupManager
from app.services.backup_mirror import mirror_backup, mirror_settings
from app.core.app_config import AppConfig
from app.core.constants import check_disk_space, SERVERS_DIR, ServerState
from app.services.scaffolder import pre_boot_scaffold
from app.services.sanitizer import describe_blocked, is_safe_command

logger = logging.getLogger(__name__)

class ServerOrchestrator:
    def __init__(self, manager):
        self.manager = manager
        # Set by stop_server() while a start is in flight (Java detection,
        # bytecode scan, JDK download): the launch is then abandoned.
        self._cancel_start = threading.Event()

    def start_server(self) -> bool:
        if not check_disk_space(min_gb=1):
            self.manager.events.emit(ServerEvent.NOTIFICATION, {"msg": "Not enough disk space to start server (>1GB required).", "type": "error"})
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, "[Error] Not enough disk space to start server.")
            return False

        with self.manager._start_lock:
            self._cancel_start.clear()
            try:
                return self._start_locked()
            except Exception as e:
                # Callers run this through executor.submit(), which swallows
                # exceptions: Start used to do nothing at all, silently.
                logger.exception("Server start failed")
                self.manager.state = ServerState.OFFLINE
                self.manager._stop_monitors()
                msg = f"Could not start the server: {e}"
                self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] {msg}")
                self.manager.events.emit(ServerEvent.NOTIFICATION, {"msg": msg, "type": "error"})
                return False

    def _start_locked(self) -> bool:
        manager = self.manager
        name = manager.current_server
        if not name or manager._shutting_down.is_set():
            return False

        if manager.server_runner and manager.server_runner.running:
            manager.events.emit(ServerEvent.CONSOLE_LINE, "[Error] A server is already running.")
            return False

        manager._stop_monitors()
        manager.state = ServerState.STARTING

        config = manager.get_config()
        ram = config.get("ram_allocation", "2G")

        server_dir = os.path.join(SERVERS_DIR, name)
        mc_version = "1.20.1"
        java_path = "auto"
        use_aikars = True
        required_java_cached = None
        required_java = 21
        auto_install_jdk = True
        manager._jdk_source = "unknown"
        try:
            meta = get_server_meta(name)
            if meta:
                mc_version = meta.get("version") or "1.20.1"
                required_java_cached = meta.get("required_java")
                manager._jdk_source = meta.get("jdk_source", "system")
                auto_install_jdk = meta.get("auto_install_jdk", True)
                java_path = meta.get("java_path") or "auto"
                use_aikars = meta.get("use_aikars", True)
            else:
                logger.warning(
                    "No metadata found for '%s'; using fallbacks: mc_version=%s, java=%s",
                    name, mc_version, required_java
                )
        except Exception as e:
            logger.error("Failed to read metadata: %s", e)

        port = manager.get_server_port(name)
        pre_boot_scaffold(server_dir, port=port, eula_accepted=True)

        if java_path != "auto" and not os.path.isfile(java_path):
            # A Java picked in the Launch tab that was uninstalled since.
            manager.events.emit(
                ServerEvent.CONSOLE_LINE,
                f"[Warning] Selected Java not found ({java_path}). Using auto-detection.")
            java_path = "auto"

        if java_path == "auto":
            result = manager._resolve_java_bin(server_dir, mc_version, required_java_cached, auto_install_jdk)
            if result is None:
                manager.state = ServerState.OFFLINE
                return False
            java_bin, required_java = result
        else:
            java_bin = java_path

        if self._cancel_start.is_set():
            manager.state = ServerState.OFFLINE
            manager.events.emit(ServerEvent.CONSOLE_LINE, "[System] Start cancelled.")
            return False
        return manager._launch_server(ram, java_bin, use_aikars, required_java, config)

    def stop_server(self) -> None:
        if self.manager._start_lock.locked():
            # No process yet: nothing to stop, but the start must not finish.
            self._cancel_start.set()
        with self.manager._restart_warnings_lock:
            # "Restart in 1 hour" was announced for a run that is ending.
            self.manager.restart_warnings_sent.clear()
        self.manager.state = ServerState.STOPPING
        # Full monitor teardown BEFORE stopping: the watchdog must not see the
        # STOPPED as a crash (HA-03), and heartbeat/lag/crash-reporter must not
        # stay subscribed between servers — a stray CRASHED emitted after stop
        # would write a report against the wrong server.
        self.manager._stop_monitors()
        if self.manager.server_runner:
            self.manager.server_runner.stop()
        self.manager.state = ServerState.OFFLINE

    def is_running(self) -> bool:
        return self.manager.server_runner is not None and self.manager.server_runner.running

    def memory_usage_bytes(self) -> Optional[int]:
        runner = self.manager.server_runner
        return runner.memory_usage_bytes() if runner is not None else None

    def send_command(self, cmd: str) -> bool:
        """True when the command was handed to the running server."""
        runner = self.manager.server_runner
        if not (runner and runner.running):
            return False
        safe, reason = is_safe_command(cmd)
        if not safe:
            logger.warning("Blocked unsafe command: %r - Reason: %s", cmd, reason)
            message = describe_blocked(cmd, reason)
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[Security] {message}")
            self.manager.events.emit(ServerEvent.NOTIFICATION, {"msg": message, "type": "warning"})
            return False
        runner.send_command(cmd)
        return True


class TunnelOrchestrator:
    def __init__(self, manager):
        self.manager = manager

    def start_tunnel(self) -> None:
        port = self.manager.get_server_port()
        self.manager.executor.submit(self.manager.playit_manager.start, port)

    def stop_tunnel(self) -> None:
        self.manager.playit_manager.stop(force=True)

    def reset_tunnel(self, mode: str = "full") -> None:
        self.manager.playit_manager.reset(mode)

    def get_tunnel_ip(self) -> str | None:
        return self.manager.playit_manager.current_address

    def create_tunnel_for_server(self, server_name: str) -> None:
        port = self.manager.get_server_port(server_name)
        def _create():
            try:
                self.manager.playit_manager.get_or_create_tunnel(port)
            except Exception as e:
                logger.error("Auto-tunnel creation failed for %s: %s", server_name, e)
        self.manager.executor.submit(_create)


class BackupOrchestrator:
    def __init__(self, manager):
        self.manager = manager

    def _check_auto_backup(self) -> None:
        if not self.manager.current_server:
            return
        with self.manager._backup_lock:
            if self.manager._backup_in_progress:
                return
            backup_sched = BackupScheduler(self.manager.current_server)
            if not backup_sched.is_due():
                return
            self.manager._backup_in_progress = True
        self.manager.events.emit(ServerEvent.CONSOLE_LINE, "[System] Auto-backup due. Starting...")
        self.manager.executor.submit(self._run_auto_backup)

    _SAVE_FLUSH_TIMEOUT = 30.0

    def backup_live_world(self, server_name: str, retention_count=None, reason: str = "auto"):
        """create_backup() for a server that may be running.

        A live world is zipped between `save-off` + `save-all flush` and
        `save-on`: without that the server keeps writing region files while
        they are being read, and the archive can hold torn chunks.
        """
        manager = self.manager
        live = manager.is_running() and manager.current_server == server_name
        if live:
            flushed = threading.Event()

            def _on_line(line):
                if isinstance(line, str) and "Saved the game" in line:
                    flushed.set()

            manager.events.subscribe(ServerEvent.CONSOLE_LINE, _on_line)
            try:
                manager.send_command("save-off")
                manager.send_command("save-all flush")
                if not flushed.wait(self._SAVE_FLUSH_TIMEOUT):
                    logger.warning("Backup of %s: world flush not confirmed after %.0fs", server_name,
                                   self._SAVE_FLUSH_TIMEOUT)
            finally:
                manager.events.unsubscribe(ServerEvent.CONSOLE_LINE, _on_line)
        try:
            path, error = BackupManager(server_name).create_backup(retention_count=retention_count, reason=reason)
        finally:
            if live and manager.is_running():
                manager.send_command("save-on")
        # After save-on: copying to another drive can take a while.
        if path:
            self._mirror(path, server_name)
        return path, error

    def _mirror(self, backup_path, server_name: str) -> None:
        """Copy a finished backup to the user's second folder, if one is set.
        A failure here never fails the backup itself: it is still on disk."""
        mirror_dir, keep = mirror_settings()
        if mirror_dir is None:
            return
        try:
            copy = mirror_backup(backup_path, server_name, mirror_dir, keep)
        except OSError as e:
            logger.warning("Backup copy to %s failed: %s", mirror_dir, e)
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[Warning] Backup copy to {mirror_dir} failed: {e}")
            self.manager.events.emit(ServerEvent.NOTIFICATION, {
                "msg": f"The backup was created, but copying it to {mirror_dir} failed: {e}", "type": "warning"})
            return
        self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Backup copied to {copy.parent}")

    def _run_auto_backup(self) -> None:
        try:
            try:
                config = BackupScheduler(self.manager.current_server).get_config()
                # Tagged "auto": the user's "keep last N" then rotates only
                # scheduled backups, never the ones they made by hand.
                path, error = self.backup_live_world(
                    self.manager.current_server, retention_count=config.get("retention_count"), reason="auto")
                if path:
                    note = f" ({error})" if error else ""
                    self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Auto-backup completed: {path.name}{note}")
                    self.manager.events.emit(ServerEvent.BACKUP_COMPLETED, {"path": str(path), "server": self.manager.current_server})
                else:
                    self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Auto-backup failed: {error}")
                    self.manager.events.emit(ServerEvent.BACKUP_FAILED, {"error": error, "server": self.manager.current_server})
                BackupScheduler(self.manager.current_server).mark_run()
            except Exception as exc:
                # This runs fire-and-forget on the executor — nobody calls .result()
                # on the future, so an uncaught exception here would vanish silently
                # and the user would never learn the auto-backup failed.
                logger.exception("Auto-backup task raised unexpectedly")
                self.manager.events.emit(ServerEvent.BACKUP_FAILED, {"error": str(exc), "server": self.manager.current_server})
                self.manager.events.emit(ServerEvent.NOTIFICATION, {
                    "msg": f"Auto-backup failed unexpectedly: {exc}",
                    "type": "error",
                })
        finally:
            with self.manager._backup_lock:
                self.manager._backup_in_progress = False

    def create_manual_backup(self, server_name: str) -> tuple[Path | None, str | None]:
        """Blocking user-requested backup. One backup at a time: it must not
        overlap an auto-backup or a second click zipping the same folder."""
        with self.manager._backup_lock:
            if self.manager._backup_in_progress:
                return None, "Another backup is already in progress. Try again shortly."
            self.manager._backup_in_progress = True
        try:
            path, error = self.backup_live_world(server_name, reason="manual")
            if path:
                self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Backup created: {path.name}")
            return path, error
        except Exception as e:
            logger.exception("Manual backup failed")
            return None, str(e)
        finally:
            with self.manager._backup_lock:
                self.manager._backup_in_progress = False

    def restore_backup(self, server_name: str, backup_path: str) -> bool:
        """Blocking. Refused while that server is running or starting."""
        if self.manager.is_server_active(server_name):
            return False
        ok = BackupManager(server_name).restore_backup(backup_path)
        # The restored metadata.json must be re-read, not overwritten by the
        # cached pre-restore copy on the next metadata write.
        invalidate_meta_cache(server_name)
        if ok:
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Backup restored: {Path(backup_path).name}")
        return ok

    def delete_backup(self, server_name: str, backup_path: str) -> tuple[bool, str | None]:
        ok, error = BackupManager(server_name).delete_backup(backup_path)
        if ok:
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Backup deleted: {Path(backup_path).name}")
        return ok, error

    def create_pre_update_snapshot(self, server_name: str) -> tuple[Path | None, str | None]:
        """Blocking full-server snapshot taken right before a mod update.

        Returns (path, None) only for a complete snapshot. Anything less is
        (None, error) so the caller aborts the update — a partial snapshot
        would be a rollback point that silently can't roll back.
        """
        if server_name == self.manager.current_server and self.manager.is_running():
            return None, "Stop the server before updating mods (running server locks files)."

        with self.manager._backup_lock:
            if self.manager._backup_in_progress:
                return None, "Another backup is already in progress. Try again shortly."
            self.manager._backup_in_progress = True
        try:
            path, error = BackupManager(server_name).create_backup(reason="pre_update")
            if path and error:
                # Locked files were skipped — discard the incomplete archive.
                try:
                    path.unlink()
                except OSError as exc:
                    logger.warning("Failed to discard incomplete snapshot %s: %s", path, exc)
                path = None
            if not path:
                logger.warning("Pre-update snapshot failed for %s: %s", server_name, error)
                self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Pre-update snapshot failed: {error}")
                self.manager.events.emit(ServerEvent.BACKUP_FAILED, {"error": error, "server": server_name})
                return None, error
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Pre-update snapshot created: {path.name}")
            self.manager.events.emit(ServerEvent.BACKUP_COMPLETED, {"path": str(path), "server": server_name})
            return path, None
        finally:
            with self.manager._backup_lock:
                self.manager._backup_in_progress = False


class SchedulerOrchestrator:
    def __init__(self, manager):
        self.manager = manager
        # get_status() reports missed=True on every tick for the rest of the
        # day — notify the user only once per day, not every 30s.
        self._missed_notified_date = None

    def _check_scheduled_restart(self) -> None:
        service = Scheduler(self.manager.current_server)
        status = service.get_status()
        if not status:
            return
        with self.manager._restart_warnings_lock:
            key, message = Scheduler.get_warning_message(status["remaining_seconds"], self.manager.restart_warnings_sent)
            if key:
                self.manager._send_system_message(message)
                self.manager.restart_warnings_sent.add(key)

        if status["is_due"]:
            self.manager.events.emit(ServerEvent.CONSOLE_LINE, "[System] Scheduled restart due. Initiating final countdown...")
            self.manager.events.emit(ServerEvent.REQUEST_RESTART, {"reason": "scheduled"})
            service.update_last_run()
            with self.manager._restart_warnings_lock:
                self.manager.restart_warnings_sent.clear()
        elif status.get("missed") and self._missed_notified_date != datetime.date.today():
            self._missed_notified_date = datetime.date.today()
            logger.warning(
                "Scheduled restart for '%s' was missed (target passed >120s ago). "
                "Next window: tomorrow at configured time.",
                self.manager.current_server
            )
            self.manager.events.emit(ServerEvent.NOTIFICATION, {
                "msg": "Scheduled restart was missed (system was busy). Next attempt tomorrow.",
                "type": "warning",
            })

    def _start_tick_loop(self) -> None:
        if self.manager._tick_running:
            logger.warning("Tick loop already running — skipping duplicate start.")
            return
        self.manager._tick_running = True

        def _loop():
            last_sched_check = 0.0
            last_player_emit = 0.0
            last_player_count = None

            while self.manager._tick_running:
                now = time.time()

                try:
                    if getattr(self.manager, "_heartbeat", None):
                        self.manager._heartbeat.tick(now)

                    # Player sync — checked 1x/sec, emitted only on change
                    # (join/leave already emit; this is a safety-net resync).
                    if self.manager.server_runner and self.manager.server_runner.running:
                        if now - last_player_emit >= 1.0:
                            count = self.manager.server_runner.player_count
                            if count != last_player_count:
                                self.manager.events.emit(ServerEvent.PLAYER_COUNT, count)
                                last_player_count = count
                            last_player_emit = now

                    if now - last_sched_check >= AppConfig.SCHEDULER_CHECK_INTERVAL:
                        last_sched_check = now
                        if self.manager.server_runner and self.manager.server_runner.running and self.manager.current_server:
                            # Independent: a failing restart check must not
                            # take the auto-backup check down with it.
                            try:
                                self._check_scheduled_restart()
                            except Exception:
                                logger.exception("ServerTickThread: scheduled-restart check failed")
                            try:
                                self.manager.scheduled_commands.tick()
                            except Exception:
                                logger.exception("ServerTickThread: scheduled-commands check failed")
                            try:
                                self.manager.performance.sample()
                                self.manager.spark.tick()
                                self.manager._player_history.checkpoint()
                            except Exception:
                                logger.exception("ServerTickThread: performance sample failed")
                            self.manager.backup_orchestrator._check_auto_backup()
                except Exception:
                    # A single bad tick (e.g. corrupted metadata.json) must never kill this
                    # daemon thread — that would silently stop scheduling/backup/heartbeat
                    # for the rest of the session with no visible error.
                    logger.exception("ServerTickThread: unhandled error in tick iteration")

                # 100ms cadence: fastest consumer (player sync) only needs 1s;
                # heartbeat/scheduler decide on 30-60s intervals.
                elapsed = time.time() - now
                sleep_time = max(0.0, 0.1 - elapsed)
                time.sleep(sleep_time)

        self.manager._tick_thread = threading.Thread(target=_loop, daemon=True, name="ServerTickThread")
        self.manager._tick_thread.start()
