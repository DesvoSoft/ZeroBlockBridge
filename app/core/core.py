import logging
import threading
import time
import os
from typing import Optional, Any
from concurrent.futures import ThreadPoolExecutor

from app.core.server_events import EventBus, ServerEvent
from app.core.constants import ServerState, SERVERS_DIR
import datetime

from app.core.logic import (
    ServerRunner, ServerStartError, load_config, save_config, Scheduler, BackupScheduler,
    get_server_meta, update_server_meta, migrate_legacy_metadata,
    invalidate_meta_cache, create_junction,
)
from app.services.watchdog import Watchdog
from app.services.lag_monitor import LagMonitor
from app.services.heartbeat import HeartbeatMonitor
from app.core.playit_manager import PlayitManager

from app.services.console_buffer import CircularBuffer
from app.core.app_config import AppConfig
from app.core.version_manager import VersionManager
from app.services.java_installer import JdkManagerInstance
from app.services.java_detector import JavaDetector, get_required_java
from app.services.bytecode_analyzer import analyze_jar_bytecode

logger = logging.getLogger(__name__)

from app.core.orchestrators import ServerOrchestrator, BackupOrchestrator, TunnelOrchestrator, SchedulerOrchestrator
from app.core.provisioning import resolve_required_java

# server.jar may still be renamed by the Forge installer when a launch
# starts; poll briefly before the bytecode scan.
_JAR_WAIT_POLLS = 10
_JAR_WAIT_INTERVAL = 0.5


class ServerExistsError(Exception):
    """Raised when importing a server whose name already exists."""

