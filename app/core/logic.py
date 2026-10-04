import copy
import json
import logging
import os
import platform
import shlex
import subprocess
import shutil
import requests
import threading

import sys
import datetime
import time
from collections import deque

from typing import Optional, Callable, Any

from app.core.app_config import AppConfig
from app.core.constants import APP_CONFIG_PATH, SERVERS_DIR, VANILLA_MANIFEST_URL, subprocess_flags, ANSI_ESCAPE_RE, atomic_write_json
from app.core.server_events import ServerEvent
from app.core.version_manager import VersionManager
from app.services.java_detector import probe_java
from app.services.http_download import stream_to_file
import re

def create_junction(source: str, dest: str) -> None:
    """Link an external server folder into SERVERS_DIR.

    On Windows use a real junction (mklink /J): unlike symlinks it requires
    no admin rights or Developer Mode, so imports work on stock machines.
    Elsewhere a plain directory symlink works.
    """
    if sys.platform == "win32":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", dest, source],
            capture_output=True, text=True, **subprocess_flags()
        )
        if result.returncode != 0:
            raise OSError(f"mklink /J failed: {(result.stderr or result.stdout).strip()}")
    else:
        os.symlink(source, dest, target_is_directory=True)

logger = logging.getLogger(__name__)

# The server's console pipes are read and written as UTF-8. Without these a
# piped JVM on Windows encodes with the ANSI code page: non-ASCII chat and
# MOTDs came out mangled, and commands with accents went in mangled.
# file.encoding covers Java <= 17, stdout/stderr.encoding Java 19+.
_UTF8_IO_FLAGS = ("-Dfile.encoding=UTF-8", "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8")


class ServerStartError(Exception):
    """Raised by ServerRunner.start() when the process never spawns
    (missing jar, port already in use). Callers must catch this and reset
    any STARTING state — start() used to just log+return on these paths,
    leaving ZBBManager stuck in STARTING forever."""

def _quarantine_corrupt(path: str) -> None:
    """Move an unparseable JSON file aside so the next write starts clean
    instead of failing forever, and the bad copy stays available."""
    try:
        os.replace(path, f"{path}.corrupt")
        logger.warning("Moved corrupt file aside: %s.corrupt", path)
    except OSError as e:
        logger.warning("Could not move corrupt file %s aside: %s", path, e)


