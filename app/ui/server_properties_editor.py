import customtkinter as ctk
import tkinter as tk
from tkinter import filedialog
import logging
import os
import subprocess
import sys
import threading
from app.core.app_config import AppConfig
from app.core.constants import SERVERS_DIR

logger = logging.getLogger(__name__)
from app.ui.ui_components import ToolTip, center_on_parent, ZBBDialog, dialog_buttons, dialog_header, ScrollableFrame, StackedTabview, ZBBToplevel
from app.ui.win_effects import apply_rounded_corners
from app.ui.icons import icon
from app.services.backup_manager import BackupManager
from app.services.server_properties import load_server_properties, save_server_properties, list_worlds
from app.core.logic import BackupScheduler, get_server_meta, parse_restart_time, update_server_meta
from app.services.mrpack_installer import install_mrpack, MrpackCompatibilityError


SETTINGS_METADATA = {
    # General
    "max-players": {"desc": "Maximum number of players allowed online.", "impact": "Low"},
    "gamemode": {"desc": "The default game mode for new players.", "impact": "Low"},
    "force-gamemode": {"desc": "Forces players to join in the default game mode.", "impact": "Low"},
    "difficulty": {"desc": "Overall game difficulty. Affects damage and mob behavior.", "impact": "Low"},
    "hardcore": {"desc": "Players are banned upon death. One life only.", "impact": "Medium"},
    "enable-command-block": {"desc": "Allows the use of command blocks in-game.", "impact": "Low"},
    
    # World
    "level-seed": {"desc": "The unique code used to generate the world. Leave empty for random.", "impact": "Low"},
    "level-name": {"desc": "The name of the world folder on disk.", "impact": "Low"},
    "level-type": {"desc": "The type of world generation (Flat, Large Biomes, etc).", "impact": "Medium"},
    "generate-structures": {"desc": "Whether to generate villages, dungeons, etc.", "impact": "Medium"},
    "spawn-npcs": {"desc": "Whether to spawn villagers.", "impact": "Low"},
    "spawn-animals": {"desc": "Whether to spawn passive mobs like cows and sheep.", "impact": "Medium"},
    "spawn-monsters": {"desc": "Whether to spawn hostile mobs.", "impact": "Medium"},
    "view-distance": {"desc": "How many chunks are visible to players. Higher = More RAM usage.", "impact": "High"},
    "simulation-distance": {"desc": "How many chunks process active ticks (crops, mobs).", "impact": "High"},
    
    # Network
    "server-port": {"desc": "The port the server listens on (Default: 25565).", "impact": "Low"},
    "server-ip": {"desc": "The network interface to bind to. Leave empty to listen on all interfaces.", "impact": "Medium"},
    "white-list": {"desc": "Only allowed players can join the server.", "impact": "Low"},
    "enforce-whitelist": {"desc": "Kicks non-whitelisted players immediately when the whitelist is reloaded, instead of waiting for their next join attempt.", "impact": "Medium"},
    "online-mode": {"desc": "Checks players against Mojang accounts. Disable for 'cracked' servers.", "impact": "Medium"},
    "network-compression-threshold": {"desc": "Size at which packets are compressed. Lower = More CPU usage.", "impact": "Medium"},
    "rcon.password": {"desc": "Password required to authenticate remote console (RCON) connections.", "impact": "Medium"},
    "rcon.port": {"desc": "The port used for remote console (RCON) connections (Default: 25575).", "impact": "Low"},

    # Advanced
    "sync-chunk-writes": {"desc": "Ensures world data is saved safely. Disabling can boost performance but risks corruption.", "impact": "High"},
    "op-permission-level": {"desc": "Default permission level for operators: 1 bypasses spawn protection, 2 unlocks cheat commands and command blocks, 3 adds player management (kick/ban/op), 4 grants full access including /stop.", "impact": "Medium"},
    "prevent-proxy-connections": {"desc": "Blocks players using VPNs or Proxies.", "impact": "Low"},
    "enforce-secure-profile": {"desc": "Requires Mojang-signed public keys for players.", "impact": "Low"},
    "enable-rcon": {"desc": "Allows remote console access (for bots/panels).", "impact": "Medium"},
    "enable-query": {"desc": "Allows external tools to see server status.", "impact": "Low"},

    # Other Properties (vanilla keys with no dedicated tab section)
    "pvp": {"desc": "Allows players to damage each other.", "impact": "Medium"},
    "allow-flight": {"desc": "Allows use of flight mods/hacks in Survival. Disabling risks kicking legitimate players with high-latency connections (anti-cheat false positives).", "impact": "High"},
    "allow-nether": {"desc": "Allows players to travel to the Nether dimension.", "impact": "Low"},
    "spawn-protection": {"desc": "Radius around spawn (in blocks) where only operators can build. A large value can lock new players out of building anywhere reachable.", "impact": "High"},
    "max-tick-time": {"desc": "Milliseconds a single tick can take before the server watchdog force-kills it as hung. Setting to -1 disables the watchdog entirely, letting a frozen server run forever undetected.", "impact": "High"},
    "player-idle-timeout": {"desc": "Minutes of inactivity before an idle player is kicked. 0 disables the timeout.", "impact": "Low"},
    "max-world-size": {"desc": "Maximum radius (in blocks) the world border can expand to.", "impact": "Medium"},
    "entity-broadcast-range-percentage": {"desc": "Percentage of the default entity tracking range. Lower values reduce network traffic but may make entities pop in late.", "impact": "Medium"},
    "rate-limit": {"desc": "Maximum packets per second a player can send before being kicked. 0 disables the limit.", "impact": "Medium"},
    "function-permission-level": {"desc": "Permission level (1-4) required for datapack functions to run operator-level commands.", "impact": "Medium"},
    "hide-online-players": {"desc": "Hides the player list from the server status response (server list ping).", "impact": "Low"},
    "log-ips": {"desc": "Whether player IP addresses are written to the server log.", "impact": "Low"},
    "broadcast-console-to-ops": {"desc": "Sends console command output to online operators as chat messages.", "impact": "Low"},
    "broadcast-rcon-to-ops": {"desc": "Sends RCON command output to online operators as chat messages.", "impact": "Low"},
    "max-chained-neighbor-updates": {"desc": "Limits chained block updates (e.g. large redstone contraptions) before the server stops propagating them, to prevent lag or crashes.", "impact": "Medium"},
    "require-resource-pack": {"desc": "Forces players to accept the server resource pack or be disconnected.", "impact": "Medium"},
    "resource-pack": {"desc": "URL of a resource pack players will be prompted to download when joining.", "impact": "Low"},
    "resource-pack-prompt": {"desc": "Custom message shown in the resource pack download prompt.", "impact": "Low"},
    "motd": {"desc": "Message shown in the multiplayer server list. Supports § color codes.", "impact": "Low"},
    "use-native-transport": {"desc": "Uses optimized Linux network transport (epoll) when available. Has no effect on Windows.", "impact": "Low"},
    "enable-jmx-monitoring": {"desc": "Exposes server metrics via JMX for monitoring tools.", "impact": "Low"},
    "enable-status": {"desc": "Whether the server responds to server list pings (status queries).", "impact": "Low"},
    "pause-when-empty-seconds": {"desc": "Seconds of no players online before the server pauses ticking to save CPU. 0 disables pausing.", "impact": "Medium"},
    "accepts-transfers": {"desc": "Allows players to be transferred in from other servers via the transfer packet.", "impact": "Low"},
    "region-file-compression": {"desc": "Compression algorithm used for region files on disk (e.g. deflate, none).", "impact": "Medium"},
    "entity-activation-range": {"desc": "Distance around a player at which entities become active and start ticking.", "impact": "Medium"},
}

# Define the layout for the complex tabs
TAB_LAYOUTS = {
    "World": {
        "Environment & Generation": [
            "level-seed", "level-name", "level-type", "generate-structures"
        ],
        "Entities & Spawning": [
            "spawn-npcs", "spawn-animals", "spawn-monsters"
        ],
        "Performance": [
            "view-distance", "simulation-distance"
        ]
    },
    "Network": {
        "Connectivity": ["server-port", "server-ip"],
        "Access Control": ["white-list", "enforce-whitelist", "online-mode"],
        "Optimization": ["network-compression-threshold"],
        "Remote Access": ["enable-rcon", "rcon.password", "rcon.port"]
    },
    "Advanced": {
        "Gameplay Rules": ["pvp", "allow-flight", "allow-nether", "spawn-protection"],
        "Server Behavior": [
            "max-tick-time", "player-idle-timeout", "function-permission-level",
            "hide-online-players", "log-ips", "broadcast-console-to-ops",
            "broadcast-rcon-to-ops", "require-resource-pack",
        ],
        "System Performance": ["sync-chunk-writes"],
        "Security & Permissions": [
            "op-permission-level", "prevent-proxy-connections", "enforce-secure-profile"
        ]
    }
}

