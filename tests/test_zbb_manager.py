import pytest
from unittest.mock import MagicMock, patch
from app.core.core import ZBBManager
from app.core.constants import ServerState
from app.core.logic import ServerStartError
from app.core.server_events import EventBus, ServerEvent

@pytest.fixture
def event_bus():
    return EventBus()

@pytest.fixture(autouse=True)
def no_jar_wait(monkeypatch):
    # start_server polls for server.jar; the tests patch os.path.exists to
    # False, so without this each launch test sleeps the full wait.
    monkeypatch.setattr("app.core.core._JAR_WAIT_INTERVAL", 0)

@pytest.fixture
def manager(event_bus):
    with patch("app.core.playit_manager.PlayitManager"):
        return ZBBManager(event_bus)


class TestSelectServer:
    """current_server must not move while a server is running or about to be."""

    def test_select_when_idle(self, manager):
        assert manager.select_server("a") is True
        assert manager.current_server == "a" and not manager.is_busy()

    def test_refused_while_running(self, manager):
        manager.select_server("a")
        manager.server_runner = MagicMock(running=True, server_name="a")
        assert manager.select_server("b") is False
        assert manager.current_server == "a"
        assert manager.is_server_active("a") and not manager.is_server_active("b")

    def test_refused_while_start_in_flight(self, manager):
        manager.select_server("a")
        with manager._start_lock:
            assert manager.is_busy()
            assert manager.select_server("b") is False
        assert manager.current_server == "a"

    def test_refused_while_watchdog_restart_pending(self, manager):
        manager.select_server("a")
        manager.server_runner = MagicMock(running=False, server_name="a")
        manager._watchdog = MagicMock(restart_pending=True)
        assert manager.is_busy()
        assert manager.select_server("b") is False
        assert manager.is_server_active("a")

    def test_refused_during_restart_cycle(self, manager):
        manager.select_server("a")
        with manager._restart_lock:
            assert manager.select_server("b") is False
        assert manager.select_server("b") is True

    def test_reselecting_current_always_allowed(self, manager):
        manager.select_server("a")
        manager.server_runner = MagicMock(running=True, server_name="a")
        assert manager.select_server("a") is True


class TestServerPort:
    @pytest.mark.parametrize("raw", ["", "abc", "0", "70000", "-5"])
    def test_invalid_port_falls_back_to_default(self, manager, raw):
        with patch("app.services.server_properties.load_server_properties", return_value={"server-port": raw}):
            assert manager.get_server_port("srv") == 25565

    def test_valid_port(self, manager):
        with patch("app.services.server_properties.load_server_properties", return_value={"server-port": "25570"}):
            assert manager.get_server_port("srv") == 25570


def _mock_java(major, is_jdk=True, path=None):
    """Create a mock JavaInstallation."""
    j = MagicMock()
    j.major = major
    j.is_jdk = is_jdk
    j.path = path or f"/fake/java{major}"
    j.source = "PATH"
    return j


# --- Smart Java Flexibility Tests ---

@patch("app.core.core.load_config", return_value={})
@patch("app.core.core.ServerRunner")
@patch("app.core.core.ZBBManager._setup_monitors")
def test_start_exact_java_match(mock_monitors, mock_runner_class, mock_config, manager):
    """CASE 1 (ideal): Exact Java version match — should start normally."""
    manager.select_server("test_server")
    mock_runner = MagicMock(running=False)
    mock_runner_class.return_value = mock_runner

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = [_mock_java(17)]
        assert manager.start_server() is True
        mock_runner.start.assert_called_once()


@patch("app.core.core.load_config", return_value={})
@patch("app.core.core.ServerRunner")
@patch("app.core.core.ZBBManager._setup_monitors")
def test_start_flexible_java_21_for_17(mock_monitors, mock_runner_class, mock_config, manager):
    """CASE 2: Java 21 available for MC requiring 17 — should ALLOW with warning."""
    manager.select_server("test_server")
    mock_runner = MagicMock(running=False)
    mock_runner_class.return_value = mock_runner

    notifications = []
    manager.events.subscribe(ServerEvent.NOTIFICATION, lambda d: notifications.append(d))

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = [_mock_java(21)]
        assert manager.start_server() is True
        mock_runner.start.assert_called_once()
        # Should emit a warning notification
        assert any(n.get("type") == "warning" for n in notifications)