def load_config() -> dict:
    """Loads the configuration from config.json."""
    default_config = {
        "java_path": "auto",
        "ram_allocation": "2G",
        "accepted_eula": False,
        "last_server": None,
        "playit_dns": None
    }

    if not os.path.exists(APP_CONFIG_PATH):
        save_config(default_config)
        return default_config

    try:
        with open(APP_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        # A transient lock (antivirus, OneDrive sync) is not corruption: use
        # defaults for this call and leave the file alone.
        logger.warning("Config file unreadable (%s). Using defaults for now.", e)
        return default_config
    except json.JSONDecodeError:
        logger.warning("Config file corrupted. Resetting to defaults.")
        _quarantine_corrupt(str(APP_CONFIG_PATH))
        save_config(default_config)
        return default_config
    if not isinstance(data, dict):
        logger.warning("Config file has an unexpected shape. Using defaults.")
        return default_config
    return data


def save_config(config: dict) -> None:
    """Saves the configuration to config.json."""
    atomic_write_json(APP_CONFIG_PATH, config)


_meta_lock = threading.Lock()
_meta_cache: dict[str, dict] = {}


def invalidate_meta_cache(server_name: str) -> None:
    with _meta_lock:
        _meta_cache.pop(server_name, None)


def _read_meta_file(meta_path: str) -> dict:
    """metadata.json as a dict; {} when missing. Raises OSError when the file
    cannot be read right now. A corrupt file is moved aside and reads as {}."""
    if not os.path.exists(meta_path):
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        logger.error("Corrupt metadata %s: %s", meta_path, e)
        _quarantine_corrupt(meta_path)
        return {}
    if not isinstance(data, dict):
        logger.error("Unexpected metadata shape in %s", meta_path)
        _quarantine_corrupt(meta_path)
        return {}
    return data


def get_server_meta(server_name: str) -> dict:
    """Centralized reader for server metadata.json with write-through cache.

    Returns a deep copy: several callers fetch a nested value (e.g.
    "scheduler", "crash_history"), mutate it in place, then pass it to
    update_server_meta(). A shallow copy would leave that nested object
    aliased to the live cache entry, so the mutation would race with
    update_server_meta()'s own lock-protected read/write of the same cache.
    """
    meta_path = os.path.join(SERVERS_DIR, server_name, "metadata.json")
    with _meta_lock:
        if server_name in _meta_cache:
            return copy.deepcopy(_meta_cache[server_name])
        try:
            data = _read_meta_file(meta_path)
        except OSError as e:
            logger.error("Failed to load metadata for %s: %s", server_name, e)
            return {}
        if data:
            _meta_cache[server_name] = data
        return copy.deepcopy(data)


def set_server_meta(server_name: str, key: str, value: Any) -> bool:
    """Centralized writer for server metadata.json."""
    return update_server_meta(server_name, {key: value})


def update_server_meta(server_name: str, updates: dict) -> bool:
    """Atomic multi-key update for server metadata.json with write-through cache."""
    meta_path = os.path.join(SERVERS_DIR, server_name, "metadata.json")
    with _meta_lock:
        if not os.path.isdir(os.path.dirname(meta_path)):
            # A late write for a server deleted meanwhile must not bring its
            # folder back.
            logger.error("Failed to update metadata for %s: server folder is gone", server_name)
            _meta_cache.pop(server_name, None)
            return False
        try:
            if server_name in _meta_cache:
                meta = _meta_cache[server_name].copy()
            else:
                meta = _read_meta_file(meta_path)
            # Deep copy: the cache must not alias objects the caller keeps.
            meta.update(copy.deepcopy(updates))
            # Temp file + rename: a kill or power loss mid-write used to
            # truncate the file, losing RAM, schedule and backup settings.
            atomic_write_json(meta_path, meta)
            _meta_cache[server_name] = meta
            return True
        except OSError as e:
            logger.error("Failed to update metadata for %s: %s", server_name, e)
            return False


def _infer_server_type(server_dir: str) -> str:
    """Infer server type from files present in the server directory."""
    try:
        files = [f.lower() for f in os.listdir(server_dir)]
    except OSError:
        return "Vanilla"
    for f in files:
        if "fabric" in f and f.endswith(".jar"):
            return "Fabric"
        if "forge" in f and f.endswith(".jar"):
            return "Forge"
        if "purpur" in f and f.endswith(".jar"):
            return "Purpur"
        if "paper" in f and f.endswith(".jar"):
            return "Paper"
        if "spigot" in f and f.endswith(".jar"):
            return "Paper"
    return "Vanilla"


def migrate_legacy_metadata() -> None:
    """One-shot migration: add 'type' field to metadata.json for servers that lack it."""
    if not os.path.isdir(SERVERS_DIR):
        return
    try:
        server_names = [d for d in os.listdir(SERVERS_DIR)
                        if os.path.isdir(os.path.join(SERVERS_DIR, d))]
    except OSError as e:
        logger.warning("migrate_legacy_metadata: failed to list servers: %s", e)
        return
    for server_name in server_names:
        meta = get_server_meta(server_name)
        if meta and "type" not in meta:
            server_dir = os.path.join(SERVERS_DIR, server_name)
            inferred = _infer_server_type(server_dir)
            update_server_meta(server_name, {"type": inferred})
            logger.info("migrate_legacy_metadata: %s -> type=%s", server_name, inferred)


def create_server_directory(server_name: str, server_type: str = "Vanilla", version: str = "1.20.1") -> str:
    """Creates the server directory if it doesn't exist."""
    path = os.path.join(SERVERS_DIR, server_name)
    if not os.path.exists(path):
        try:
            os.makedirs(path)
        except PermissionError as e:
            raise PermissionError(
                f"Cannot create server directory {path}: permission denied. "
                f"Check that ZeroBlockBridge has write access to this location."
            ) from e
    if not os.path.exists(os.path.join(path, "metadata.json")):
        update_server_meta(server_name, {"name": server_name, "ram": 2048, "type": server_type, "version": version})
    return path

def download_server(server_name: str, server_type: str, version: str, progress_callback: Optional[Callable] = None) -> Optional[str]:
    """Downloads the server jar with SHA1 verification (PROV-04)."""
    vm = VersionManager()
    url = vm.get_download_url(server_type, version)

    if not url:
        raise ValueError(f"URL not found for {server_type} {version}")

    server_path = create_server_directory(server_name, server_type, version)
    jar_path = os.path.join(server_path, "server.jar")

    # Try to get expected SHA1 from Vanilla manifest
    expected_sha1 = None
    if server_type == "Vanilla":
        try:
            resp = requests.get(VANILLA_MANIFEST_URL, timeout=10)
            if resp.status_code == 200:
                manifest = resp.json()
                for v in manifest.get("versions", []):
                    if v["id"] == version:
                        v_resp = requests.get(v["url"], timeout=10)
                        if v_resp.status_code == 200:
                            v_data = v_resp.json()
                            expected_sha1 = v_data.get("downloads", {}).get("server", {}).get("sha1")
                        break
        except Exception as e:
            logger.warning("Failed to fetch SHA1 for validation: %s", e)

    from app.services.sha1_validator import download_with_verification
    success, path, error = download_with_verification(
        url, jar_path,
        expected_sha1=expected_sha1,
        progress_callback=progress_callback,
        max_retries=3,
    )
    if not success:
        logger.error("Download failed: %s", error)
        return None

    normalize_server_jar(server_path)
    return jar_path

def parse_ram_mb(ram_allocation: str, default: int = 2048) -> int:
    """'2048M' / '2048' -> 2048, '4G' -> 4096; unparseable -> default."""
    text = (ram_allocation or "").strip()
    try:
        value = int(text.rstrip("MmGg"))
    except ValueError:
        return default
    return value * 1024 if text.upper().endswith("G") else value


def _port_in_use(port: int) -> bool:
    """True if a TCP listener already holds the port (any interface)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("0.0.0.0", port))
        return False
    except OSError:
        return True


def delete_server(server_name: str) -> None:
    """Deletes a server permanently.

    Imported servers are junctions (Windows) or symlinks (POSIX) into the
    servers directory — for those only the link is removed, never the
    original folder. os.rmdir on a Windows junction removes the reparse
    point without touching its target; a real non-empty directory raises
    OSError and falls through to rmtree.
    """
    path = os.path.join(SERVERS_DIR, server_name)
    if not os.path.exists(path):
        return
    if os.path.islink(path):
        os.unlink(path)
    else:
        try:
            os.rmdir(path)
        except OSError:
            shutil.rmtree(path)
    invalidate_meta_cache(server_name)
    logger.info("Deleted server '%s'", server_name)


def accept_eula(server_name: str) -> None:
    """Writes eula.txt=true by delegating to scaffolder."""
    from app.services.scaffolder import _generate_eula
    server_path = os.path.join(SERVERS_DIR, server_name)
    _generate_eula(server_path, accepted=True)

def _run_installer(server_name: str, server_type: str, mc_version: str, installer_name: str, installer_args: list[str], progress_callback: Optional[Callable] = None, java_bin: str = "java") -> Optional[str]:
    server_path = create_server_directory(server_name, server_type, mc_version)
    vm = VersionManager()
    installer_url = vm.get_download_url(server_type, mc_version)

    if not installer_url:
        return None

    installer_path = os.path.join(server_path, installer_name)

    try:
        if progress_callback: progress_callback(0.1)
        stream_to_file(installer_url, installer_path, timeout=30)
        if progress_callback: progress_callback(0.3)
    except PermissionError as e:
        logger.error("Installer download permission denied at %s: %s", installer_path, e)
        return None
    except Exception as e:
        logger.error("Installer failed: %s", e)
        return None

    cmd = [java_bin, "-jar", installer_name] + installer_args
    try:
        if progress_callback: progress_callback(0.5)
        # Retry on transient WinError 5/32: OneDrive/AV can briefly lock a
        # jar right after it's written to a synced folder before it's
        # executable.
        last_error = None
        for attempt in range(3):
            try:
                subprocess.run(cmd, cwd=server_path, check=True, capture_output=True, text=True, **subprocess_flags())
                last_error = None
                break
            except OSError as e:
                last_error = e
                if getattr(e, "winerror", None) not in (5, 32):
                    raise
                logger.warning("Installer spawn blocked (attempt %d/3): %s", attempt + 1, e)
                time.sleep(1.5)
        if last_error:
            raise last_error
        if progress_callback: progress_callback(0.9)
        normalize_server_jar(server_path)
        return server_path
    except subprocess.CalledProcessError:
        return None
    except OSError as e:
        logger.error("Installer failed to spawn after retries: %s", e)
        return None


def install_fabric(server_name: str, mc_version: str, progress_callback: Optional[Callable] = None, java_bin: str = "java") -> Optional[str]:
    server_path = _run_installer(server_name, "Fabric", mc_version, "fabric-installer.jar",
                                  ["server", "-mcversion", mc_version, "-downloadMinecraft"], progress_callback, java_bin=java_bin)
    if server_path and os.path.exists(os.path.join(server_path, "fabric-server-launch.jar")):
        return os.path.join(server_path, "fabric-server-launch.jar")
    return None


def _try_link_or_copy(src: str, dest: str, debug_name: str) -> bool:
    try:
        src_rel = os.path.relpath(src, os.path.dirname(dest)) if os.path.isabs(src) else src
        os.symlink(src_rel, dest)
        return True
    except (OSError, NotImplementedError):
        try:
            shutil.copy2(src, dest)
            return True
        except Exception as e:
            logger.debug("Normalize: %s copy failed: %s", debug_name, e)
            return False


_MIN_JAR_BYTES = 100
_INSTALLER_JARS = ("forge-installer.jar", "fabric-installer.jar")


def _is_valid_jar(path: str) -> bool:
    """Exists, larger than a stub, and readable."""
    try:
        if os.path.getsize(path) <= _MIN_JAR_BYTES:
            return False
        with open(path, "rb") as f:
            f.read(4)
        return True
    except OSError:
        return False


def _fabric_candidates(server_dir: str):
    path = os.path.join(server_dir, "fabric-server-launch.jar")
    if os.path.exists(path):
        yield path, "fabric"


def _forge_legacy_candidates(server_dir: str):
    for fname in os.listdir(server_dir):
        if fname.startswith("forge-") and fname.endswith(".jar") and "installer" not in fname:
            yield os.path.join(server_dir, fname), "forge legacy"


def _forge_modern_candidates(server_dir: str):
    """Forge 1.17+ launches from libraries/; the first jar referenced by
    win_args.txt / unix_args.txt is the server entry point."""
    args_name = "win_args.txt" if sys.platform == "win32" else "unix_args.txt"
    for root, _dirs, files in os.walk(os.path.join(server_dir, "libraries")):
        if args_name not in files:
            continue
        try:
            with open(os.path.join(root, args_name), "r", encoding="utf-8") as f:
                match = re.search(r"([^\s]+\.jar)", f.read())
        except OSError as e:
            logger.debug("Normalize: forge modern detection failed: %s", e)
            return
        if match:
            lib_abs = os.path.join(server_dir, match.group(1))
            if os.path.exists(lib_abs):
                yield lib_abs, "forge modern"
        return


def _generic_candidates(server_dir: str):
    """Paper / Purpur / anything else: the first non-installer jar."""
    for fname in os.listdir(server_dir):
        if fname.endswith(".jar") and fname not in _INSTALLER_JARS and fname != "server.jar":
            yield os.path.join(server_dir, fname), "paper/purpur"


_JAR_STRATEGIES = (_fabric_candidates, _forge_legacy_candidates, _forge_modern_candidates, _generic_candidates)


def normalize_server_jar(server_dir: str) -> bool:
    """Make the server entry jar available as 'server.jar'.

    Forge and Fabric use dynamic names ('forge-1.20.1-44.1.23.jar',
    'fabric-server-launch.jar'); a symlink (or copy when symlinks are not
    permitted) named server.jar lets the bytecode analyzer and ServerRunner
    always find it. Strategies are tried in order: Fabric, legacy Forge,
    modern Forge (libraries/ args file), then any other jar. Returns True
    only when the resulting server.jar is readable and not a stub.
    """
    server_jar_path = os.path.join(server_dir, "server.jar")
    if os.path.exists(server_jar_path) and _is_valid_jar(server_jar_path):
        return True

    linked = any(
        _try_link_or_copy(src, server_jar_path, label)
        for strategy in _JAR_STRATEGIES
        for src, label in strategy(server_dir)
    )
    if not linked:
        return False

    # A copy onto a slow or AV-scanned volume can lag behind the call.
    for _ in range(10):
        if _is_valid_jar(server_jar_path):
            return True
        time.sleep(0.5)
    size = os.path.getsize(server_jar_path) if os.path.exists(server_jar_path) else 0
    logger.warning("normalize_server_jar: %s is missing or too small (%d bytes)", server_jar_path, size)
    return False


def install_forge(server_name: str, mc_version: str, progress_callback: Optional[Callable] = None, java_bin: str = "java") -> Optional[str]:
    """Installs Forge by delegating to the unified installer runner."""
    server_path = _run_installer(
        server_name, "Forge", mc_version, "forge-installer.jar",
        ["--installServer"], progress_callback, java_bin=java_bin
    )
    if not server_path:
        return None

    for file in os.listdir(server_path):
        if file.startswith("forge-") and file.endswith(".jar") and "installer" not in file:
            return os.path.join(server_path, file)

    if os.path.exists(os.path.join(server_path, "run.bat")):
        return "FORGE_MODERN"
    if os.path.exists(os.path.join(server_path, "run.sh")):
        return "FORGE_MODERN"

    return None

class ServerRunner:
    _CONSOLE_BUFFER_MAX = 200
    _STDERR_BUFFER_MAX = 100
    _CONSOLE_SNAPSHOT_TAIL = 100
    _STDERR_SNAPSHOT_TAIL = 50

    def __init__(self, server_name, ram_allocation, event_bus, java_bin="java", use_aikars=True):
        self.server_name = server_name
        self.events = event_bus
        self.process = None
        self._running = False
        self._state_lock = threading.Lock()
        self.exit_code = None
        self._stderr_buffer = deque(maxlen=self._STDERR_BUFFER_MAX)
        self._console_buffer = deque(maxlen=self._CONSOLE_BUFFER_MAX)
        # Reader threads append while snapshots iterate (crash reports fire
        # exactly during output bursts) — iterating a mutating deque raises
        # RuntimeError, so guard both sides.
        self._buffers_lock = threading.Lock()
        self._stderr_thread = None
        self.java_bin = java_bin
        self.use_aikars = use_aikars

        try:
            with open(os.path.join(SERVERS_DIR, server_name, "metadata.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
                if "ram" in meta:
                    self.ram_allocation = f"{meta['ram']}M"
                else:
                    self.ram_allocation = ram_allocation
        except (FileNotFoundError, json.JSONDecodeError, OSError) as e:
            logger.warning("Could not load metadata for %s: %s", server_name, e)
            self.ram_allocation = ram_allocation

        self.player_count = 0
        self.connected_players = set()
        self._players_lock = threading.Lock()
        self._stderr_done = threading.Event()

    @staticmethod
    def _popen_kwargs() -> dict:
        """Return platform-specific Popen kwargs.

        On Linux, ``preexec_fn`` sets ``PR_SET_PDEATHSIG`` (kill child when
        parent dies) and ``os.setsid()`` (new session for clean termination).
        On Windows this is a no-op — Job Objects handle reaping.
        """
        kw = subprocess_flags()
        if platform.system() != "Windows":
            def _linux_preexec():
                from app.core.process_job import linux_preexec
                linux_preexec()
                os.setsid()
            kw["preexec_fn"] = _linux_preexec
        return kw

    @property
    def running(self) -> bool:
        with self._state_lock:
            return self._running

    @running.setter
    def running(self, value: bool) -> None:
        with self._state_lock:
            self._running = value

    def start(self):
        """Spawn the server process. Raises ServerStartError (after emitting a
        console line and an error notification) when it cannot be launched."""
        if self.running:
            return

        if not check_eula(self.server_name):
            accept_eula(self.server_name)
            self.events.emit(ServerEvent.CONSOLE_LINE, "[System] EULA auto-accepted.")

        server_path = os.path.join(SERVERS_DIR, self.server_name)
        jar_file, forge_args_file = self._resolve_launch_target(server_path)
        cmd = self._build_command(jar_file, forge_args_file)
        self._preflight_port()

        self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Starting server with: {' '.join(cmd)}")
        self._spawn(cmd, server_path)
        # After the spawn: subscribers (the header's Start/Stop swap) read
        # `running`, and a failed spawn must not announce a start at all.
        self.events.emit(ServerEvent.STARTING)

    def _fail_start(self, msg: str):
        self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] {msg}")
        self.events.emit(ServerEvent.NOTIFICATION, {"msg": msg, "type": "error"})
        raise ServerStartError(msg)

    def _resolve_launch_target(self, server_path: str) -> tuple[str, Optional[str]]:
        """(jar_file, forge_args_file). Modern Forge (1.17+, run.bat/run.sh)
        launches from an @args file under libraries/ instead of a jar."""
        if os.path.exists(os.path.join(server_path, "fabric-server-launch.jar")):
            return "fabric-server-launch.jar", None

        if os.path.exists(os.path.join(server_path, "run.bat")) or os.path.exists(os.path.join(server_path, "run.sh")):
            args_name = "win_args.txt" if sys.platform == "win32" else "unix_args.txt"
            for root, _dirs, files in os.walk(os.path.join(server_path, "libraries")):
                if args_name in files:
                    return "server.jar", os.path.relpath(os.path.join(root, args_name), server_path)
            # No args file found: fall back to server.jar without the
            # existence check, matching how the Forge run scripts behave.
            return "server.jar", None

        jar_file = next(
            (f for f in os.listdir(server_path)
             if f.startswith("forge-") and f.endswith(".jar") and "installer" not in f),
            "server.jar",
        )
        if not os.path.exists(os.path.join(server_path, jar_file)):
            self._fail_start(f"Server jar not found: {jar_file}")
        return jar_file, None

    def _build_command(self, jar_file: str, forge_args_file: Optional[str]) -> list[str]:
        ram_mb = parse_ram_mb(self.ram_allocation)
        java_major = 17
        try:
            inst = probe_java(self.java_bin, "PROBE")
            if inst:
                java_major = inst.major
        except Exception as e:
            logger.debug("Failed to probe java version: %s", e)

        from app.services.aikars_flags import calculate_flags
        memory_flags = (calculate_flags(ram_mb, java_major=java_major) if self.use_aikars
                        else [f"-Xms{ram_mb}M", f"-Xmx{ram_mb}M"])

        custom_flags = []
        raw_flags = get_server_meta(self.server_name).get("jvm_custom_flags", "")
        if raw_flags:
            try:
                custom_flags = shlex.split(raw_flags)
            except ValueError as e:
                logger.warning("Invalid jvm_custom_flags for %s: %s", self.server_name, e)

        base = [self.java_bin] + memory_flags + list(_UTF8_IO_FLAGS) + custom_flags
        if forge_args_file:
            return base + [
                "--enable-native-access=ALL-UNNAMED",
                "-Dorg.lwjgl.util.NoChecks=true",
                f"@{forge_args_file}",
                "nogui",
            ]
        return base + ["-jar", jar_file, "nogui"]

    def _preflight_port(self) -> None:
        """A leftover process (e.g. an orphaned java from a previous session)
        holding the port produces a cryptic "FAILED TO BIND TO PORT" crash 30s
        into startup; fail fast with a clear message instead."""
        try:
            from app.services.server_properties import load_server_properties
            port = int(load_server_properties(self.server_name).get("server-port", 25565))
        except Exception:
            port = 25565
        if _port_in_use(port):
            self._fail_start(f"Port {port} is already in use by another process. Close it and try again.")

    def _spawn(self, cmd: list[str], server_path: str) -> None:
        with self._buffers_lock:
            self._stderr_buffer.clear()
            self._console_buffer.clear()
        with self._players_lock:
            self.connected_players.clear()
            self.player_count = 0
        try:
            self.process = subprocess.Popen(
                cmd,
                cwd=server_path,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                # Matches _UTF8_IO_FLAGS. "replace": a stray byte (a user JVM
                # flag overriding the encoding) must never kill a reader thread.
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **self._popen_kwargs(),
            )
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            # Used to log and return, leaving ZBBManager in STARTING forever.
            self.running = False
            self._fail_start(f"Failed to start server: {e}")
        from app.core.process_job import assign_to_job
        assign_to_job(self.process.pid)
        self.running = True
        threading.Thread(target=self._read_output, daemon=True).start()
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()

    def stop(self):
        if not self.running or not self.process:
            return

        self.events.emit(ServerEvent.CONSOLE_LINE, "[System] Stopping server...")
        try:
            if self.process.stdin and self.process.poll() is None:
                try:
                    self.process.stdin.write("stop\n")
                    self.process.stdin.flush()
                except (IOError, BrokenPipeError):
                    pass
            
            try:
                # Saving a large or modded world takes well over 10s; killing
                # the JVM mid-save corrupts region files.
                self.process.wait(timeout=AppConfig.SERVER_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.events.emit(ServerEvent.CONSOLE_LINE, "[System] Server unresponsive, force killing...")
                self.process.kill()
                self.process.wait()
        except Exception as e:
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Failed to stop server: {e}")
            if self.process:
                try:
                    self.process.kill()
                except OSError as kill_err:
                    logger.warning("Force kill failed: %s", kill_err)

    def send_command(self, command):
        if not self.running or not self.process or not self.process.stdin:
            return
        try:
            self.events.emit(ServerEvent.CONSOLE_LINE, f"> {command}")
            self.process.stdin.write(command + "\n")
            self.process.stdin.flush()
        except Exception as e:
            self.events.emit(ServerEvent.CONSOLE_LINE, f"[Error] Failed to send command: {e}")

    def _read_output(self):
        proc = self.process
        if not proc:
            return
        start_time = time.time()
        try:
            for line in proc.stdout:
                clean_line = ANSI_ESCAPE_RE.sub('', line).strip()
                if clean_line:
                    with self._buffers_lock:
                        self._console_buffer.append(clean_line)
                self.events.emit(ServerEvent.CONSOLE_LINE, clean_line)
                self._parse_player_count(clean_line)
                if "Done (" in clean_line and "For help, type" in clean_line:
                    self.events.emit(ServerEvent.READY)
        except (OSError, ValueError) as e:
            # Whatever broke the pipe, the exit handling below must still run
            # or `running` stays True forever.
            logger.warning("Server output reader stopped: %s", e)
        proc.wait()
        self._stderr_done.wait(timeout=2)
        self.exit_code = proc.returncode
        stderr_snapshot = self.get_stderr_snapshot()
        console_snapshot = self.get_console_snapshot()
        uptime = time.time() - start_time
        self.events.emit(ServerEvent.CONSOLE_LINE, f"[System] Server process exited (code {self.exit_code}, uptime {uptime:.1f}s).")
        # Flip running BEFORE emitting STOPPED so subscribers (watchdog restart,
        # UI state) never observe a stale running=True during the event.
        self.running = False
        self.events.emit(ServerEvent.STOPPED, {
            "exit_code": self.exit_code,
            "uptime": uptime,
            "stderr": stderr_snapshot,
            "console": console_snapshot,
        })
        # A subscriber may already have relaunched (watchdog): only clear our own.
        if self.process is proc:
            self.process = None

    def memory_usage_bytes(self) -> Optional[int]:
        """Resident memory of the server process plus its children (a Forge
        run script launches java as a child), or None when not running."""
        proc = self.process
        if proc is None or not self.running:
            return None
        import psutil
        try:
            root = psutil.Process(proc.pid)
            total = root.memory_info().rss
            for child in root.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            return total
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            logger.debug("Server memory usage unavailable: %s", e)
            return None

    def _read_stderr(self):
        self._stderr_done.clear()
        if not self.process or not self.process.stderr:
            self._stderr_done.set()
            return
        try:
            for line in self.process.stderr:
                stripped = ANSI_ESCAPE_RE.sub('', line).strip()
                if stripped:
                    with self._buffers_lock:
                        self._stderr_buffer.append(stripped)
                    self.events.emit(ServerEvent.CONSOLE_LINE, f"[JVM] {stripped}")
        except (OSError, ValueError) as e:
            logger.warning("Server stderr reader stopped: %s", e)
        finally:
            self._stderr_done.set()

    def get_stderr_tail(self, n: int) -> list:
        with self._buffers_lock:
            return list(self._stderr_buffer)[-n:] if n > 0 else []

    def get_stderr_snapshot(self):
        with self._buffers_lock:
            return "\n".join(list(self._stderr_buffer)[-self._STDERR_SNAPSHOT_TAIL:])

    def get_console_snapshot(self):
        with self._buffers_lock:
            return "\n".join(list(self._console_buffer)[-self._CONSOLE_SNAPSHOT_TAIL:])

    def _parse_player_count(self, line):
        event = parse_join_leave(line)
        if event is None:
            return
        player, joined = event
        with self._players_lock:
            if joined:
                self.connected_players.add(player)
            else:
                self.connected_players.discard(player)
            new_count = len(self.connected_players)
            snapshot = list(self.connected_players)
            changed = new_count != self.player_count
            if changed:
                self.player_count = new_count
        # Emit outside the lock: EventBus callbacks must never run while
        # holding _players_lock.
        if changed:
            self.events.emit(ServerEvent.PLAYER_COUNT, new_count)
            self.events.emit(ServerEvent.PLAYER_LIST, snapshot)


# "\.?": Bedrock players joining through Geyser/Floodgate get a "." prefix.
_JOIN_LEAVE_RE = re.compile(
    r"(\.?\w+)(?: \(formerly known as \.?\w+\))? (joined|left) the game")


def parse_join_leave(line: str) -> Optional[tuple[str, bool]]:
    """(player, joined) when `line` is the server announcing a join or leave.

    The whole message after the log prefix must be the announcement. A plain
    substring search also matched chat ("<Steve> x: Notch joined the game"),
    letting any player add phantom players to the count and the history.
    """
    message = line.split("]: ", 1)[1] if "]: " in line else line
    match = _JOIN_LEAVE_RE.fullmatch(message.strip())
    if not match:
        return None
    return match.group(1), match.group(2) == "joined"


def save_server_icon(server_name, image_path):
    try:
        from PIL import Image
        img = Image.open(image_path)
        img = img.resize((64, 64), Image.Resampling.LANCZOS)
        server_path = os.path.join(SERVERS_DIR, server_name)
        icon_path = os.path.join(server_path, "server-icon.png")
        img.save(icon_path, "PNG")
        return True
    except (FileNotFoundError, OSError, ValueError) as e:
        logger.error("Failed to save server icon: %s", e)
        return False

def check_eula(server_name):
    server_path = os.path.join(SERVERS_DIR, server_name)
    eula_path = os.path.join(server_path, "eula.txt")
    if not os.path.exists(eula_path): return False
    with open(eula_path, "r", encoding="utf-8") as f:
        return "eula=true" in f.read()

def parse_restart_time(value) -> Optional[tuple[int, int]]:
    """(hour, minute) for an "HH:MM" string, or None when it is not a valid
    time of day. The field is free text in the UI and hand-editable on disk."""
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def _positive_int(value, default: int) -> int:
    """At least 1. Zero would mean "always due": a restart loop, or a full
    backup on every scheduler tick."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else default


class Scheduler:
    # server_name -> date of last "missed window" warning (see check_due).
    _missed_warned: dict = {}
    # server_name -> last invalid schedule already logged (see get_schedule).
    _invalid_warned: dict = {}
    DEFAULT_INTERVAL_HOURS = 6

    def __init__(self, server_name):
        self.server_name = server_name
        self.server_path = os.path.join(SERVERS_DIR, server_name)
        self.metadata_path = os.path.join(self.server_path, "metadata.json")

    def _load_metadata(self):
        return get_server_meta(self.server_name)

    def _make_scheduler_dict(self, enabled, interval_hours=None, restart_time=None, backup_on_restart=False):
        if not enabled:
            return None
        if restart_time:
            parsed = parse_restart_time(restart_time)
            if parsed is None:
                raise ValueError(f"Invalid restart time: {restart_time!r} (expected HH:MM)")
            return {"type": "time", "restart_time": f"{parsed[0]:02d}:{parsed[1]:02d}", "last_run": None,
                    "backup_on_restart": backup_on_restart}
        return {"type": "interval", "interval_hours": _positive_int(interval_hours, self.DEFAULT_INTERVAL_HOURS),
                "last_run": datetime.datetime.now().isoformat(), "backup_on_restart": backup_on_restart}

    def set_restart_schedule(self, enabled, interval_hours=None, restart_time=None, backup_on_restart=False):
        """Raises ValueError for a restart_time that is not HH:MM."""
        scheduler = self._make_scheduler_dict(enabled, interval_hours, restart_time, backup_on_restart)
        updates = {"scheduler": scheduler} if scheduler else {"scheduler": None}
        update_server_meta(self.server_name, updates)

    def get_schedule(self):
        """The stored schedule, normalised; None when disabled or unusable."""
        scheduler = self._load_metadata().get("scheduler", None)
        if not isinstance(scheduler, dict):
            return None
        kind = scheduler.get("type")
        if kind == "interval":
            scheduler["interval_hours"] = _positive_int(scheduler.get("interval_hours"), self.DEFAULT_INTERVAL_HOURS)
            return scheduler
        if kind == "time" and parse_restart_time(scheduler.get("restart_time")):
            return scheduler
        if Scheduler._invalid_warned.get(self.server_name) != repr(scheduler):
            Scheduler._invalid_warned[self.server_name] = repr(scheduler)
            logger.warning("Scheduler [%s]: ignoring invalid restart schedule %r", self.server_name, scheduler)
        return None

    @staticmethod
    def _last_run(scheduler) -> Optional[datetime.datetime]:
        try:
            return datetime.datetime.fromisoformat(scheduler.get("last_run") or "")
        except (TypeError, ValueError):
            return None

    def check_due(self):
        scheduler = self.get_schedule()
        if not scheduler: return False
        last_run = self._last_run(scheduler)
        now = datetime.datetime.now()
        if scheduler["type"] == "interval":
            if last_run is None:
                self.update_last_run()
                return False
            interval = datetime.timedelta(hours=scheduler["interval_hours"])
            if now >= last_run + interval: return True
        elif scheduler["type"] == "time":
            restart_time_str = scheduler["restart_time"]
            hour, minute = parse_restart_time(restart_time_str)
            target_time_today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if last_run and last_run.date() == now.date():
                if (now - last_run).total_seconds() < 300: return False
            time_diff = (now - target_time_today).total_seconds()
            if 0 <= time_diff < 120: return True
            if time_diff >= 120 and (last_run is None or last_run.date() != now.date()):
                # MA-05: tick arrived after the 120s window — restart is skipped
                # for today, leave a trace instead of failing silently (once per day)
                # Class-level marker: Scheduler instances are recreated on every
                # tick, so a per-instance flag would never persist and this
                # would log every 30s instead of once per day.
                if Scheduler._missed_warned.get(self.server_name) != now.date():
                    Scheduler._missed_warned[self.server_name] = now.date()
                    logger.warning(
                        "Scheduler [%s]: restart window %s missed by %.0fs — skipping until tomorrow",
                        self.server_name, restart_time_str, time_diff - 120
                    )
        return False

    def update_last_run(self):
        data = get_server_meta(self.server_name)
        scheduler = data.get("scheduler")
        if scheduler:
            scheduler["last_run"] = datetime.datetime.now().isoformat()
            update_server_meta(self.server_name, {"scheduler": scheduler})

    def get_status(self):
        schedule = self.get_schedule()
        if not schedule:
            return None
        now = datetime.datetime.now()
        remaining = None
        missed = False
        if schedule["type"] == "interval":
            last_run = self._last_run(schedule)
            if last_run:
                remaining = (last_run + datetime.timedelta(hours=schedule["interval_hours"]) - now).total_seconds()
        elif schedule["type"] == "time":
            hour, minute = parse_restart_time(schedule["restart_time"])
            remaining = (now.replace(hour=hour, minute=minute, second=0, microsecond=0) - now).total_seconds()
            # Detect missed window: target time passed but check_due() already returned False
            if remaining <= -120:
                missed = True
        return {"is_due": self.check_due(), "remaining_seconds": remaining, "missed": missed}

    @staticmethod
    def get_warning_message(remaining_seconds, sent_warnings):
        if remaining_seconds is None or remaining_seconds <= 0:
            return None, None
        # Each window is 90 s wide around its mark. The scheduler checks every
        # 30 s plus whatever a tick takes: the old 30 s windows were missed
        # whenever a tick ran a little late.
        for key, mark, message in (
                ('1h', 3600, "Server will restart in 1 hour!"),
                ('30m', 1800, "Server will restart in 30 minutes!"),
                ('15m', 900, "Server will restart in 15 minutes!"),
                ('1m', 60, "Server will restart in 1 minute!")):
            if mark - 60 < remaining_seconds <= mark + 30 and key not in sent_warnings:
                return key, message
        return None, None


class BackupScheduler:
    DEFAULTS = {"enabled": False, "interval_hours": 4, "retention_count": 10, "last_run": None}

    def __init__(self, server_name: str):
        self.server_name = server_name

    def _load(self) -> dict:
        meta = get_server_meta(self.server_name)
        data = meta.get("auto_backup", {})
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> bool:
        return update_server_meta(self.server_name, {"auto_backup": data})

    def get_config(self) -> dict:
        config = self.DEFAULTS.copy()
        config.update(self._load())
        config["interval_hours"] = _positive_int(config.get("interval_hours"), self.DEFAULTS["interval_hours"])
        config["retention_count"] = _positive_int(config.get("retention_count"), self.DEFAULTS["retention_count"])
        return config

    def set_config(self, enabled: bool, interval_hours: int = 4, retention_count: int = 10):
        data = self._load()
        data["enabled"] = enabled
        if enabled:
            data["interval_hours"] = _positive_int(interval_hours, self.DEFAULTS["interval_hours"])
            data["retention_count"] = _positive_int(retention_count, self.DEFAULTS["retention_count"])
        return self._save(data)

    def _elapsed_since_last_run(self, config: dict) -> Optional[float]:
        try:
            last_run = datetime.datetime.fromisoformat(config.get("last_run") or "")
        except (TypeError, ValueError):
            return None
        return (datetime.datetime.now() - last_run).total_seconds()

    def is_due(self) -> bool:
        config = self.get_config()
        if not config["enabled"]:
            return False
        elapsed = self._elapsed_since_last_run(config)
        if elapsed is None:
            return True
        return elapsed >= config["interval_hours"] * 3600

    def mark_run(self):
        data = self._load()
        data["last_run"] = datetime.datetime.now().isoformat()
        return self._save(data)

    def seconds_until_next(self) -> float | None:
        config = self.get_config()
        if not config["enabled"]:
            return None
        elapsed = self._elapsed_since_last_run(config)
        if elapsed is None:
            return 0.0
        return max(0.0, config["interval_hours"] * 3600 - elapsed)

def get_server_ram(server_name):
    return get_server_meta(server_name).get("ram", 2048)

def set_server_ram(server_name, ram_mb):
    return set_server_meta(server_name, "ram", int(ram_mb))


