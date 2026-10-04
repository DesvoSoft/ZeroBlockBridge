import json
import os
import threading
import logging
from typing import Any

from app.core.constants import CONFIG_DIR, atomic_write_json

logger = logging.getLogger(__name__)

class SettingsManager:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(SettingsManager, cls).__new__(cls)
                cls._instance._init()
            return cls._instance

    def _init(self):
        self._settings_file = "zbb_settings.json"
        self._settings_path = str(CONFIG_DIR / self._settings_file)
        self._settings = None
        self._dirty = False
        self._timer = None
        self._settings_lock = threading.Lock()
        # True when the file existed but could not be read at load time: it
        # must not be overwritten with defaults + whatever was set since.
        self._load_failed = False

    def _get_defaults(self) -> dict:
        # Local import: settings_manager must stay importable without
        # pulling requests (discord_webhook) at module load.
        from app.services.discord_webhook import DEFAULT_EVENT_PREFS
        return {
            "theme": "Dark",
            "discord_webhook_url": "",
            "webhook_events": dict(DEFAULT_EVENT_PREFS),
            "webhook_username": "",
            "webhook_avatar_url": "",
            "webhook_crash_mention_role": "",
            "webhook_templates": {},
        }

    def _ensure_loaded(self):
        if self._settings is not None:
            return
        with self._settings_lock:
            if self._settings is not None:
                return
            settings = self._get_defaults()
            if os.path.exists(self._settings_path):
                try:
                    with open(self._settings_path, "r", encoding="utf-8-sig") as f:
                        stored = json.load(f)
                    if isinstance(stored, dict):
                        settings.update(stored)
                    else:
                        logger.error("Settings file has an unexpected shape; using defaults")
                except json.JSONDecodeError as e:
                    logger.error("Settings file is corrupt, using defaults: %s", e)
                except OSError as e:
                    logger.error("Settings file unreadable; changes will not be saved this session: %s", e)
                    self._load_failed = True
            self._settings = settings

    def set_config_dir(self, config_dir: str):
        with self._settings_lock:
            self._settings_path = os.path.join(config_dir, self._settings_file)

    def get(self, key: str, default: Any = None) -> Any:
        self._ensure_loaded()
        return self._settings.get(key, default)

    def set(self, key: str, value: Any):
        self._ensure_loaded()
        with self._settings_lock:
            self._settings[key] = value
            self._dirty = True
            
            if self._timer is not None:
                self._timer.cancel()
            
            self._timer = threading.Timer(0.5, self._flush)
            self._timer.start()

    def _flush(self):
        with self._settings_lock:
            if not self._dirty or self._load_failed:
                return
            try:
                atomic_write_json(self._settings_path, self._settings)
                self._dirty = False
            except OSError as e:
                logger.error("Error saving settings: %s", e)

    def load(self):
        self._ensure_loaded()

    def save(self):
        self._ensure_loaded()
        self._flush()