@patch("app.core.core.load_config", return_value={})
def test_start_blocks_experimental_java(mock_config, manager):
    """CASE 3: Java 26 detected — should BLOCK as experimental."""
    manager.select_server("test_server")

    notifications = []
    manager.events.subscribe(ServerEvent.NOTIFICATION, lambda d: notifications.append(d))

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("app.services.java_installer.JdkManager.ensure_java",
               side_effect=Exception("DL failed")), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = [_mock_java(26)]
        assert manager.start_server() is False
        assert any(n.get("type") == "error" for n in notifications)


@patch("app.core.core.load_config", return_value={})
def test_start_blocks_java_too_low(mock_config, manager):
    """CASE 1 (block): Java 8 for MC 1.20 needing 17 — should BLOCK."""
    manager.select_server("test_server")

    notifications = []
    manager.events.subscribe(ServerEvent.NOTIFICATION, lambda d: notifications.append(d))

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("app.services.java_installer.JdkManager.ensure_java",
               side_effect=Exception("DL failed")), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = [_mock_java(8)]
        assert manager.start_server() is False
        assert any(n.get("type") == "error" for n in notifications)


@patch("app.core.core.load_config", return_value={})
def test_start_no_java_found_auto_install_succeeds(mock_config, manager):
    """No Java installations — auto-install should succeed."""
    manager.select_server("test_server")

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("app.core.core.ServerRunner") as mock_runner_class, \
         patch("app.core.core.ZBBManager._setup_monitors"), \
         patch("app.core.core.JdkManagerInstance.ensure_java",
               return_value="/fake/auto-jdk17/bin/java"), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = []
        mock_runner = MagicMock(running=False)
        mock_runner_class.return_value = mock_runner
        assert manager.start_server() is True
        mock_runner.start.assert_called_once()


@patch("app.core.core.load_config", return_value={})
def test_start_no_java_found_auto_install_fails(mock_config, manager):
    """No Java installations — auto-install fails, should BLOCK."""
    manager.select_server("test_server")

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("app.services.java_installer.JdkManager.ensure_java",
               side_effect=Exception("Download failed")), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = []
        assert manager.start_server() is False


# --- Basic lifecycle tests ---

@patch("app.core.core.load_config", return_value={})
def test_start_no_server_selected(mock_config, manager):
    assert manager.start_server() is False


@patch("app.core.core.load_config", return_value={})
@patch("app.core.core.ServerRunner")
@patch("app.core.core.ZBBManager._setup_monitors")
def test_start_resets_state_when_runner_raises(mock_monitors, mock_runner_class, mock_config, manager):
    """ServerRunner.start() failing (missing jar / port busy) must not leave
    ZBBManager stuck in STARTING forever — it used to, since start() only
    logged+returned on these paths and _launch_server always returned True."""
    manager.select_server("test_server")
    mock_runner = MagicMock(running=False)
    mock_runner.start.side_effect = ServerStartError("Server jar not found: server.jar")
    mock_runner_class.return_value = mock_runner

    with patch("app.services.scaffolder.pre_boot_scaffold"), \
         patch("app.core.core.analyze_jar_bytecode", return_value=17), \
         patch("app.core.core.JavaDetector") as mock_det_cls, \
         patch("app.core.core.get_required_java", return_value=17), \
         patch("app.core.core.ZBBManager.get_server_port", return_value=25565), \
         patch("os.path.exists", return_value=False):

        mock_det_cls.return_value.detect_all.return_value = [_mock_java(17)]
        assert manager.start_server() is False

    assert manager.state == ServerState.OFFLINE

def test_stop_server(manager):
    manager.server_runner = MagicMock()
    manager.stop_server()
    manager.server_runner.stop.assert_called_once()