# What Minecraft uses when a key is absent from server.properties (a server
# that has never run only has the few keys ZBB scaffolds). Shown in the
# editor so a missing key reads as its real default, not as off/empty.
VANILLA_DEFAULTS = {
    "max-players": "20", "gamemode": "survival", "force-gamemode": "false", "difficulty": "easy",
    "hardcore": "false", "enable-command-block": "false", "motd": "A Minecraft Server",
    "level-seed": "", "level-name": "world", "level-type": "minecraft:normal",
    "generate-structures": "true", "spawn-npcs": "true", "spawn-animals": "true", "spawn-monsters": "true",
    "view-distance": "10", "simulation-distance": "10",
    "server-port": "25565", "server-ip": "", "white-list": "false", "enforce-whitelist": "false",
    "online-mode": "true", "network-compression-threshold": "256",
    "enable-rcon": "false", "rcon.password": "", "rcon.port": "25575",
    "pvp": "true", "allow-flight": "false", "allow-nether": "true", "spawn-protection": "16",
    "max-tick-time": "60000", "player-idle-timeout": "0", "function-permission-level": "2",
    "hide-online-players": "false", "log-ips": "true", "broadcast-console-to-ops": "true",
    "broadcast-rcon-to-ops": "true", "require-resource-pack": "false", "sync-chunk-writes": "true",
    "op-permission-level": "4", "prevent-proxy-connections": "false", "enforce-secure-profile": "true",
}

# Entries limited to digits while typing (a leading "-" for the signed ones).
# Everything else is free text: seeds, IPs, URLs and passwords are not numbers
# even when the current value is empty or happens to be all digits.
_UNSIGNED_INT_KEYS = {"max-players", "view-distance", "simulation-distance", "server-port", "rcon.port",
                      "spawn-protection", "player-idle-timeout"}
_SIGNED_INT_KEYS = {"max-tick-time", "network-compression-threshold"}
_PORT_KEYS = {"server-port": "Server Port", "rcon.port": "RCON Port"}
_MIN_RAM_MB = 512


def changed_properties(initial: dict, current: dict) -> dict:
    """Keys whose value the user actually changed. Writing every visited
    widget back used to add keys Minecraft had never been asked to set."""
    return {key: value for key, value in current.items() if initial.get(key) != value}


def validate_port(raw: str) -> bool:
    return raw.isdigit() and 1 <= int(raw) <= 65535


_LABEL_WORDS = {
    "npcs": "NPCs", "ip": "IP", "ips": "IPs", "rcon": "RCON", "pvp": "PvP",
    "op": "Operator", "ops": "Operators", "to": "to",
}
_LABEL_OVERRIDES = {"white-list": "Whitelist"}


# Control column: every settings row right-aligns its control in a column of
# this width, so help icons, impact dots and controls line up across cards.
_CONTROL_WIDTH = 200
_CONTROL_PADX = 12


def _bare_switch(parent, **kwargs) -> ctk.CTkSwitch:
    """Text-less switch whose toggle sits flush with its right edge.

    CTkSwitch keeps a label column (plus a 6px spacer) even with text="",
    which left the toggle ~10px short of the entries above and below it.
    """
    switch = ctk.CTkSwitch(parent, text="", width=0, **kwargs)
    switch._text_label.grid_remove()
    switch.grid_columnconfigure(1, minsize=0)
    return switch


def property_label(key: str) -> str:
    """Human label for a server.properties key ("spawn-npcs" -> "Spawn NPCs")."""
    if key in _LABEL_OVERRIDES:
        return _LABEL_OVERRIDES[key]
    words = [_LABEL_WORDS.get(w, w.capitalize()) for w in key.replace(".", "-").split("-")]
    label = " ".join(words)
    return label[0].upper() + label[1:]


class ScheduledCommandDialog(ZBBToplevel):
    """Add a scheduled console command. `task` holds the validated task after
    the dialog closes, or None when it was cancelled."""

    _MODES = ("Every N minutes", "Daily at a time")

    def __init__(self, parent):
        super().__init__(parent)
        self.task = None
        self.title("Scheduled Command")
        self.resizable(False, False)
        self.configure(fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK))
        self.protocol("WM_DELETE_WINDOW", self._close)

        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(padx=25, pady=20, fill="both", expand=True)
        header, _, _ = dialog_header(frame, "Scheduled Command", "Sent to the console while the server runs")
        header.pack(fill="x", pady=(0, 12))

        ctk.CTkLabel(frame, text="Command", font=AppConfig.FONT_LABEL, anchor="w").pack(fill="x")
        self.entry_command = ctk.CTkEntry(frame, width=380, height=32, corner_radius=AppConfig.RADIUS_BTN,
                                          placeholder_text="say Server restarts at 03:00")
        self.entry_command.pack(fill="x", pady=(2, 12))

        ctk.CTkLabel(frame, text="When", font=AppConfig.FONT_LABEL, anchor="w").pack(fill="x")
        when = ctk.CTkFrame(frame, fg_color="transparent")
        when.pack(fill="x", pady=(2, 4))
        self.var_mode = ctk.StringVar(value=self._MODES[0])
        ctk.CTkOptionMenu(when, values=list(self._MODES), variable=self.var_mode, command=self._on_mode,
                          height=32, width=190).pack(side="left")
        self.entry_value = ctk.CTkEntry(when, width=110, height=32, corner_radius=AppConfig.RADIUS_BTN)
        self.entry_value.pack(side="left", padx=(8, 0))
        self.lbl_unit = ctk.CTkLabel(when, text="", font=AppConfig.FONT_BODY_SMALL,
                                     text_color=AppConfig.COLOR_TEXT_GRAY)
        self.lbl_unit.pack(side="left", padx=(8, 0))

        self.lbl_error = ctk.CTkLabel(frame, text="", anchor="w", justify="left", wraplength=380, height=18,
                                      font=AppConfig.FONT_BODY_SMALL, text_color=AppConfig.COLOR_STATUS_ERROR)
        self.lbl_error.pack(fill="x", pady=(4, 10))

        buttons, _, _ = dialog_buttons(frame, "Add", self._confirm, "Cancel", self._close)
        buttons.pack(fill="x")
        self._on_mode()

        self.bind("<Return>", lambda e: self._confirm())
        self.bind("<Escape>", lambda e: self._close())
        apply_rounded_corners(self)
        self.update_idletasks()
        center_on_parent(self, parent, self.winfo_reqwidth(), self.winfo_reqheight())
        self.transient(parent)
        # The properties editor holds the grab: hand it back on close.
        self._prev_grab = None
        try:
            self._prev_grab = self.grab_current()
            self.wait_visibility()
            self.grab_set()
        except (KeyError, tk.TclError) as e:
            logger.debug("Scheduled command dialog grab failed: %s", e)
        self.entry_command.focus_set()

    def _on_mode(self, *_):
        interval = self.var_mode.get() == self._MODES[0]
        self.entry_value.delete(0, "end")
        self.entry_value.insert(0, "30" if interval else "18:00")
        self.lbl_unit.configure(text="minutes" if interval else "24-hour HH:MM")

    def _confirm(self):
        from app.core.scheduled_commands import ScheduledCommandError, normalize_task
        raw = {"command": self.entry_command.get()}
        if self.var_mode.get() == self._MODES[0]:
            raw.update(type="interval", interval_minutes=self.entry_value.get())
        else:
            raw.update(type="time", time=self.entry_value.get())
        try:
            self.task = normalize_task(raw)
        except ScheduledCommandError as e:
            self.lbl_error.configure(text=str(e))
            return
        self._close()

    def _close(self):
        try:
            self.grab_release()
        except tk.TclError as e:
            logger.debug("Scheduled command dialog grab release failed: %s", e)
        self.destroy()
        if self._prev_grab is not None:
            try:
                if self._prev_grab.winfo_exists():
                    self._prev_grab.grab_set()
            except tk.TclError as e:
                logger.debug("Could not restore parent grab: %s", e)