class ZBBManager:
    """
    Central orchestrator for ZeroBlockBridge logic.
    Decouples UI from the server lifecycle, background monitors, and tunneling.
    """
    def __init__(self, event_bus: EventBus) -> None:
        self.events = event_bus
        self.current_server: Optional[str] = None
        self.server_runner: Optional[ServerRunner] = None
        self.state: ServerState = ServerState.OFFLINE
        self.executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ZBB_Worker")
        
        # Monitors
        self._watchdog: Optional[Watchdog] = None
        self._lag_monitor: Optional[LagMonitor] = None
        self._heartbeat: Optional[HeartbeatMonitor] = None
        self._crash_reporter = None
        
        # Scheduler State
        self._tick_thread: Optional[threading.Thread] = None
        self._tick_running = False
        
        # Start lock -- prevents concurrent start_server calls and protects _jdk_source
        self._start_lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._mod_install_lock = threading.Lock()
        self._jdk_source: str = "unknown"
        self.restart_warnings_sent: set = set()
        self._restart_warnings_lock = threading.Lock()
        self._backup_in_progress = False
        self._backup_lock = threading.Lock()
        # Set by shutdown(): in-flight starts/restarts must not relaunch a
        # server the app is closing.
        self._shutting_down = threading.Event()

        # Buffers
        self.console_buffer = CircularBuffer(max_size=1000)
        self.tunnel_buffer = CircularBuffer(max_size=1000)
        
        # External Services
        self.version_manager = VersionManager()
        self.playit_manager = PlayitManager(
            console_callback=lambda line: self.events.emit(ServerEvent.TUNNEL_CONSOLE_LINE, line),
            status_callback=self._on_playit_status,
            notification_callback=lambda msg, t_type: self.events.emit(ServerEvent.NOTIFICATION, {"msg": msg, "type": t_type})
        )
        
        # Internal Subscriptions
        self.events.subscribe(ServerEvent.REQUEST_RESTART, self._handle_restart_request)
        self.events.subscribe(ServerEvent.REQUEST_MOD_INSTALL, self._handle_mod_install_request)
        self.events.subscribe(ServerEvent.CONSOLE_LINE, lambda line: self.console_buffer.append(line))
        self.events.subscribe(ServerEvent.TUNNEL_CONSOLE_LINE, lambda line: self.tunnel_buffer.append(line))

        self.events.subscribe(ServerEvent.READY, self._on_server_ready)

        # Discord Webhook (optional — only active if URL is configured)
        self._discord_webhook = None
        self._init_discord_webhook()

        # First/last seen + playtime per server; closes open sessions on STOPPED.
        from app.services.player_history import PlayerHistoryTracker
        self._player_history = PlayerHistoryTracker(self.events, lambda: self.current_server)

        # Orchestrators
        self.server_orchestrator = ServerOrchestrator(self)
        self.backup_orchestrator = BackupOrchestrator(self)
        self.tunnel_orchestrator = TunnelOrchestrator(self)
        self.scheduler_orchestrator = SchedulerOrchestrator(self)
        # Player management (whitelist/ops/bans/kick + roster). Blocking calls —
        # the UI uses it from worker threads.
        from app.core.players import PlayerOrchestrator
        self.players = PlayerOrchestrator(self)
        # Console commands on a timer (announcements, save-all); ticked by
        # the scheduler loop while the server runs.
        from app.core.scheduled_commands import ScheduledCommandRunner
        self.scheduled_commands = ScheduledCommandRunner(self)
        # Memory / players / lag warnings over time, sampled by the scheduler
        # loop; shown in the Performance dialog.
        from app.services.performance_history import PerformanceHistory
        self.performance = PerformanceHistory(
            self.events, lambda: self.current_server, self.server_memory_usage, self._online_player_count)
        # Real TPS / tick duration / CPU when the server runs spark.
        from app.services.spark_monitor import SparkMonitor
        self.spark = SparkMonitor(self, get_server_meta, self.performance.record_tps)

    def _init_discord_webhook(self) -> None:
        from app.services.settings_manager import SettingsManager
        from app.services.discord_webhook import (
            DiscordWebhookService, SETTING_EVENT_KEYS, DEFAULT_EVENT_PREFS,
        )
        settings = SettingsManager()
        url = settings.get("discord_webhook_url", "")
        if url:
            prefs = settings.get("webhook_events", {}) or {}
            enabled = {event for key, event in SETTING_EVENT_KEYS.items()
                       if prefs.get(key, DEFAULT_EVENT_PREFS.get(key, False))}
            self._discord_webhook = DiscordWebhookService(
                url, self.events,
                server_name_getter=lambda: self.current_server or "",
                enabled_events=enabled,
                username=settings.get("webhook_username", ""),
                avatar_url=settings.get("webhook_avatar_url", ""),
                crash_mention_role=settings.get("webhook_crash_mention_role", ""),
                templates=settings.get("webhook_templates", {}),
            )
            logger.info("Discord webhook active (%d events)", len(enabled))

    def reload_discord_webhook(self) -> None:
        """Re-create the Discord service after the webhook URL changed in settings."""
        if self._discord_webhook:
            self._discord_webhook.stop()
            self._discord_webhook = None
        self._init_discord_webhook()

    def _on_server_ready(self, data: Any = None) -> None:
        self.state = ServerState.ONLINE

    def _on_playit_status(self, status: str, ip: str) -> None:
        config = self.get_config()
        display_ip = ip
        dns = None
        if ip:
            domain_suffixes = (".ply.gg", ".playit.gg", ".joinmc.link")
            if any(s in ip for s in domain_suffixes):
                dns = ip
                display_ip = ""
        # Saved DNS from config is the last-resort fallback, not the override
        if status == "Online" and not dns and config.get("playit_dns"):
            dns = config["playit_dns"]
            display_ip = config["playit_dns"]
        
        is_guest = self.playit_manager.api_client.is_read_only
        self.events.emit(ServerEvent.TUNNEL_STATUS, {"status": status, "ip": display_ip, "dns": dns, "is_guest": is_guest})

    def _save_jdk_metadata(self, required_java: int, jdk_source: str) -> None:
        if not self.current_server:
            return
        if not os.path.exists(os.path.join(SERVERS_DIR, self.current_server, "metadata.json")):
            return
        update_server_meta(self.current_server, {"required_java": required_java, "jdk_source": jdk_source})

    # --- Configuration ---
    def get_config(self) -> dict:
        return load_config()

    def update_config(self, key: str, value: Any) -> dict:
        config = load_config()
        config[key] = value
        save_config(config)
        return config

    # --- Core Server Operations ---
    def bootstrap(self) -> None:
        logger.info("[ZBBManager] Bootstrapping core services...")
        migrate_legacy_metadata()
        self._start_tick_loop()

    def is_busy(self) -> bool:
        """True while a server is running or about to be: a start in flight,
        a watchdog restart waiting out its backoff, or a restart cycle. During
        all of these `server_runner.running` can be False, yet current_server
        still belongs to that server."""
        watchdog = self._watchdog
        return (self.is_running() or self._start_lock.locked() or self._restart_lock.locked()
                or (watchdog is not None and watchdog.restart_pending))

    def is_server_active(self, server_name: str) -> bool:
        """Whether `server_name` is the one running / starting / restarting."""
        if not self.is_busy():
            return False
        runner = self.server_runner
        return server_name == self.current_server or (runner is not None and runner.server_name == server_name)

    def select_server(self, server_name: str) -> bool:
        """Point the manager at `server_name`. Refused (False) while another
        server is busy: repointing then would run commands, backups and crash
        reports against the wrong server."""
        if server_name == self.current_server:
            invalidate_meta_cache(server_name)
            return True
        # Taken so a start cannot begin between the check and the assignment.
        if not self._start_lock.acquire(blocking=False):
            return False
        try:
            watchdog = self._watchdog
            if (self.is_running() or self._restart_lock.locked()
                    or (watchdog is not None and watchdog.restart_pending)):
                return False
            self.current_server = server_name
            invalidate_meta_cache(server_name)
            return True
        finally:
            self._start_lock.release()

    def _auto_install_java(self, required_java: int) -> Optional[str]:
        try:
            java_bin = JdkManagerInstance.ensure_java(required_java)
            self._jdk_source = "portable"
            self._save_jdk_metadata(required_java, "portable")
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Using auto-installed JDK {required_java} at {java_bin}")
            self.events.emit(ServerEvent.STARTING, {"jdk_source": "portable", "required_java": required_java})
            return java_bin
        except Exception as e:
            logger.error("Auto-install failed: %s", e)
            return None

    def _launch_server(self, ram: str, java_bin: str, use_aikars: bool, required_java: int, config: dict) -> bool:
        self.server_runner = ServerRunner(self.current_server, ram, self.events, java_bin=java_bin, use_aikars=use_aikars)
        self._setup_monitors(config)
        try:
            self.server_runner.start()
        except ServerStartError as e:
            # start() already emitted CONSOLE_LINE + NOTIFICATION with the
            # specific reason — without this, state stayed STARTING forever
            # since the process never spawned and nothing else flips it back.
            logger.warning("Server start aborted: %s", e)
            self.state = ServerState.OFFLINE
            self._stop_monitors()
            return False
        self._save_jdk_metadata(required_java, self._jdk_source)
        self.events.emit(ServerEvent.STARTING, {"jdk_source": self._jdk_source, "required_java": required_java})
        return True

    def _resolve_java_bin(self, server_dir: str, mc_version: str,
                          required_java_cached: Optional[int],
                          auto_install_jdk: bool) -> Optional[tuple[str, int]]:
        """(java_bin, required_java) for launching, or None after emitting
        the reason. Order: exact system match > newer supported system Java
        (warning) > auto-installed portable JDK."""
        required_java = self._required_java_for_launch(server_dir, mc_version, required_java_cached)
        all_javas = JavaDetector().detect_all()

        if not all_javas:
            return self._auto_install_or_fail(
                required_java, auto_install_jdk,
                attempt=f"No Java installation found. Attempting to auto-install JDK {required_java}...",
                disabled="No Java installation found and auto-install is disabled in server settings.",
                failed=f"No Java found and auto-install JDK {required_java} failed.",
            )

        exact = sorted((j for j in all_javas if j.major == required_java), key=lambda j: j.is_jdk, reverse=True)
        if exact:
            self._jdk_source = "system"
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Using Java {exact[0].major} ({exact[0].source})")
            return (exact[0].path, required_java)

        best = max(all_javas, key=lambda j: j.major)
        if required_java < best.major <= AppConfig.MAX_SUPPORTED_JAVA:
            self._jdk_source = "system"
            msg = f"Running with Java {best.major}. Recommended: Java {required_java}."
            self.events.emit(ServerEvent.NOTIFICATION, {"msg": msg, "type": "warning"})
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[Warning] {msg}")
            return (best.path, required_java)

        if best.major > AppConfig.MAX_SUPPORTED_JAVA:
            return self._auto_install_or_fail(
                required_java, auto_install_jdk,
                attempt=f"Java {best.major} detected but unstable. Attempting to auto-install JDK {required_java}...",
                disabled=f"Java {best.major} detected (experimental). Auto-install disabled. Install Java {required_java} manually.",
                failed=f"Java {best.major} detected (experimental). This server needs Java {required_java}, and auto-install failed.",
            )
        return self._auto_install_or_fail(
            required_java, auto_install_jdk,
            attempt=f"Java {best.major} too low. Attempting to auto-install JDK {required_java}...",
            disabled=f"Java {best.major} too low. Auto-install disabled. Install Java {required_java} manually.",
            failed=f"Java version too low. Required Java {required_java}, detected Java {best.major}. Auto-install failed.",
        )

    def _required_java_for_launch(self, server_dir: str, mc_version: str,
                                  required_java_cached: Optional[int]) -> int:
        version_map_java = get_required_java(mc_version)
        if required_java_cached and required_java_cached >= version_map_java:
            required_java, source = required_java_cached, "cached-metadata"
        else:
            self.events.emit(ServerEvent.CONSOLE_LINE, "[System] Analyzing Java requirements from server jar...")
            bytecode_java = self._scan_server_jar(os.path.join(server_dir, "server.jar"))
            required_java = resolve_required_java(bytecode_java, version_map_java)
            source = "bytecode" if required_java == bytecode_java else "version-map"
            # Cache whichever source won; the bytecode result used to be skipped
            # here, so jars needing a newer Java were re-scanned on every start.
            update_server_meta(self.current_server, {"required_java": required_java})
        self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Java {required_java} required (source: {source})")
        return required_java

    def _scan_server_jar(self, jar_path: str) -> Optional[int]:
        for _ in range(_JAR_WAIT_POLLS):
            if os.path.exists(jar_path) and os.path.getsize(jar_path) > 0:
                break
            time.sleep(_JAR_WAIT_INTERVAL)
        else:
            return None
        try:
            return analyze_jar_bytecode(jar_path)
        except Exception as e:
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[Warning] Bytecode analysis crashed: {e}")
            return None

    def _auto_install_or_fail(self, required_java: int, auto_install_jdk: bool, *,
                              attempt: str, disabled: str, failed: str) -> Optional[tuple[str, int]]:
        if not auto_install_jdk:
            self._emit_launch_error(disabled)
            return None
        self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] {attempt}")
        java_bin = self._auto_install_java(required_java)
        if not java_bin:
            self._emit_launch_error(failed)
            return None
        self._jdk_source = "portable"
        return (java_bin, required_java)

    def _emit_launch_error(self, msg: str) -> None:
        self.events.emit(ServerEvent.NOTIFICATION, {"msg": msg, "type": "error"})
        self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] {msg}")

    def start_server(self) -> bool:
        return self.server_orchestrator.start_server()



    def load_server_manually(self, folder_path: str) -> bool:
        """Imports an existing server by creating a link in the servers directory."""
        server_name = os.path.basename(folder_path.rstrip("\\/"))
        link_path = os.path.join(SERVERS_DIR, server_name)

        if os.path.exists(link_path):
            raise ServerExistsError(f"A server named '{server_name}' already exists.")

        try:
            create_junction(folder_path, link_path)

            # Create a default metadata.json if missing
            if not os.path.exists(os.path.join(link_path, "metadata.json")):
                jar_name = "server.jar"
                if not os.path.exists(os.path.join(link_path, jar_name)):
                    jars = [f for f in os.listdir(link_path) if f.endswith(".jar")]
                    if jars: jar_name = jars[0]
                update_server_meta(server_name, {
                    "name": server_name,
                    "type": "Vanilla",
                    "version": "Unknown",
                    "java_path": "auto",
                    "advanced_mode": False,
                    "use_aikars": True,
                    "custom_jar": jar_name
                })

            return True
        except Exception:
            if os.path.lexists(link_path):
                # Remove only the link, never the target's contents:
                # junctions delete via rmdir, symlinks via unlink.
                try:
                    os.unlink(link_path)
                except OSError:
                    try:
                        os.rmdir(link_path)
                    except OSError as cleanup_err:
                        logger.warning("Failed to cleanup link after error: %s", cleanup_err)
            raise

    def stop_server(self) -> None:
        self.server_orchestrator.stop_server()

    def send_command(self, cmd: str) -> bool:
        return self.server_orchestrator.send_command(cmd)

    def is_running(self) -> bool:
        return self.server_orchestrator.is_running()

    def server_memory_usage(self) -> Optional[int]:
        """Resident memory (bytes) of the running server, or None."""
        return self.server_orchestrator.memory_usage_bytes()

    def create_manual_backup(self, server_name: str) -> tuple[Optional[Any], Optional[str]]:
        """Blocking -- call from a worker thread, never the Tk main loop."""
        return self.backup_orchestrator.create_manual_backup(server_name)

    def restore_backup(self, server_name: str, backup_path: str) -> bool:
        """Blocking -- call from a worker thread, never the Tk main loop."""
        return self.backup_orchestrator.restore_backup(server_name, backup_path)

    def _online_player_count(self) -> int:
        runner = self.server_runner
        return runner.player_count if runner is not None and runner.running else 0

    def get_scheduled_commands(self, server_name: str) -> list:
        from app.core.scheduled_commands import load_tasks
        return load_tasks(server_name)

    def set_scheduled_commands(self, server_name: str, tasks: list) -> tuple[bool, Optional[str]]:
        """Replace a server's scheduled commands. (False, reason) when a task
        is not valid; nothing is saved then."""
        from app.core.scheduled_commands import ScheduledCommandError, save_tasks
        try:
            save_tasks(server_name, tasks)
        except ScheduledCommandError as e:
            return False, str(e)
        return True, None

    def delete_backup(self, server_name: str, backup_path: str) -> tuple[bool, Optional[str]]:
        return self.backup_orchestrator.delete_backup(server_name, backup_path)

    def create_pre_update_snapshot(self, server_name: str) -> tuple[Optional[Any], Optional[str]]:
        """Blocking -- call from a worker thread, never the Tk main loop."""
        return self.backup_orchestrator.create_pre_update_snapshot(server_name)

    # --- Maintenance (App Settings dialog) ---
    def list_managed_jdks(self) -> list:
        """Cached JDKs with size on disk. Walks dirs -- call from a thread."""
        return JdkManagerInstance.list_installed()

    def purge_jdk(self, version: int) -> bool:
        """Delete one cached JDK. Refused while a server is running."""
        if self.is_running():
            logger.warning("Refusing to purge JDK %d: server is running", version)
            return False
        JdkManagerInstance.purge_cache(version)
        return True

    def purge_unused_jdks(self) -> bool:
        """Delete cached JDKs no server references. Refused while running."""
        if self.is_running():
            logger.warning("Refusing to purge unused JDKs: server is running")
            return False
        JdkManagerInstance.purge_unused_jdks()
        return True

    def purge_crash_reports(self) -> int:
        """Delete crash_reports dirs for every server. Returns dirs removed."""
        import shutil
        from pathlib import Path
        from app.core.constants import SERVERS_DIR
        removed = 0
        servers_dir = Path(SERVERS_DIR)
        if not servers_dir.exists():
            return 0
        for folder in servers_dir.iterdir():
            reports = folder / "crash_reports"
            if reports.is_dir():
                shutil.rmtree(reports, ignore_errors=True)
                removed += 1
        return removed

    # --- Monitors ---
    def _setup_monitors(self, config: dict) -> None:
        from app.services.crash_reporter import CrashReporter
        self._lag_monitor = LagMonitor(event_emitter=self.events)
        self._heartbeat = HeartbeatMonitor(
            event_emitter=self.events,
            server_runner_getter=lambda: self.server_runner,
        )
        self._heartbeat.start()
        max_retries = config.get("watchdog_max_retries", 3)
        self._watchdog = Watchdog(self.server_runner, self.events, max_retries=max_retries)
        self._watchdog.listen()
        self._crash_reporter = CrashReporter(
            events=self.events,
            server_name_getter=lambda: self.current_server,
            console_buffer_getter=lambda: self.console_buffer,
            server_runner_getter=lambda: self.server_runner,
            config_getter=self.get_config,
        )
        self.events.subscribe(ServerEvent.CRASHED, self._on_server_crashed)

    def _stop_monitors(self) -> None:
        if self._heartbeat: self._heartbeat.stop()
        if self._watchdog: self._watchdog.stop()
        if self._lag_monitor: self._lag_monitor.stop()
        if self._crash_reporter: self._crash_reporter.stop()

    def _on_server_crashed(self, payload: Any = None) -> None:
        if payload is None:
            payload = {}
        reason = payload.get("reason", "unknown")
        retry = payload.get("retry")
        detail = payload.get("detail")
        logger.error("[ZBBManager] Server crashed: reason=%s retry=%s detail=%s", reason, retry, detail)
        msg = f"Server crashed: {reason}"
        if retry is not None:
            msg += f" (attempt {retry})"
        if detail:
            msg += f"\n{detail}"
        notification = {"msg": msg, "type": "error"}
        missing_mod_ids = payload.get("missing_mod_ids") or []
        if reason == "mod_dependency_error" and missing_mod_ids:
            notification["action"] = "mod_dependency_fix"
            notification["missing_mod_ids"] = missing_mod_ids
        self.events.emit(ServerEvent.NOTIFICATION, notification)
        if self.current_server:
            try:
                meta = get_server_meta(self.current_server) or {}
                history = meta.get("crash_history", [])
                history.append({
                    "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                    "reason": reason,
                    "exit_code": payload.get("exit_code"),
                    "retry": retry,
                })
                update_server_meta(self.current_server, {"crash_history": history[-10:]})
            except Exception as e:
                logger.warning("Failed to write crash_history: %s", e)

    # --- Tunnel Management ---
    def get_server_port(self, server_name: Optional[str] = None) -> int:
        target = server_name or self.current_server
        if not target: return 25565
        from app.services.server_properties import load_server_properties
        # A hand-edited or half-saved server.properties must not turn Start
        # into a silent no-op: fall back to the default port.
        try:
            port = int(load_server_properties(target).get("server-port", 25565))
        except (ValueError, OSError) as e:
            logger.warning("Invalid server-port for %s (%s); using 25565", target, e)
            return 25565
        if not 1 <= port <= 65535:
            logger.warning("server-port %d out of range for %s; using 25565", port, target)
            return 25565
        return port

    def create_tunnel_for_server(self, server_name: str) -> None:
        self.tunnel_orchestrator.create_tunnel_for_server(server_name)

    # --- Provisioning ---
    def provision_server(self, config: dict, progress=None, should_cancel=None):
        """Create a server from wizard config (blocking; call off the UI
        thread). Returns a ProvisionResult; console output goes to
        CONSOLE_LINE."""
        from app.core.provisioning import ServerProvisioner
        provisioner = ServerProvisioner(
            log=lambda line: self.events.emit(ServerEvent.CONSOLE_LINE, line),
            get_server_port=self.get_server_port,
            create_tunnel=self.create_tunnel_for_server,
            jdk_manager=JdkManagerInstance,
        )
        return provisioner.provision(config, progress, should_cancel)

    def start_tunnel(self) -> None:
        self.tunnel_orchestrator.start_tunnel()

    def stop_tunnel(self) -> None:
        self.tunnel_orchestrator.stop_tunnel()

    def reset_tunnel(self, mode: str = "full") -> None:
        self.tunnel_orchestrator.reset_tunnel(mode)

    def get_tunnel_ip(self) -> Optional[str]:
        return self.tunnel_orchestrator.get_tunnel_ip()

    def link_playit_manually(self, setup_code: str) -> bool:
        """Link the account manually using a setup code."""
        return self.playit_manager.link_manually(setup_code)

    # --- Scheduler & Lifecycle ---
    def _start_tick_loop(self) -> None:
        self.scheduler_orchestrator._start_tick_loop()

    def _send_system_message(self, message: str) -> None:
        """Sends a message to the console and in-game via CommandSanitizer."""
        if self.server_runner and self.server_runner.running:
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] {message}")
            self.send_command(f"say {message}")

    def _handle_restart_request(self, data: Optional[dict] = None) -> None:
        """Handles internal requests to restart the server gracefully."""
        def _restart():
            if not self._restart_lock.acquire(blocking=False):
                logger.warning("[ZBBManager] Restart already in progress, ignoring duplicate request.")
                return
            try:
                reason = (data or {}).get("reason", "manual")
                self.events.emit(ServerEvent.CONSOLE_LINE, f"[ZBBManager] Handling restart request (reason: {reason})...")

                for i in [5, 4, 3, 2, 1]:
                    self._send_system_message(f"Restarting in {i}...")
                    if self._shutting_down.wait(1):
                        return

                self._send_system_message("Restarting NOW!")

                scheduler = Scheduler(self.current_server)
                schedule = scheduler.get_schedule()
                if schedule and schedule.get("backup_on_restart", False):
                    self.events.emit(ServerEvent.CONSOLE_LINE, "[System] Initiating async auto-backup before restart...")

                    def _do_backup():
                        try:
                            retention = BackupScheduler(self.current_server).get_config().get("retention_count")
                            path, error = self.backup_orchestrator.backup_live_world(
                                self.current_server, retention_count=retention, reason="auto")
                        except Exception as e:
                            logger.error("Backup during restart failed: %s", e)
                            self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Auto-backup failed: {e}")
                            return
                        if path:
                            self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Auto-backup completed: {os.path.basename(path)}")
                        else:
                            self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Auto-backup failed: {error}")

                    # Dedicated thread, not the shared executor: _restart already
                    # occupies a pool worker, and blocking on a future from the
                    # same pool is the classic starvation deadlock pattern.
                    backup_thread = threading.Thread(target=_do_backup, daemon=True, name="RestartBackup")
                    backup_thread.start()
                    backup_thread.join(timeout=300)
                    if backup_thread.is_alive():
                        logger.error("Backup during restart still running after 300s; proceeding with restart.")
                    time.sleep(1)

                self.stop_server()

                timeout = AppConfig.SERVER_STOP_TIMEOUT
                while timeout > 0:
                    if not self.server_runner or not self.server_runner.running: break
                    time.sleep(1)
                    timeout -= 1

                if self._shutting_down.wait(5):
                    return
                if self.start_server():
                    if self._shutting_down.wait(AppConfig.SERVER_START_WAIT):
                        return
                    if self.is_running():
                        self.events.emit(ServerEvent.CONSOLE_LINE, "[System] OK - Scheduled restart completed successfully! Server is back online.")
                        return
                self.events.emit(ServerEvent.CONSOLE_LINE, "[System] ERROR: Server failed to restart automatically. Please check logs.")
                self.events.emit(ServerEvent.NOTIFICATION, {
                    "msg": "Server did not come back after the restart. Check the console.", "type": "error"})
            except Exception as e:
                # executor.submit() swallows exceptions: without this a failed
                # restart left the server down with no trace anywhere.
                logger.exception("Restart failed")
                self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Restart failed: {e}")
                self.events.emit(ServerEvent.NOTIFICATION, {"msg": f"Restart failed: {e}", "type": "error"})
            finally:
                self._restart_lock.release()

        self.executor.submit(_restart)

    def _handle_mod_install_request(self, data: Optional[dict] = None) -> None:
        """Handles requests to auto-install missing mod dependencies from Modrinth."""
        def _install():
            if not self._mod_install_lock.acquire(blocking=False):
                logger.warning("[ZBBManager] Mod install already in progress, ignoring duplicate request.")
                return
            try:
                missing_ids = (data or {}).get("missing_mod_ids", [])
                server_name = (data or {}).get("server_name") or self.current_server
                if not missing_ids or not server_name:
                    return

                from app.services.modrinth import ModrinthClient, install_missing_mods

                meta = get_server_meta(server_name) or {}
                mc_version = meta.get("version", "1.20.1")
                stype = meta.get("type", "Vanilla").lower()
                loader = stype if stype in ("fabric", "forge") else None
                if not loader:
                    self.events.emit(ServerEvent.NOTIFICATION, {
                        "msg": "Cannot auto-install mods: server is not Fabric or Forge.", "type": "error"
                    })
                    return

                self.events.emit(ServerEvent.CONSOLE_LINE,
                                  f"[ModInstall] Resolving {len(missing_ids)} missing mod(s) via Modrinth...")
                result = install_missing_mods(ModrinthClient(), missing_ids, server_name, mc_version, loader)

                installed, failed, unresolved = result["installed"], result["failed"], result["unresolved"]
                if installed:
                    self.events.emit(ServerEvent.CONSOLE_LINE, f"[ModInstall] Installed: {', '.join(installed)}")

                parts = []
                if installed: parts.append(f"{len(installed)} installed")
                if failed: parts.append(f"{len(failed)} failed")
                if unresolved: parts.append(f"{len(unresolved)} not found on Modrinth")
                msg = "Mod auto-install: " + ", ".join(parts) if parts else "No mods were installed."
                toast_type = "success" if installed and not failed and not unresolved else ("warning" if installed else "error")
                self.events.emit(ServerEvent.NOTIFICATION, {"msg": msg, "type": toast_type})

                if installed:
                    self.events.emit(ServerEvent.CONSOLE_LINE, "[ModInstall] Restart the server to load newly installed mods.")
            finally:
                self._mod_install_lock.release()

        self.executor.submit(_install)

    def shutdown(self) -> None:
        """Cleanly stops all services on app exit.

        Independent subsystems (monitors, tunnel, tick-loop) are stopped
        concurrently while the Minecraft server gracefully drains, so the
        overall wall-clock time is dominated by the server stop rather
        than the sum of all timeouts.
        """
        # 1. Signal the tick loop to exit (non-blocking flag flip)
        self._shutting_down.set()
        self._tick_running = False
        self.scheduled_commands.stop()
        self.performance.stop()
        self.spark.stop()
        if self._discord_webhook:
            self._discord_webhook.stop()

        # 2. Stop monitors immediately (they are just event listeners)
        self._stop_monitors()

        # 3. Stop tunnel and server concurrently — they are independent.
        #    NOTE: Do NOT set _shutdown_done = True here. The flag is set only
        #    after the tunnel thread completes. If join() times out before
        #    stop() finishes, the atexit backstop in PlayitManager will still
        #    fire the by-name taskkill to guarantee no orphaned playit.exe.
        tunnel_thread = threading.Thread(
            target=self._safe_stop_tunnel, daemon=True, name="ShutdownTunnel"
        )
        tunnel_thread.start()

        # Server stop (sends 'stop' command, waits for graceful exit)
        self.stop_server()
        if self.server_runner and self.server_runner.process:
            try:
                self.server_runner.process.wait(timeout=5)
            except Exception as e:
                logger.debug("Error waiting for server process: %s", e)

        # 4. Wait for tick thread — short timeout since it runs at 100ms
        if self._tick_thread and self._tick_thread.is_alive():
            self._tick_thread.join(timeout=2.0)

        # 5. Wait for tunnel teardown to finish (stop() blocks until process
        #    is confirmed dead, so this join is almost always instant).
        tunnel_thread.join(timeout=5.0)

        # 6. Mark playit as done AFTER the tunnel is confirmed stopped, so
        #    the atexit backstop doesn't skip the by-name kill prematurely.
        self.playit_manager._shutdown_done = True

        # 7. Drain the thread pool. cancel_futures drops queued-but-not-started
        #    tasks; wait=True blocks until running tasks finish (bounded by the
        #    server stop that already happened above, so this is near-instant).
        try:
            self.executor.shutdown(wait=True, cancel_futures=True)
        except Exception as e:
            logger.debug("Error shutting down executor: %s", e)

    def _safe_stop_tunnel(self) -> None:
        """Stop tunnel in a background thread, swallowing exceptions."""
        try:
            self.stop_tunnel()
        except Exception as e:
            logger.debug("Tunnel stop during shutdown: %s", e)