def test_tunnel_status_event(manager, event_bus):
    received = []
    event_bus.subscribe(ServerEvent.TUNNEL_STATUS, lambda data: received.append(data))

    with patch("app.core.core.load_config", return_value={"playit_dns": "custom.dns.com"}):
        manager._on_playit_status("Online", "127.0.0.1")

    assert len(received) == 1
    assert received[0]["status"] == "Online"
    assert received[0]["ip"] == "custom.dns.com"


# --- Maintenance API (F14 Settings dialog) ---

class TestMaintenanceApi:
    def test_purge_jdk_refused_while_running(self, manager):
        with patch.object(manager, "is_running", return_value=True), \
             patch("app.core.core.JdkManagerInstance") as jdk:
            assert manager.purge_jdk(17) is False
            jdk.purge_cache.assert_not_called()

    def test_purge_jdk_delegates_when_stopped(self, manager):
        with patch.object(manager, "is_running", return_value=False), \
             patch("app.core.core.JdkManagerInstance") as jdk:
            assert manager.purge_jdk(17) is True
            jdk.purge_cache.assert_called_once_with(17)

    def test_purge_unused_refused_while_running(self, manager):
        with patch.object(manager, "is_running", return_value=True), \
             patch("app.core.core.JdkManagerInstance") as jdk:
            assert manager.purge_unused_jdks() is False
            jdk.purge_unused_jdks.assert_not_called()

    def test_purge_unused_delegates_when_stopped(self, manager):
        with patch.object(manager, "is_running", return_value=False), \
             patch("app.core.core.JdkManagerInstance") as jdk:
            assert manager.purge_unused_jdks() is True
            jdk.purge_unused_jdks.assert_called_once_with()

    def test_list_managed_jdks_delegates(self, manager):
        with patch("app.core.core.JdkManagerInstance") as jdk:
            jdk.list_installed.return_value = [{"version": 21}]
            assert manager.list_managed_jdks() == [{"version": 21}]

    def test_purge_crash_reports_removes_dirs(self, manager, tmp_path):
        srv_a = tmp_path / "alpha" / "crash_reports"
        srv_a.mkdir(parents=True)
        (srv_a / "report.json").write_text("{}", encoding="utf-8")
        (tmp_path / "beta").mkdir()  # server without reports
        with patch("app.core.constants.SERVERS_DIR", tmp_path):
            removed = manager.purge_crash_reports()
        assert removed == 1
        assert not srv_a.exists()
        assert (tmp_path / "beta").exists()

    def test_purge_crash_reports_missing_servers_dir(self, manager, tmp_path):
        with patch("app.core.constants.SERVERS_DIR", tmp_path / "nope"):
            assert manager.purge_crash_reports() == 0


def test_provision_server_routes_log_to_console_events(manager):
    """provision_server wires the provisioner's log to CONSOLE_LINE so the
    UI console shows progress without the UI owning the pipeline."""
    from app.core.provisioning import ProvisionResult

    lines = []
    manager.events.subscribe(ServerEvent.CONSOLE_LINE, lines.append)

    def fake_provision(self, config, progress=None, should_cancel=None):
        self._log("[System] hello from provisioner")
        return ProvisionResult(True, config["name"])

    with patch("app.core.provisioning.ServerProvisioner.provision", fake_provision):
        result = manager.provision_server({"name": "new_srv"})

    assert result.ok and result.name == "new_srv"
    assert "[System] hello from provisioner" in lines


def test_bytecode_java_requirement_is_cached(manager):
    """A bytecode result newer than the version map must be written to
    metadata too, not only the version-map fallback (it was skipped, so the
    jar was re-scanned on every launch)."""
    manager.current_server = "test_server"
    with patch("os.path.exists", return_value=True),          patch("os.path.getsize", return_value=1024),          patch("app.core.core.analyze_jar_bytecode", return_value=21),          patch("app.core.core.get_required_java", return_value=17),          patch("app.core.core.update_server_meta") as mock_meta,          patch("app.core.core.JavaDetector") as mock_det_cls:
        mock_det_cls.return_value.detect_all.return_value = [_mock_java(21)]
        result = manager._resolve_java_bin("servers/test_server", "1.20.4", None, True)

    assert result is not None and result[1] == 21
    mock_meta.assert_any_call("test_server", {"required_java": 21})