class ServerPropertiesEditor(ZBBToplevel):
    def __init__(self, parent, server_name, logic_module, zbb_manager=None, on_saved=None, on_icon_changed=None):
        super().__init__(parent)
        self._on_saved = on_saved
        self._on_icon_changed = on_icon_changed
        self.title(f"Edit Properties - {server_name}")
        self.geometry("700x600")
        center_on_parent(self, parent, 700, 600)
        self.resizable(True, True)

        self.server_name = server_name
        self.logic = logic_module
        self.zbb_manager = zbb_manager
        self.properties = load_server_properties(server_name)
        
        # Shared Fonts
        self.font_bold = AppConfig.FONT_LABEL
        self.font_small = AppConfig.FONT_BODY_SMALL
        self.font_header = AppConfig.FONT_HEADING_SMALL
        
        # Layout: header / [running banner] / tabs / buttons
        self.grid_columnconfigure(0, weight=1)
        meta = get_server_meta(server_name) or {}
        engine = f"{str(meta.get('type', 'vanilla')).title()} {meta.get('version', '')}".strip()
        header, _, _ = dialog_header(self, "Server Properties", f"{server_name} · {engine}")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 0))
        
        # Also while it is starting or restarting, not only once it runs.
        self._running_locked = bool(self.zbb_manager and self.zbb_manager.is_server_active(server_name))

        if self._running_locked:
            banner = ctk.CTkLabel(
                self, text="Server is running — settings that require a restart are locked. "
                           "Backups and Automation can still be changed live.",
                font=self.font_small, text_color=AppConfig.COLOR_STATUS_STARTING,
                anchor="w", justify="left",
            )
            banner.grid(row=1, column=0, sticky="ew", padx=15, pady=(10, 0))
            self._wrap_to_width(banner)
            tabview_row = 2
        else:
            tabview_row = 1
        self.btn_frame_row = tabview_row + 1
        self.grid_rowconfigure(tabview_row, weight=1)

        # Tabview
        self.tabview = StackedTabview(self)
        self.tabview.grid(row=tabview_row, column=0, sticky="nsew", padx=10, pady=10)
        
        self.tab_general = self.tabview.add("General")
        self.tab_world = self.tabview.add("World")
        self.tab_network = self.tabview.add("Network")
        self.tab_advanced = self.tabview.add("Advanced")
        self.tab_backups = self.tabview.add("Backups")
        self.tab_automation = self.tabview.add("Automation")
        self.tab_launch = self.tabview.add("Launch")

        self._locked_tab_names = ("General", "World", "Network", "Advanced", "Launch")
        if self._running_locked:
            for name in self._locked_tab_names:
                btn = self.tabview._segmented_button._buttons_dict.get(name)
                if btn is not None:
                    btn.configure(state="disabled")
                    ToolTip(btn, "Stop the server to edit this — it only takes effect on next start.")
            self.tabview.set("Automation")
        
        # Set tab change command for optimization
        self.tabview.configure(command=self._on_tab_changed)
        
        # Scrollable frames for tabs
        self.frame_general = ScrollableFrame(self.tab_general)
        self.frame_general.pack(fill="both", expand=True)
        
        self.frame_world = ScrollableFrame(self.tab_world)
        self.frame_world.pack(fill="both", expand=True)
        
        self.frame_network = ScrollableFrame(self.tab_network)
        self.frame_network.pack(fill="both", expand=True)
        
        self.frame_advanced = ScrollableFrame(self.tab_advanced)
        self.frame_advanced.pack(fill="both", expand=True)

        self.frame_backups = ctk.CTkFrame(self.tab_backups, fg_color="transparent")
        self.frame_backups.pack(fill="both", expand=True)

        self.frame_automation = ScrollableFrame(self.tab_automation)
        self.frame_automation.pack(fill="both", expand=True)

        self.frame_launch = ScrollableFrame(self.tab_launch)
        self.frame_launch.pack(fill="both", expand=True)
        
        # Tracking
        self.widgets = {}
        self._backup_busy = False
        # Value each widget showed when built; Save writes only what differs.
        self._initial_values = {}
        self.loaded_tabs = set()
        
        # UI Variables for validation (initialized for lazy loading safety)
        self.entry_ram = None
        self.var_auto_restart = None
        self.entry_interval = None
        
        # Load initial tab
        self._on_tab_changed()
        
        # Footer Buttons
        self.btn_frame, self.btn_save, self.btn_cancel = dialog_buttons(
            self, "Save", self.save_properties, "Cancel", self.destroy,
            height=36, primary_width=140, secondary_width=140,
        )
        self.btn_frame.grid(row=self.btn_frame_row, column=0, sticky="ew", padx=10, pady=(0, 10))

        apply_rounded_corners(self)

        # Make modal
        self.transient(parent)
        self.wait_visibility()
        self.grab_set()

    def _on_tab_changed(self):
        """Lazy load tabs when selected."""
        tab = self.tabview.get()
        if tab in self.loaded_tabs:
            return
            
        if tab == "General":
            self.setup_general_tab()
        elif tab == "World":
            self.setup_world_tab()
        elif tab == "Network":
            self.setup_network_tab()
        elif tab == "Advanced":
            self.setup_advanced_tab()
        elif tab == "Automation":
            self.setup_automation_tab()
        elif tab == "Backups":
            self.setup_backups_tab()
            self.refresh_backups()
        elif tab == "Launch":
            self.setup_launch_tab()
            
        self.loaded_tabs.add(tab)

    def setup_backups_tab(self):
        # Toolbar — flush with the list's edges, one button height
        toolbar = ctk.CTkFrame(self.frame_backups, fg_color="transparent")
        toolbar.pack(fill="x", pady=(0, 8))
        _btn = dict(corner_radius=AppConfig.RADIUS_BTN, height=32)

        self.btn_create_backup = ctk.CTkButton(
            toolbar, text="Create Backup", command=self.create_backup,
            fg_color=AppConfig.COLOR_BTN_PRIMARY, hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            width=120, **_btn)
        self.btn_create_backup.pack(side="left")
        btn_folder = ctk.CTkButton(
            toolbar, text="Open Folder", image=icon("folder", 14), command=self._open_backups_folder,
            fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_PRIMARY, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
            width=120, **_btn)
        btn_folder.pack(side="left", padx=(8, 0))
        ctk.CTkButton(toolbar, text="Refresh", command=self.refresh_backups,
                      fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_PRIMARY, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                      width=80, **_btn).pack(side="right")
        self.btn_export_pack = ctk.CTkButton(
            toolbar, text="Export as .zbbpack", command=self.export_zbbpack,
            fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_PRIMARY, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
            width=150, **_btn)
        self.btn_export_pack.pack(side="right", padx=(0, 8))

        # List
        self.backup_list_frame = ScrollableFrame(self.frame_backups)
        self.backup_list_frame.pack(fill="both", expand=True)
        
        self.backup_manager = BackupManager(self.server_name)
        self._backup_scheduler_ui = BackupScheduler(self.server_name)
        self._next_backup_lbl = ctk.CTkLabel(
            self.frame_backups, text="", anchor="w",
            text_color=AppConfig.COLOR_TEXT_GRAY, font=AppConfig.FONT_CAPTION
        )
        self._next_backup_lbl.pack(fill="x", padx=12, pady=(6, 0))
        self._refresh_backup_countdown()

    def refresh_backups(self):
        # Clear current list
        for widget in self.backup_list_frame.winfo_children():
            widget.destroy()
            
        # Show loading state
        loading_lbl = ctk.CTkLabel(self.backup_list_frame, text="Scanning backups...")
        loading_lbl.pack(pady=20)
        
        def load():
            backups = self.backup_manager.list_backups()
            self._post(lambda: self._populate_backups(backups, loading_lbl))
            
        threading.Thread(target=load, daemon=True).start()

    def _populate_backups(self, backups, loading_lbl):
        if loading_lbl.winfo_exists():
            loading_lbl.destroy()
            
        if not backups:
            ctk.CTkLabel(self.backup_list_frame, text="", image=icon("package", 36, AppConfig.COLOR_TEXT_MUTED)).pack(pady=(24, 4))
            ctk.CTkLabel(
                self.backup_list_frame, text="No backups found.",
                text_color=AppConfig.COLOR_TEXT_MUTED
            ).pack(pady=(0, 10))
            ctk.CTkButton(
                self.backup_list_frame, text="Create Backup",
                command=self.create_backup,
                fg_color=AppConfig.COLOR_BTN_PRIMARY,
                hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
                corner_radius=AppConfig.RADIUS_BTN, height=32
            ).pack(pady=(0, 20))
            return
            
        for backup in backups:
            self._backup_row(backup)

    # reason -> (chip label, bg, text)
    _BACKUP_REASONS = {
        "manual": ("Manual", AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT),
        "auto": ("Auto", AppConfig.COLOR_BADGE_BG, AppConfig.COLOR_BADGE_TEXT),
        "pre_update": ("Pre-update", AppConfig.COLOR_BADGE_WARNING_BG, AppConfig.COLOR_BADGE_WARNING_TEXT),
    }

    def _backup_row(self, backup: dict):
        row = ctk.CTkFrame(self.backup_list_frame, corner_radius=AppConfig.RADIUS_CARD,
                           fg_color=(AppConfig.COLOR_BG_SIDEBAR_LIGHT, AppConfig.COLOR_BG_DARK))
        row.pack(fill="x", padx=2, pady=3)
        row.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(row, text=backup["date"], font=AppConfig.FONT_LABEL, anchor="w").grid(
            row=0, column=0, sticky="w", padx=(12, 10), pady=10)
        reason = backup.get("reason", "manual")
        text, bg, fg = self._BACKUP_REASONS.get(
            reason, (reason.replace("_", " ").title(), AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT))
        for col, (chip, chip_bg, chip_fg) in enumerate(
                ((text, bg, fg), (backup["size"], AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT)), start=1):
            ctk.CTkLabel(row, text=chip, font=AppConfig.FONT_MICRO, fg_color=chip_bg, text_color=chip_fg,
                         corner_radius=AppConfig.RADIUS_BADGE, padx=8, pady=2).grid(
                row=0, column=col, sticky="w", padx=(0, 6))

        btn_delete = ctk.CTkButton(
            row, text="", image=icon("trash", 14, AppConfig.COLOR_TEXT_ON_ACCENT), width=32, height=28,
            corner_radius=AppConfig.RADIUS_BTN,
            fg_color=AppConfig.COLOR_BTN_DANGER, hover_color=AppConfig.COLOR_BTN_DANGER_HOVER,
            command=lambda p=backup["path"], n=backup["date"]: self.delete_backup(p, n),
            state="normal" if self.zbb_manager else "disabled",
        )
        btn_delete.grid(row=0, column=5, padx=(0, 12), pady=10)
        ToolTip(btn_delete, "Delete this backup")
        ctk.CTkButton(
            row, text="Restore", width=90, height=28, corner_radius=AppConfig.RADIUS_BTN,
            fg_color="transparent", border_width=AppConfig.BORDER_BTN, border_color=AppConfig.COLOR_ACCENT_AMBER,
            text_color=AppConfig.COLOR_TEXT_PRIMARY, hover_color=AppConfig.COLOR_BTN_WARNING_GHOST_HOVER,
            command=lambda p=backup["path"]: self.restore_backup(p),
        ).grid(row=0, column=4, padx=(0, 8), pady=10)

    def _open_backups_folder(self):
        self._open_path(str(self.backup_manager.backup_dir))

    def delete_backup(self, path: str, label: str):
        if not self.zbb_manager:
            return
        if not ZBBDialog.confirm(self, "Delete Backup", f"Delete the backup from {label}?\n\nThis can't be undone.",
                                 confirm_text="Delete", danger=True):
            return

        def worker():
            ok, error = self.zbb_manager.delete_backup(self.server_name, path)
            self._post(lambda: self._on_backup_deleted(ok, error))

        threading.Thread(target=worker, daemon=True).start()

    def _on_backup_deleted(self, ok: bool, error):
        if not ok:
            ZBBDialog.info(self, "Error", f"Failed to delete backup.\n\n{error}", kind="error")
        self.refresh_backups()

    def _post(self, fn) -> None:
        """Run fn on the Tk thread if this dialog still exists. Worker threads
        must not touch widgets (not even winfo_exists) themselves."""
        def _run():
            if self.winfo_exists():
                fn()
        try:
            self.after(0, _run)
        except (RuntimeError, tk.TclError) as e:
            logger.debug("Dialog closed before a background task finished: %s", e)

    def create_backup(self):
        if self._backup_busy:
            return
        self._backup_busy = True
        self.btn_create_backup.configure(state="disabled", text="Backing up…")

        def worker():
            if self.zbb_manager:
                path, error = self.zbb_manager.create_manual_backup(self.server_name)
            else:
                path, error = self.backup_manager.create_backup()
            self._post(lambda: self._on_backup_created(path, error))

        threading.Thread(target=worker, daemon=True).start()

    def _on_backup_created(self, path, error):
        self._backup_busy = False
        self.btn_create_backup.configure(state="normal", text="Create Backup")
        if error and not path:
            ZBBDialog.info(self, "Error", f"Failed to create backup.\n\n{error}", kind="error")
        elif error:
            ZBBDialog.info(self, "Backup Created", error, kind="warning")
        self.refresh_backups()

    def export_zbbpack(self):
        from app.services.migration import export_server, MigrationError

        dest_path = filedialog.asksaveasfilename(
            defaultextension=".zbbpack",
            initialfile=f"{self.server_name}.zbbpack",
            filetypes=[("ZeroBlockBridge Pack", "*.zbbpack")],
        )
        if not dest_path:
            return

        self.btn_export_pack.configure(state="disabled", text="Exporting…")

        def _export():
            try:
                export_server(
                    self.server_name, dest_path,
                    progress_callback=lambda msg: self._post(
                        lambda m=msg: self.btn_export_pack.configure(text=m[:28])),
                )
            except (MigrationError, OSError) as e:
                self._post(lambda e=e: ZBBDialog.info(self, "Export Failed", str(e), kind="error"))
                return
            finally:
                self._post(lambda: self.btn_export_pack.configure(state="normal", text="Export as .zbbpack"))
            self._post(lambda: ZBBDialog.info(
                self, "Export Complete", f"Server '{self.server_name}' exported to:\n\n{dest_path}"))

        threading.Thread(target=_export, daemon=True).start()

    def _server_is_running(self) -> bool:
        return bool(self.zbb_manager and self.zbb_manager.is_server_active(self.server_name))

    def restore_backup(self, path: str):

        if self._server_is_running():
            ZBBDialog.info(
                self, "Server Running",
                "Stop the server before restoring a backup.", kind="error"
            )
            return

        confirm = ZBBDialog.confirm(
            self, "Confirm Restore",
            f"Are you sure you want to restore this backup?\n\n{os.path.basename(path)}\n\nCurrent world data will be overwritten.",
            confirm_text="Restore", danger=True,
        )
        if not confirm:
            return

        def worker():
            if self.zbb_manager:
                success = self.zbb_manager.restore_backup(self.server_name, path)
            else:
                success = self.backup_manager.restore_backup(path)
            self._post(lambda: self._on_backup_restored(success))

        threading.Thread(target=worker, daemon=True).start()

    def _on_backup_restored(self, success):
        if success:
            ZBBDialog.info(self, "Success", "Server restored successfully.")
            self.refresh_backups()
        else:
            ZBBDialog.info(self, "Error", "Failed to restore backup.", kind="error")

    def _refresh_backup_countdown(self):
        if not self.winfo_exists():
            return
        secs = self._backup_scheduler_ui.seconds_until_next()
        if secs is None:
            self._next_backup_lbl.configure(text="Auto-backup: disabled")
        elif secs == 0.0:
            self._next_backup_lbl.configure(text="Next auto-backup: overdue")
        else:
            h = int(secs // 3600)
            m = int((secs % 3600) // 60)
            self._next_backup_lbl.configure(text=f"Next auto-backup in: {h}h {m}m")
        self.after(60_000, self._refresh_backup_countdown)

    def setup_automation_tab(self):
        self.scheduler = self.logic.Scheduler(self.server_name)
        schedule = self.scheduler.get_schedule()
        
        card = self.create_section_frame(self.frame_automation, "Automated Restarts")

        self.var_auto_restart = ctk.BooleanVar(value=bool(schedule))
        self._start_row(card, "Enable Automated Restarts")
        self.chk_auto_restart = _bare_switch(card, variable=self.var_auto_restart,
                                             command=self.toggle_automation_inputs)
        self._grid_control(card, self.chk_auto_restart)

        self.var_backup_restart = ctk.BooleanVar(value=schedule.get("backup_on_restart", False) if schedule else False)
        _, self.lbl_backup_restart = self._start_row(card, "Backup before Restart")
        self.chk_backup_restart = _bare_switch(card, variable=self.var_backup_restart)
        self._grid_control(card, self.chk_backup_restart)

        self.var_schedule_mode = ctk.StringVar(value="Interval")
        if schedule and schedule.get("type") == "time":
            self.var_schedule_mode.set("Daily Time")
        _, self.lbl_schedule_mode = self._start_row(card, "Schedule Mode")
        self.combo_mode = ctk.CTkOptionMenu(card, values=["Interval", "Daily Time"], variable=self.var_schedule_mode,
                                            command=self.toggle_automation_inputs, height=28, width=_CONTROL_WIDTH)
        self._grid_control(card, self.combo_mode)

        vcmd = (self.register(self.validate_int), '%P')
        _, self.lbl_interval = self._start_row(card, "Interval (hours)")
        self.entry_interval = ctk.CTkEntry(card, height=28, width=_CONTROL_WIDTH, validate="key", validatecommand=vcmd)
        self.entry_interval.insert(0, str(schedule.get("interval_hours", 6)) if schedule else "6")
        self._grid_control(card, self.entry_interval)

        _, self.lbl_time = self._start_row(card, "Daily Time (HH:MM)")
        self.entry_time = ctk.CTkEntry(card, height=28, width=_CONTROL_WIDTH)
        self.entry_time.insert(0, schedule.get("restart_time", "03:00") if schedule else "03:00")
        self._grid_control(card, self.entry_time)

        # Auto-Backups card (P0.2)
        backup_sched = BackupScheduler(self.server_name)
        bk_cfg = backup_sched.get_config()

        card_bk = self.create_section_frame(self.frame_automation, "Auto-Backups")

        self.var_auto_backup = ctk.BooleanVar(value=bk_cfg.get("enabled", False))
        self._start_row(card_bk, "Enable Auto-Backups")
        self._grid_control(card_bk, _bare_switch(card_bk, variable=self.var_auto_backup))

        vcmd2 = (self.register(self.validate_int), '%P')
        self._start_row(card_bk, "Interval (hours)")
        self.entry_bk_interval = ctk.CTkEntry(card_bk, height=28, width=_CONTROL_WIDTH, validate="key", validatecommand=vcmd2)
        self.entry_bk_interval.insert(0, str(bk_cfg.get("interval_hours", 24)))
        self._grid_control(card_bk, self.entry_bk_interval)

        self._start_row(card_bk, "Keep (last N backups)")
        self.entry_bk_retention = ctk.CTkEntry(card_bk, height=28, width=_CONTROL_WIDTH, validate="key", validatecommand=vcmd2)
        self.entry_bk_retention.insert(0, str(bk_cfg.get("retention_count", 10)))
        self._grid_control(card_bk, self.entry_bk_retention)

        self._setup_scheduled_commands_card()

        self.toggle_automation_inputs()

    # ------------------------------------------------------------------
    # Scheduled commands (saved as soon as they are edited, like backups)
    # ------------------------------------------------------------------
    def _setup_scheduled_commands_card(self):
        card = self.create_section_frame(self.frame_automation, "Scheduled Commands")
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.grid(row=0, column=0, columnspan=4, sticky="ew", padx=12, pady=10)
        body.grid_columnconfigure(0, weight=1)

        hint = ctk.CTkLabel(
            body, anchor="w", justify="left", font=self.font_small, text_color=AppConfig.COLOR_TEXT_GRAY,
            text="Console commands sent on a timer while the server is running: announcements, "
                 "save-all, anything you would type yourself. Changes here apply immediately.")
        hint.grid(row=0, column=0, sticky="ew")
        self._wrap_to_width(hint, container=card, margin=44)

        self._sched_rows = ctk.CTkFrame(body, fg_color="transparent")
        self._sched_rows.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self._sched_rows.grid_columnconfigure(0, weight=1)

        btn_add = ctk.CTkButton(
            body, text="Add Command", image=icon("plus", 13, AppConfig.COLOR_TEXT_ON_ACCENT), width=140, height=30,
            corner_radius=AppConfig.RADIUS_BTN, command=self._add_scheduled_command,
            fg_color=AppConfig.COLOR_BTN_PRIMARY, hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT)
        btn_add.grid(row=2, column=0, sticky="w", pady=(10, 0))

        self._sched_tasks = self._load_scheduled_commands()
        self._render_scheduled_commands()

    def _load_scheduled_commands(self) -> list:
        from app.core.scheduled_commands import load_tasks
        return load_tasks(self.server_name)

    def _save_scheduled_commands(self, tasks: list) -> bool:
        """Persist the list; on a rejected task show why and keep the old one."""
        if self.zbb_manager:
            ok, error = self.zbb_manager.set_scheduled_commands(self.server_name, tasks)
        else:
            from app.core.scheduled_commands import ScheduledCommandError, save_tasks
            try:
                save_tasks(self.server_name, tasks)
                ok, error = True, None
            except ScheduledCommandError as e:
                ok, error = False, str(e)
        if not ok:
            ZBBDialog.info(self, "Scheduled Command", error, kind="error")
            return False
        self._sched_tasks = self._load_scheduled_commands()
        self._render_scheduled_commands()
        return True

    def _render_scheduled_commands(self):
        from app.core.scheduled_commands import describe_schedule
        for child in self._sched_rows.winfo_children():
            child.destroy()
        if not self._sched_tasks:
            ctk.CTkLabel(self._sched_rows, text="No scheduled commands yet.", anchor="w",
                         font=self.font_small, text_color=AppConfig.COLOR_TEXT_MUTED).grid(
                row=0, column=0, sticky="w", pady=4)
            return
        for index, task in enumerate(self._sched_tasks):
            row = ctk.CTkFrame(self._sched_rows, corner_radius=AppConfig.RADIUS_BTN,
                               fg_color=(AppConfig.COLOR_BG_SIDEBAR_LIGHT, AppConfig.COLOR_BG_DARK))
            row.grid(row=index, column=0, sticky="ew", pady=2)
            row.grid_columnconfigure(0, weight=1)

            command = task["command"] if len(task["command"]) <= 44 else task["command"][:43] + "…"
            lbl = ctk.CTkLabel(row, text=command, anchor="w", font=AppConfig.FONT_MONO)
            lbl.grid(row=0, column=0, sticky="ew", padx=(10, 8), pady=6)
            if command != task["command"]:
                lbl.tooltip_ref = ToolTip(lbl, task["command"])

            ctk.CTkLabel(row, text=describe_schedule(task), font=AppConfig.FONT_MICRO,
                         fg_color=AppConfig.COLOR_BADGE_NEUTRAL_BG, text_color=AppConfig.COLOR_BADGE_NEUTRAL_TEXT,
                         corner_radius=AppConfig.RADIUS_BADGE, padx=8, pady=2).grid(row=0, column=1, padx=(0, 8))

            switch = _bare_switch(row, command=lambda i=index: self._toggle_scheduled_command(i))
            if task.get("enabled", True):
                switch.select()
            switch.grid(row=0, column=2, padx=(0, 6))
            switch.tooltip_ref = ToolTip(switch, "Enabled")

            btn_delete = ctk.CTkButton(
                row, text="", image=icon("trash", 13), width=30, height=26,
                corner_radius=AppConfig.RADIUS_BTN, fg_color="transparent", hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                command=lambda i=index: self._delete_scheduled_command(i))
            btn_delete.grid(row=0, column=3, padx=(0, 6))
            btn_delete.tooltip_ref = ToolTip(btn_delete, "Delete this scheduled command")

    def _add_scheduled_command(self):
        dialog = ScheduledCommandDialog(self)
        self.wait_window(dialog)
        if dialog.task is not None:
            self._save_scheduled_commands([*self._sched_tasks, dialog.task])

    def _toggle_scheduled_command(self, index: int):
        tasks = [dict(task) for task in self._sched_tasks]
        tasks[index]["enabled"] = not tasks[index].get("enabled", True)
        self._save_scheduled_commands(tasks)

    def _delete_scheduled_command(self, index: int):
        task = self._sched_tasks[index]
        if not ZBBDialog.confirm(self, "Delete Scheduled Command", f"Delete '{task['command']}'?",
                                 confirm_text="Delete", danger=True):
            return
        self._save_scheduled_commands([t for i, t in enumerate(self._sched_tasks) if i != index])

    def toggle_automation_inputs(self, *args):
        enabled = self.var_auto_restart.get()
        interval = self.var_schedule_mode.get() == "Interval"
        on, off = AppConfig.COLOR_TEXT_PRIMARY, AppConfig.COLOR_TEXT_GRAY
        self.combo_mode.configure(state="normal" if enabled else "disabled")
        self.chk_backup_restart.configure(state="normal" if enabled else "disabled")
        self.entry_interval.configure(state="normal" if enabled and interval else "disabled")
        self.entry_time.configure(state="normal" if enabled and not interval else "disabled")
        self.lbl_backup_restart.configure(text_color=on if enabled else off)
        self.lbl_schedule_mode.configure(text_color=on if enabled else off)
        self.lbl_interval.configure(text_color=on if enabled and interval else off)
        self.lbl_time.configure(text_color=on if enabled and not interval else off)

    def save_automation(self):
        if not self.var_auto_restart: return

        enabled = self.var_auto_restart.get()
        backup = self.var_backup_restart.get()
        mode = self.var_schedule_mode.get()

        # Values were validated by save_properties; a disabled schedule skips
        # that, so fall back to defaults rather than store what is in the box.
        if mode == "Interval":
            interval = 6
            try:
                interval = int(self.entry_interval.get())
            except ValueError:
                logger.warning("Invalid interval input, using default 6")
            self.scheduler.set_restart_schedule(enabled, interval_hours=interval, backup_on_restart=backup)
        else:
            time_val = self.entry_time.get() if parse_restart_time(self.entry_time.get()) else "03:00"
            self.scheduler.set_restart_schedule(enabled, restart_time=time_val, backup_on_restart=backup)

        # Save auto-backup config
        if hasattr(self, "var_auto_backup"):
            bk_enabled = self.var_auto_backup.get()
            try:
                bk_interval = int(self.entry_bk_interval.get())
            except (ValueError, AttributeError):
                bk_interval = 24
            try:
                bk_retention = int(self.entry_bk_retention.get())
            except (ValueError, AttributeError):
                bk_retention = 10
            BackupScheduler(self.server_name).set_config(bk_enabled, interval_hours=bk_interval, retention_count=bk_retention)

    def validate_int(self, P):
        """Callback to allow only digits."""
        if P == "" or P.isdigit():
            return True
        return False

    def validate_signed_int(self, P):
        digits = P[1:] if P.startswith("-") else P
        return digits == "" or digits.isdigit()

    def _create_widget(self, parent, widget_type, val, options=None, key=None):
        compact_height = 28

        if widget_type == "entry":
            widget = ctk.CTkEntry(parent, height=compact_height)
            # Insert before attaching validation: the current value is kept
            # as-is even when it would not pass (hand-edited files).
            widget.insert(0, str(val))
            if key in _UNSIGNED_INT_KEYS:
                widget.configure(validate="key", validatecommand=(self.register(self.validate_int), '%P'))
            elif key in _SIGNED_INT_KEYS:
                widget.configure(validate="key", validatecommand=(self.register(self.validate_signed_int), '%P'))
            widget.pack(fill="x", expand=True, pady=0)
        elif widget_type == "checkbox":
            widget = _bare_switch(parent, height=compact_height)
            if str(val).lower() == "true":
                widget.select()
            widget.pack(anchor="e", pady=0)
        elif widget_type == "dropdown":
            # Minecraft writes "minecraft\:normal" (escaped colon).
            val = str(val).replace("\\:", ":")
            if val and val not in options:
                # A value outside the usual choices (legacy numeric gamemode,
                # a datapack world type) stays selectable instead of being
                # silently replaced by the first option on Save.
                options = [*options, val]
            widget = ctk.CTkOptionMenu(parent, values=options, height=compact_height)
            if val in options:
                widget.set(val)
            widget.pack(fill="x", expand=True, pady=0)
        return widget

    @staticmethod
    def _widget_value(widget, widget_type) -> str:
        if widget_type == "checkbox":
            return "true" if widget.get() == 1 else "false"
        return widget.get()

    def create_section_frame(self, parent, title):
        """Creates a modern 'Card' container for a group of settings."""
        if title:
            lbl = ctk.CTkLabel(parent, text=title, font=self.font_header, 
                               text_color=AppConfig.COLOR_LINK, anchor="w")
            lbl.pack(fill="x", padx=15, pady=(15, 5))

        card = ctk.CTkFrame(parent, fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK), corner_radius=AppConfig.RADIUS_CARD)
        card.pack(fill="x", padx=10, pady=(0, 5))
        
        # Fixed widths for the help/impact/control columns: every card lines
        # them up at the same x, whether or not a card has any "?" or dot.
        card.grid_columnconfigure(0, weight=1) # Label
        card.grid_columnconfigure(1, weight=0, minsize=22) # Help Icon
        card.grid_columnconfigure(2, weight=0, minsize=12) # Impact Dot
        card.grid_columnconfigure(3, weight=0, minsize=_CONTROL_WIDTH + 2 * _CONTROL_PADX) # Control

        return card

    def _start_row(self, card, label_text: str, sticky: str = "w"):
        """Separator (after the first row) + label; returns (row, label)."""
        row = card.grid_size()[1]
        if row > 0:
            sep = ctk.CTkFrame(card, height=1, fg_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK))
            sep.grid(row=row, column=0, columnspan=4, sticky="ew", padx=10, pady=2)
            row += 1
        lbl = ctk.CTkLabel(card, text=label_text, font=self.font_bold, anchor="w")
        lbl.grid(row=row, column=0, sticky=sticky, padx=(12, 5), pady=8)
        return row, lbl

    @staticmethod
    def _grid_control(card, widget, row=None, **grid_kwargs):
        """Right-align a control in the shared control column of the last row."""
        if row is None:
            row = card.grid_size()[1] - 1
        opts = dict(row=row, column=3, sticky="e", padx=_CONTROL_PADX, pady=5)
        opts.update(grid_kwargs)
        widget.grid(**opts)

    def add_field_to_section(self, parent_card, key, label_text, widget_type="entry", options=None, default_val=None):
        """Adds a row to an existing section card using Grid."""
        meta = SETTINGS_METADATA.get(key, {})
        description = meta.get("desc")
        impact = meta.get("impact")
        
        # 1-2. Separator + label
        current_row, _ = self._start_row(parent_card, label_text)

        # 3. Help Icon (?)
        if description:
            help_icon = ctk.CTkLabel(parent_card, text="?", font=self.font_small, 
                                     width=18, height=18, corner_radius=9,
                                     fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_GRAY)
            help_icon.grid(row=current_row, column=1, sticky="w", padx=2)
            help_icon.tooltip_ref = ToolTip(help_icon, text=description)
            
        # 4. Impact Dot
        if impact and impact != "Low":
            colors = {"Medium": AppConfig.COLOR_STATUS_STARTING, "High": AppConfig.COLOR_STATUS_ERROR}
            dot = ctk.CTkFrame(parent_card, width=8, height=8, corner_radius=4, fg_color=colors[impact])
            dot.grid(row=current_row, column=2, sticky="w", padx=2)
            dot.tooltip_ref = ToolTip(dot, f"Impact: {impact}")

        # 5. Control Frame (for alignment)
        ctrl_frame = ctk.CTkFrame(parent_card, fg_color="transparent", width=_CONTROL_WIDTH, height=28)
        self._grid_control(parent_card, ctrl_frame, row=current_row, pady=3)
        ctrl_frame.pack_propagate(False)
        
        val = self.properties.get(key)
        if val is None:
            val = default_val if default_val is not None else VANILLA_DEFAULTS.get(key, "")

        widget = self._create_widget(ctrl_frame, widget_type, val, options, key=key)
        self.widgets[key] = (widget, widget_type)
        self._initial_values[key] = self._widget_value(widget, widget_type)

    # Keys where the enable/spawn/white-list/... substring heuristic below
    # doesn't apply but the value is still a vanilla true/false toggle.
    _BOOLEAN_KEY_OVERRIDES = {
        "pvp", "allow-flight", "allow-nether", "hide-online-players", "log-ips",
        "broadcast-console-to-ops", "broadcast-rcon-to-ops", "require-resource-pack",
        "generate-structures", "sync-chunk-writes", "prevent-proxy-connections",
    }

    def _build_tab_from_config(self, parent_frame, tab_name):
        """Generates UI sections dynamically based on TAB_LAYOUTS config."""
        layout = TAB_LAYOUTS.get(tab_name, {})

        for section_title, keys in layout.items():
            card = self.create_section_frame(parent_frame, section_title)
            for key in keys:
                label = property_label(key)

                # Determine widget type and options
                widget_type = "entry"
                options = None

                if key in self._BOOLEAN_KEY_OVERRIDES:
                    widget_type = "checkbox"
                elif any(x in key for x in ["enable", "spawn-npcs", "spawn-animals", "spawn-monsters", "white-list", "hardcore", "enforce", "online"]):
                    widget_type = "checkbox"
                elif key in ["gamemode", "difficulty", "level-type", "op-permission-level", "function-permission-level"]:
                    widget_type = "dropdown"
                    if key == "gamemode": options = ["survival", "creative", "adventure", "spectator"]
                    elif key == "difficulty": options = ["peaceful", "easy", "normal", "hard"]
                    elif key == "level-type": options = ["minecraft:normal", "minecraft:flat", "minecraft:large_biomes"]
                    elif key in ("op-permission-level", "function-permission-level"): options = ["1", "2", "3", "4"]
                elif key == "level-name":
                    worlds = list_worlds(self.server_name)
                    current = self.properties.get("level-name", "world")
                    if worlds:
                        widget_type = "dropdown"
                        options = worlds if current in worlds else worlds + [current]
                    else:
                        widget_type = "entry"

                self.add_field_to_section(card, key, label, widget_type, options)

    def setup_general_tab(self):
        # 1. Identity Section
        card_identity = self.create_section_frame(self.frame_general, "Identity & Appearance")
        
        self._start_row(card_identity, "Server Icon")
        btn = ctk.CTkButton(card_identity, text="Change Icon", command=self.change_icon,
                            width=100, height=28, fg_color="transparent", border_width=AppConfig.BORDER_BTN,
                            border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK),
                            hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                            text_color=AppConfig.COLOR_TEXT_PRIMARY)
        self._grid_control(card_identity, btn)

        current_row, _ = self._start_row(card_identity, "Message of the Day", sticky="nw")

        motd_help_icon = ctk.CTkLabel(card_identity, text="?", font=self.font_small,
                                 width=18, height=18, corner_radius=9,
                                 fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_GRAY)
        motd_help_icon.grid(row=current_row, column=1, sticky="nw", padx=2, pady=13)
        motd_help_icon.tooltip_ref = ToolTip(motd_help_icon, text="Message shown in the multiplayer server list. Supports § color codes - the preview below shows the result.")

        motd_frame = ctk.CTkFrame(card_identity, fg_color="transparent")
        self._grid_control(card_identity, motd_frame, row=current_row)

        self.entry_motd = ctk.CTkEntry(motd_frame, width=_CONTROL_WIDTH, height=28)
        self.entry_motd.pack(fill="x", pady=(0, 5))
        self.entry_motd.insert(0, self.properties.get("motd", "A Minecraft Server"))
        self.entry_motd.bind("<KeyRelease>", self._update_motd_preview)

        self.preview_motd_frame = ctk.CTkFrame(motd_frame, fg_color=(AppConfig.COLOR_CONSOLE_LIGHT, AppConfig.COLOR_CONSOLE_DARK), corner_radius=0, border_width=2, border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK))
        self.preview_motd_frame.pack(fill="x", pady=(0, 0))
        
        self.motd_preview = ctk.CTkTextbox(self.preview_motd_frame, height=45, width=_CONTROL_WIDTH - 4, fg_color=(AppConfig.COLOR_CONSOLE_LIGHT, AppConfig.COLOR_CONSOLE_DARK), text_color=AppConfig.COLOR_TEXT_GRAY, font=AppConfig.FONT_MONO, wrap="word")
        self.motd_preview.pack(fill="both", expand=True, padx=2, pady=2)
        
        mc_colors = {
            '0': '#000000', '1': '#0000AA', '2': '#00AA00', '3': '#00AAAA',
            '4': '#AA0000', '5': '#AA00AA', '6': '#FFAA00', '7': '#AAAAAA',
            '8': '#555555', '9': '#5555FF', 'a': '#55FF55', 'b': '#55FFFF',
            'c': '#FF5555', 'd': '#FF55FF', 'e': '#FFFF55', 'f': '#FFFFFF'
        }
        for code, hex_color in mc_colors.items():
            self.motd_preview.tag_config(f"mc_{code}", foreground=hex_color)
        # Removed font argument from mc_l due to CTk scaling limitations
            
        self.widgets["motd"] = (self.entry_motd, "entry")
        self._initial_values["motd"] = self.entry_motd.get()
        self._update_motd_preview()

        # 2. Resources Section
        card_res = self.create_section_frame(self.frame_general, "Resources")
        
        self._start_row(card_res, "RAM Allocation")
        ram_ctrl = ctk.CTkFrame(card_res, fg_color="transparent", width=_CONTROL_WIDTH, height=28)
        self._grid_control(card_res, ram_ctrl, pady=3)
        ram_ctrl.pack_propagate(False)
        
        vcmd = (self.register(self.validate_int), '%P')
        self.entry_ram = ctk.CTkEntry(ram_ctrl, height=28, validate="key", validatecommand=vcmd)
        self.entry_ram.insert(0, str(self.logic.get_server_ram(self.server_name)))
        self.entry_ram.pack(fill="x")

        # 3. Gameplay Section
        card_game = self.create_section_frame(self.frame_general, "Gameplay Rules")
        self.add_field_to_section(card_game, "max-players", "Max Players", default_val="20")
        self.add_field_to_section(card_game, "gamemode", "Game Mode", "dropdown", ["survival", "creative", "adventure", "spectator"])
        self.add_field_to_section(card_game, "force-gamemode", "Force Game Mode", "checkbox")
        self.add_field_to_section(card_game, "difficulty", "Difficulty", "dropdown", ["peaceful", "easy", "normal", "hard"])
        self.add_field_to_section(card_game, "hardcore", "Hardcore Mode", "checkbox")
        self.add_field_to_section(card_game, "enable-command-block", "Command Blocks", "checkbox")

        # 4. Modpack Import Section
        card_mrpack = self.create_section_frame(self.frame_general, "Modpack Import")
        self._start_row(card_mrpack, "Import from .mrpack")

        self.btn_mrpack = ctk.CTkButton(
            card_mrpack, text="Import .mrpack", image=icon("download", 13, AppConfig.COLOR_TEXT_ON_ACCENT), width=150, height=28,
            corner_radius=AppConfig.RADIUS_BTN,
            fg_color=AppConfig.COLOR_ACCENT_BROWN, hover_color=AppConfig.COLOR_ACCENT_BROWN_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT, font=AppConfig.FONT_BADGE,
            command=self._on_import_mrpack,
        )
        self._grid_control(card_mrpack, self.btn_mrpack, row=0)

        self.lbl_mrpack_status = ctk.CTkLabel(
            card_mrpack, text="", font=self.font_small, anchor="w",
            text_color=AppConfig.COLOR_TEXT_GRAY,
        )
        self.lbl_mrpack_status.grid(row=1, column=0, columnspan=4, sticky="w", padx=12, pady=(0, 8))

    def _set_mrpack_status(self, text: str, kind: str = "info"):
        colors = {
            "success": AppConfig.COLOR_STATUS_ONLINE,
            "error": AppConfig.COLOR_STATUS_ERROR,
        }
        if self.lbl_mrpack_status.winfo_exists():
            self.lbl_mrpack_status.configure(
                text=text, text_color=colors.get(kind, AppConfig.COLOR_TEXT_GRAY))

    def _on_import_mrpack(self):
        meta = get_server_meta(self.server_name)
        loader = meta.get("type", "vanilla")
        if loader in (None, "vanilla"):
            ZBBDialog.info(
                self, "Vanilla Server",
                "Vanilla servers can't load mods or plugins.\n\n"
                "Create a Fabric or Forge server for mods, or Paper/Purpur for plugins.",
            )
            return

        if self._server_is_running():
            ZBBDialog.info(
                self, "Server Running",
                "Stop the server before importing a modpack.", kind="error"
            )
            return

        mrpack_path = filedialog.askopenfilename(
            title="Select Modpack File",
            filetypes=[("Modrinth Modpack", "*.mrpack"), ("All files", "*.*")],
        )
        if not mrpack_path:
            return

        self._set_mrpack_status("Importing modpack…")
        self.btn_mrpack.configure(state="disabled")

        def _import():
            try:
                summary = install_mrpack(
                    mrpack_path=mrpack_path,
                    server_name=self.server_name,
                    progress_callback=lambda msg: self._post(lambda m=msg: self._set_mrpack_status(m)),
                    server_type=meta.get("type"),
                    mc_version=meta.get("version"),
                )
                parts = [f"{summary['installed']} mods installed"]
                if summary.get("skipped_client"):
                    parts.append(f"{summary['skipped_client']} client-only skipped")
                if summary.get("failed"):
                    parts.append(f"{summary['failed']} failed")
                text = ", ".join(parts)
                self._post(lambda t=text: self._set_mrpack_status(t, kind="success"))
            except MrpackCompatibilityError as exc:
                self._post(lambda e=exc: self._set_mrpack_status(f"Incompatible: {e}", kind="error"))
                self._post(lambda e=exc: ZBBDialog.info(
                    self, "Incompatible Modpack", str(e), kind="warning"))
            except Exception as exc:
                logger.error("mrpack import failed: %s", exc)
                self._post(lambda e=exc: self._set_mrpack_status(f"Import failed: {e}", kind="error"))
            finally:
                self._post(lambda: self.btn_mrpack.configure(state="normal"))

        threading.Thread(target=_import, daemon=True).start()

    @staticmethod
    def _wrap_to_width(label, container=None, margin: int = 30) -> None:
        """Wrap a hint to the width of `container` (default: the label's
        parent), which the dialog resizes.

        Driven by the container, never by the label's own <Configure>: a
        label's requested width follows its wraplength, so in a layout that
        can grow (grid column, scrollable content) wrapping to the label's
        own width feeds back into that width and never settles.
        """
        container = container or label.master

        # A binding on a toplevel also sees its descendants' events. (A CTk
        # frame reports its inner canvas as event.widget, so only filter there.)
        is_window = isinstance(container, (tk.Tk, tk.Toplevel))

        def _rewrap(event):
            if is_window and event.widget is not container:
                return
            width = int(label._reverse_widget_scaling(event.width)) - margin
            if width > 50 and abs(width - label.cget("wraplength")) > 2:
                label.configure(wraplength=width)
        container.bind("<Configure>", _rewrap, add="+")

    def setup_world_tab(self):
        hint = ctk.CTkLabel(
            self.frame_world,
            text="Changing the active world requires the server to be stopped for the change to take effect.",
            font=self.font_small, text_color=AppConfig.COLOR_TEXT_GRAY, anchor="w", justify="left",
        )
        hint.pack(fill="x", padx=15, pady=(4, 0))
        self._wrap_to_width(hint, margin=44)
        self._build_tab_from_config(self.frame_world, "World")

    def setup_network_tab(self):
        self._build_tab_from_config(self.frame_network, "Network")

    def setup_advanced_tab(self):
        self._build_tab_from_config(self.frame_advanced, "Advanced")
        
        # Dynamic "Other Properties"
        card_other = self.create_section_frame(self.frame_advanced, "Other Properties")
        
        used_keys = set(self.widgets.keys())
        used_keys.update(["motd", "server-ip", "server-port", "white-list", "enforce-whitelist"]) 
        
        other_keys = [key for key in self.properties
                      if key not in used_keys and "rcon" not in key and "query" not in key]
        # Below the fold and often 40+ rows (~20 ms each): added a few per
        # idle pass so the tab opens right away instead of after a second.
        # Rows not built yet are simply not edited, so Save leaves them alone.
        self._add_other_properties(card_other, other_keys)

    _OTHER_ROWS_PER_PASS = 6

    def _add_other_properties(self, card, keys):
        if not keys or not card.winfo_exists():
            return
        for key in keys[:self._OTHER_ROWS_PER_PASS]:
            self.add_field_to_section(card, key, key, "entry")
        rest = keys[self._OTHER_ROWS_PER_PASS:]
        if rest:
            self.after(15, lambda: self._add_other_properties(card, rest))

    def change_icon(self):
        file_path = filedialog.askopenfilename(
            title="Select Server Icon",
            filetypes=[("Images", "*.png;*.jpg;*.jpeg")]
        )
        # Applied right away (not on Save), so tell the owner now.
        if file_path and self.logic.save_server_icon(self.server_name, file_path) and self._on_icon_changed:
            self._on_icon_changed()

    def _update_motd_preview(self, event=None):
        text = self.entry_motd.get()
        self.motd_preview.configure(state="normal")
        self.motd_preview.delete("1.0", "end")
        
        import re
        parts = re.split(r'([§&][0-9a-fk-or])', text)
        current_tag = "mc_7" # default gray
        for p in parts:
            if re.match(r'^[§&][0-9a-fk-or]$', p):
                code = p[1].lower()
                if code in '0123456789abcdef':
                    current_tag = f"mc_{code}"
            else:
                self.motd_preview.insert("end", p, current_tag)
        self.motd_preview.configure(state="disabled")

    def _system_ram_mb(self) -> int | None:
        try:
            import psutil
            return int(psutil.virtual_memory().total / (1024 * 1024))
        except (ImportError, OSError) as e:
            logger.debug("System RAM unavailable: %s", e)
            return None

    def _validation_errors(self):
        """Yield (tab, widget, message) for every field that cannot be saved.
        Only built tabs are checked: untouched tabs keep their stored values."""
        if self.entry_ram:
            raw = self.entry_ram.get().strip()
            total = self._system_ram_mb()
            if not raw.isdigit() or int(raw) < _MIN_RAM_MB:
                yield "General", self.entry_ram, f"RAM Allocation must be a whole number of MB, at least {_MIN_RAM_MB}."
            elif total and int(raw) > total:
                yield "General", self.entry_ram, (
                    f"RAM Allocation ({raw} MB) is more than this PC has ({total} MB). "
                    "The server would fail to start.")

        if "max-players" in self.widgets:
            widget = self.widgets["max-players"][0]
            if not widget.get().isdigit() or int(widget.get()) < 1:
                yield "General", widget, "Max Players must be a whole number, at least 1."

        for key, label in _PORT_KEYS.items():
            if key in self.widgets:
                widget = self.widgets[key][0]
                if not validate_port(widget.get().strip()):
                    yield "Network", widget, f"{label} must be a number between 1 and 65535."

        if self.var_auto_restart is not None and self.var_auto_restart.get():
            if self.var_schedule_mode.get() == "Interval":
                raw = self.entry_interval.get().strip()
                if not raw.isdigit() or int(raw) < 1:
                    yield "Automation", self.entry_interval, "Restart Interval must be a whole number of hours, at least 1."
            elif parse_restart_time(self.entry_time.get()) is None:
                yield "Automation", self.entry_time, "Daily Time must be a time of day in 24-hour HH:MM format, e.g. 03:00."

        if getattr(self, "var_auto_backup", None) is not None and self.var_auto_backup.get():
            raw = self.entry_bk_interval.get().strip()
            if not raw.isdigit() or int(raw) < 1:
                yield "Automation", self.entry_bk_interval, "Auto-Backup Interval must be a whole number of hours, at least 1."
            raw = self.entry_bk_retention.get().strip()
            if not raw.isdigit() or int(raw) < 1:
                yield "Automation", self.entry_bk_retention, "Keep (last N backups) must be at least 1."

    def _show_validation_error(self, tab, widget, message) -> None:
        widget.configure(border_color=AppConfig.COLOR_BTN_DANGER)
        self.tabview._segmented_button.set(tab)
        self.tabview._segmented_button_callback(tab)
        widget.focus_set()
        ZBBDialog.info(self, "Invalid Input", message, kind="error")

    def save_properties(self):
        # Validate everything first: nothing is written when any field is bad.
        normal_border = (AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK)
        errors = list(self._validation_errors())
        bad_widgets = {id(widget) for _tab, widget, _msg in errors}
        for widget in self._validated_entries():
            if id(widget) not in bad_widgets:
                widget.configure(border_color=normal_border)
        if errors:
            self._show_validation_error(*errors[0])
            return

        if self.entry_ram:
            self.logic.set_server_ram(self.server_name, int(self.entry_ram.get().strip()))

        self.save_automation()

        current = {key: self._widget_value(widget, w_type) for key, (widget, w_type) in self.widgets.items()}
        new_props = changed_properties(self._initial_values, current)
        if new_props:
            save_server_properties(self.server_name, new_properties=new_props)
        if "Launch" in self.loaded_tabs:
            self.save_launch_settings()
        on_saved = self._on_saved
        self.destroy()
        if on_saved:
            on_saved()

    def _validated_entries(self):
        candidates = [self.entry_ram, self.entry_interval, getattr(self, "entry_time", None),
                      getattr(self, "entry_bk_interval", None), getattr(self, "entry_bk_retention", None)]
        candidates += [self.widgets[key][0] for key in ("max-players", *_PORT_KEYS) if key in self.widgets]
        return [w for w in candidates if w is not None]

    def _grid_help_icon(self, parent, row, text):
        """Small '?' badge with a tooltip, in the help column of a section card."""
        help_icon = ctk.CTkLabel(parent, text="?", font=self.font_small,
                                 width=18, height=18, corner_radius=9,
                                 fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_GRAY)
        help_icon.grid(row=row, column=1, sticky="w", padx=2, pady=8)
        help_icon.tooltip_ref = ToolTip(help_icon, text=text)
        return help_icon

    def setup_launch_tab(self):
        """Setup Java and Launch arguments tab."""
        from app.services.java_detector import JavaDetector

        card = self.create_section_frame(self.frame_launch, "Java & Runtime")

        # Java Path
        self._start_row(card, "Java Version")
        self._grid_help_icon(card, 0, (
            "Which Java runtime launches the server.\n"
            "Auto-Detect picks the version your Minecraft version requires\n"
            "(Java 25 for 26.1+, 21 for 1.20.5-1.21.x, 17 for 1.18-1.20.4,\n"
            "8 for older) and "
            "downloads it automatically if it's not installed."
        ))
        
        self._java_label_to_path = {"Auto-Detect": "auto"}
        self._java_path_to_label = {"auto": "Auto-Detect"}

        meta = get_server_meta(self.server_name)

        saved_path = meta.get("java_path", "auto")
        # Placeholder mapping so a previously saved path stays selectable
        # (and saveable) while detection runs in the background
        if saved_path != "auto":
            self._java_label_to_path[saved_path] = saved_path
            self._java_path_to_label[saved_path] = saved_path
        self.var_java_path = ctk.StringVar(value=self._java_path_to_label.get(saved_path, "Auto-Detect"))

        self.combo_java = ctk.CTkOptionMenu(card, values=list(self._java_label_to_path.keys()),
                                            variable=self.var_java_path, height=28, width=_CONTROL_WIDTH,
                                            dynamic_resizing=False)
        self._grid_control(card, self.combo_java, row=0)

        # detect_all() scans registry + filesystem — keep it off the UI thread
        def _load_javas():
            javas = JavaDetector().detect_all()

            def _apply():
                if not self.combo_java.winfo_exists():
                    return
                for j in javas:
                    self._java_label_to_path[j.label] = j.path
                    self._java_path_to_label[j.path] = j.label
                if saved_path != "auto" and self._java_path_to_label.get(saved_path) != saved_path:
                    # Real label now known — replace the raw-path placeholder
                    self._java_label_to_path.pop(saved_path, None)
                    if self.var_java_path.get() == saved_path:
                        self.var_java_path.set(self._java_path_to_label[saved_path])
                self.combo_java.configure(values=list(self._java_label_to_path.keys()))

            self.after(0, _apply)

        threading.Thread(target=_load_javas, daemon=True).start()

        # Aikar's Flags
        row, _ = self._start_row(card, "Use Aikar's Flags")
        self._grid_help_icon(card, row, (
            "Community-tuned JVM garbage collector flags (from PaperMC)\n"
            "that reduce lag spikes on Minecraft servers. Recommended: on.\n"
            "When off, only the basic memory flags (-Xms/-Xmx) are used."
        ))
        self.var_use_aikars = ctk.BooleanVar(value=meta.get("use_aikars", True))
        self.chk_aikars = _bare_switch(card, variable=self.var_use_aikars)
        self._grid_control(card, self.chk_aikars, row=row)

        # Custom JVM Flags
        row, _ = self._start_row(card, "Custom JVM Flags")
        self._grid_help_icon(card, row, (
            "Extra arguments appended to the Java command line, after the\n"
            "memory and GC flags. Space-separated. Leave empty unless a mod\n"
            "or guide asks for a specific flag - a wrong flag can prevent\n"
            "the server from starting."
        ))
        self.entry_jvm_flags = ctk.CTkEntry(card, height=28, width=_CONTROL_WIDTH)
        self.entry_jvm_flags.insert(0, meta.get("jvm_custom_flags", ""))
        self._grid_control(card, self.entry_jvm_flags, row=row)
        ctk.CTkLabel(card, text="e.g. -XX:+UseG1GC -Dfoo=bar", font=self.font_small,
                     text_color=AppConfig.COLOR_TEXT_GRAY,
                     anchor="e").grid(row=row + 1, column=3, sticky="e", padx=_CONTROL_PADX, pady=(0, 8))

        # Tools
        card_tools = self.create_section_frame(self.frame_launch, "Utilities")
        tools_row = ctk.CTkFrame(card_tools, fg_color="transparent")
        tools_row.pack(fill="x", padx=12, pady=12)
        tools_row.grid_columnconfigure((0, 1, 2), weight=1, uniform="tools")
        buttons = (
            ("Open Server Folder", "folder", None,
             "The server's root folder (world, mods, configs)."),
            ("Open Logs", "folder", "logs",
             "Full server logs, including sessions older than the console buffer."),
            ("Open Crash Reports", "folder", "crash_reports",
             "JSON diagnostics ZBB writes every time the server crashes."),
        )
        for col, (label, icon_name, subpath, tip) in enumerate(buttons):
            btn = ctk.CTkButton(
                tools_row, text=label, image=icon(icon_name, 14),
                command=lambda s=subpath: self.open_folder(s),
                fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_PRIMARY, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                corner_radius=AppConfig.RADIUS_BTN, height=36,
            )
            btn.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0))
            btn.tooltip_ref = ToolTip(btn, tip)

    def open_folder(self, subpath=None):
        server_path = os.path.join(str(SERVERS_DIR), self.server_name)
        if subpath:
            server_path = os.path.join(server_path, subpath)
        self._open_path(server_path)

    def _open_path(self, server_path: str):
        if not os.path.exists(server_path):
            ZBBDialog.info(self, "Nothing Here Yet",
                           "That folder does not exist yet - it is created the first time it is needed.",
                           kind="info")
            return
        if sys.platform == "win32":
            subprocess.run(["explorer", server_path], check=False)
        elif sys.platform == "darwin":
            subprocess.run(["open", server_path], check=False)
        else:
            subprocess.run(["xdg-open", server_path], check=False)

    def save_launch_settings(self):
        meta_path = os.path.join(str(SERVERS_DIR), self.server_name, "metadata.json")
        if not os.path.exists(meta_path): return

        label = self.var_java_path.get()
        path = getattr(self, "_java_label_to_path", {}).get(label, "auto")
        update_server_meta(self.server_name, {
            "java_path": path,
            "use_aikars": self.var_use_aikars.get(),
            "jvm_custom_flags": self.entry_jvm_flags.get().strip(),
        })
